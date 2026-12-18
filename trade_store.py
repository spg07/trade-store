"""Trade store with the database as the single source of truth.

Every accepted version of a trade is stored as its own row, keyed by
(trade_id, version). Trade identifiers are sequential (T1, T2, ...). They come
from a counter that is updated in the same transaction as the create, so a
rolled-back create does not use up a number.

Version rules:
- A version lower than the latest stored version is rejected.
- A version equal to the latest stored version replaces that row.
- A higher version is added as a new row.

A head row per trade records the latest version. Each revision moves the head
with one conditional UPDATE, so the version check and the write are atomic in
the database. Concurrent revisions cannot store a lower version after a higher one.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Callable, List, Optional

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

# Trade IDs are T followed by a number with no leading zeros, e.g. T1, T42.
TRADE_ID_PATTERN = r"^T(1|2|3|4|5|6|7|8|9)\d*$"
_COUNTER_NAME = "trade"


def utc_today() -> date:
    """Return today's date in UTC so API and expiry job share one consistent clock."""
    return datetime.now(timezone.utc).date()


class TradeRejectedError(Exception):
    """Base class for submissions refused by the store."""


class LowerVersionError(TradeRejectedError):
    """Incoming version is lower than the latest stored version for the same trade."""


class MaturityInPastError(TradeRejectedError):
    """Maturity date is earlier than today."""


class TradeNotFoundError(TradeRejectedError):
    """No trade exists with the supplied trade_id."""


class IdempotencyKeyMismatchError(TradeRejectedError):
    """The idempotency key was already used with different trade terms."""


@dataclass(frozen=True)
class TradeSubmission:
    """The terms of a trade as submitted. The store assigns trade_id and created_date."""

    version: int
    counterparty_id: str
    portfolio_id: str
    maturity_date: date


@dataclass(frozen=True)
class Trade:
    trade_id: str
    version: int
    counterparty_id: str
    portfolio_id: str
    maturity_date: date
    created_date: date
    expired: bool = False


metadata = MetaData()

# One row per trade: its sequence number and its latest stored version.
trade_heads_table = Table(
    "trade_heads",
    metadata,
    Column("trade_id", String(32), primary_key=True),
    Column("seq", Integer, nullable=False, unique=True),
    Column("latest_version", Integer, nullable=False),
)

# One row per accepted version of a trade.
trades_table = Table(
    "trades",
    metadata,
    Column("trade_id", String(32), ForeignKey("trade_heads.trade_id"), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("counterparty_id", String(64), nullable=False),
    Column("portfolio_id", String(64), nullable=False),
    Column("maturity_date", Date, nullable=False, index=True),
    Column("created_date", Date, nullable=False),
    Column("expired", Boolean, nullable=False, default=False),
    Index("ix_trades_expired_maturity", "expired", "maturity_date"),
)

# Single-row counter used to allocate sequential trade IDs.
counter_table = Table(
    "counters",
    metadata,
    Column("name", String(32), primary_key=True),
    Column("value", Integer, nullable=False),
)

# Maps each idempotency key to the version it created. No TTL yet (see known limits).
idempotency_keys_table = Table(
    "idempotency_keys",
    metadata,
    Column("key", String(255), primary_key=True),
    Column("fingerprint", String(64), nullable=False),
    Column("trade_id", String(32), nullable=False),
    Column("version", Integer, nullable=False),
    ForeignKeyConstraint(["trade_id", "version"], ["trades.trade_id", "trades.version"]),
)


def _fingerprint(submission: TradeSubmission) -> str:
    """Stable hash of the trade terms, used to detect a reused key with a different body."""
    payload = json.dumps(
        {
            "version": submission.version,
            "counterparty_id": submission.counterparty_id,
            "portfolio_id": submission.portfolio_id,
            "maturity_date": submission.maturity_date.isoformat(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _sequence_of(trade_id: str) -> int:
    return int(trade_id[1:])


_latest_join = trades_table.join(
    trade_heads_table,
    and_(
        trades_table.c.trade_id == trade_heads_table.c.trade_id,
        trades_table.c.version == trade_heads_table.c.latest_version,
    ),
)


class TradeStore:
    def __init__(
        self,
        engine: Engine,
        today_provider: Callable[[], date] = utc_today,
    ) -> None:
        self._engine = engine
        self._today = today_provider
        # Idempotent. Production schema changes should go through migrations.
        metadata.create_all(engine)
        try:
            with engine.begin() as conn:
                present = conn.execute(
                    select(counter_table.c.name).where(counter_table.c.name == _COUNTER_NAME)
                ).first()
                if present is None:
                    conn.execute(insert(counter_table).values(name=_COUNTER_NAME, value=0))
        except IntegrityError:
            # Another process seeded the counter concurrently during startup.
            pass

    def create(
        self,
        submission: TradeSubmission,
        idempotency_key: Optional[str] = None,
    ) -> Trade:
        """Create a new trade with the next sequential ID (T1, T2, ...).

        With an idempotency_key, a replay with the same terms returns the version
        created by the first request. The same key with different terms raises
        IdempotencyKeyMismatchError. Replays are checked before the maturity rule,
        so a replay after maturity still returns the original trade.

        Raises MaturityInPastError or IdempotencyKeyMismatchError.
        """
        fingerprint = _fingerprint(submission)
        if idempotency_key is not None:
            replay = self._replay(idempotency_key, fingerprint)
            if replay is not None:
                return replay

        today = self._today()
        if submission.maturity_date < today:
            raise MaturityInPastError(
                f"Trade matures on {submission.maturity_date}, which is before today"
            )

        try:
            # The counter, head, version row and key are written in one transaction:
            # either all of them exist or none do, so a failed create uses no ID.
            with self._engine.begin() as conn:
                seq = self._next_sequence(conn)
                trade_id = f"T{seq}"
                conn.execute(
                    insert(trade_heads_table).values(
                        trade_id=trade_id, seq=seq, latest_version=submission.version
                    )
                )
                conn.execute(
                    insert(trades_table).values(
                        trade_id=trade_id,
                        version=submission.version,
                        counterparty_id=submission.counterparty_id,
                        portfolio_id=submission.portfolio_id,
                        maturity_date=submission.maturity_date,
                        created_date=today,
                        expired=False,
                    )
                )
                if idempotency_key is not None:
                    conn.execute(
                        insert(idempotency_keys_table).values(
                            key=idempotency_key,
                            fingerprint=fingerprint,
                            trade_id=trade_id,
                            version=submission.version,
                        )
                    )
        except IntegrityError:
            # Another request with the same key won the race. Replay its result.
            if idempotency_key is None:
                raise
            replay = self._replay(idempotency_key, fingerprint)
            if replay is None:
                raise
            return replay

        return Trade(
            trade_id=trade_id,
            version=submission.version,
            counterparty_id=submission.counterparty_id,
            portfolio_id=submission.portfolio_id,
            maturity_date=submission.maturity_date,
            created_date=today,
            expired=False,
        )

    def _next_sequence(self, conn) -> int:
        """Increment the counter and return the new value. Runs inside the caller's transaction."""
        return conn.execute(
            update(counter_table)
            .where(counter_table.c.name == _COUNTER_NAME)
            .values(value=counter_table.c.value + 1)
            .returning(counter_table.c.value)
        ).scalar_one()

    def _replay(self, idempotency_key: str, fingerprint: str) -> Optional[Trade]:
        """Return the version already created under this key, or None if the key is unused."""
        stmt = select(
            idempotency_keys_table.c.fingerprint,
            idempotency_keys_table.c.trade_id,
            idempotency_keys_table.c.version,
        ).where(idempotency_keys_table.c.key == idempotency_key)
        with self._engine.connect() as conn:
            row = conn.execute(stmt).mappings().first()
        if row is None:
            return None
        if row["fingerprint"] != fingerprint:
            raise IdempotencyKeyMismatchError(
                "Idempotency-Key was already used with different trade details"
            )
        return self.get_version(row["trade_id"], row["version"])

    def revise(self, trade_id: str, submission: TradeSubmission) -> Trade:
        """Submit a version of an existing trade.

        A version lower than the latest stored version is rejected. An equal version
        replaces the stored row for that version and keeps its created_date. A higher
        version is added as a new row with today's date as its created_date.

        Raises MaturityInPastError, TradeNotFoundError or LowerVersionError.
        """
        today = self._today()
        if submission.maturity_date < today:
            raise MaturityInPastError(
                f"Trade matures on {submission.maturity_date}, which is before today"
            )

        version = submission.version
        with self._engine.begin() as conn:
            # Move the head only if this version is not lower than the latest one.
            # The conditional UPDATE is atomic, so no lower version can land after a higher one.
            moved = conn.execute(
                update(trade_heads_table)
                .where(
                    trade_heads_table.c.trade_id == trade_id,
                    trade_heads_table.c.latest_version <= version,
                )
                .values(latest_version=version)
                .returning(trade_heads_table.c.seq)
            ).first()
            if moved is None:
                latest = conn.execute(
                    select(trade_heads_table.c.latest_version).where(
                        trade_heads_table.c.trade_id == trade_id
                    )
                ).scalar_one_or_none()
                if latest is None:
                    raise TradeNotFoundError(f"No trade with id {trade_id}")
                raise LowerVersionError(
                    f"Trade {trade_id} version {version} is lower than stored version {latest}"
                )

            # Same version: replace the row and keep its original created_date.
            replaced = conn.execute(
                update(trades_table)
                .where(
                    trades_table.c.trade_id == trade_id,
                    trades_table.c.version == version,
                )
                .values(
                    counterparty_id=submission.counterparty_id,
                    portfolio_id=submission.portfolio_id,
                    maturity_date=submission.maturity_date,
                    expired=False,
                )
                .returning(*trades_table.c)
            ).mappings().first()
            if replaced is not None:
                return Trade(**replaced)

            # Higher version: add a new row, dated with the receipt date.
            conn.execute(
                insert(trades_table).values(
                    trade_id=trade_id,
                    version=version,
                    counterparty_id=submission.counterparty_id,
                    portfolio_id=submission.portfolio_id,
                    maturity_date=submission.maturity_date,
                    created_date=today,
                    expired=False,
                )
            )
        return Trade(
            trade_id=trade_id,
            version=version,
            counterparty_id=submission.counterparty_id,
            portfolio_id=submission.portfolio_id,
            maturity_date=submission.maturity_date,
            created_date=today,
            expired=False,
        )

    def expire_matured(self) -> List[str]:
        """Mark every unexpired version whose maturity date is before today.

        Idempotent and safe to run from any process. Returns the trade IDs that had
        at least one version newly expired, in numeric order.
        """
        today = self._today()
        stmt = (
            update(trades_table)
            .where(
                trades_table.c.maturity_date < today,
                trades_table.c.expired.is_(False),
            )
            .values(expired=True)
            .returning(trades_table.c.trade_id)
        )
        with self._engine.begin() as conn:
            ids = {row[0] for row in conn.execute(stmt)}
        return sorted(ids, key=_sequence_of)

    def ping(self) -> None:
        """Raise a database error if the database cannot be reached."""
        with self._engine.connect() as conn:
            conn.execute(text("SELECT 1"))

    def get(self, trade_id: str) -> Optional[Trade]:
        """Return the latest stored version of a trade, or None if the trade is unknown."""
        stmt = (
            select(trades_table)
            .select_from(_latest_join)
            .where(trades_table.c.trade_id == trade_id)
        )
        with self._engine.connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return Trade(**row) if row is not None else None

    def get_version(self, trade_id: str, version: int) -> Optional[Trade]:
        """Return one stored version of a trade, or None if that version does not exist."""
        stmt = select(trades_table).where(
            trades_table.c.trade_id == trade_id,
            trades_table.c.version == version,
        )
        with self._engine.connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return Trade(**row) if row is not None else None

    def history(self, trade_id: str) -> Optional[List[Trade]]:
        """Return every stored version of a trade, oldest version first.

        Returns None if the trade is unknown.
        """
        with self._engine.connect() as conn:
            known = conn.execute(
                select(trade_heads_table.c.trade_id).where(
                    trade_heads_table.c.trade_id == trade_id
                )
            ).first()
            if known is None:
                return None
            rows = conn.execute(
                select(trades_table)
                .where(trades_table.c.trade_id == trade_id)
                .order_by(trades_table.c.version)
            ).mappings()
            return [Trade(**row) for row in rows]

    def all_sorted(
        self,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> List[Trade]:
        """Return the latest version of every trade, in trade ID order (T1, T2, ...)."""
        stmt = select(trades_table).select_from(_latest_join).order_by(trade_heads_table.c.seq)
        if offset:
            stmt = stmt.offset(offset)
        if limit is not None:
            stmt = stmt.limit(limit)
        with self._engine.connect() as conn:
            return [Trade(**row) for row in conn.execute(stmt).mappings()]
