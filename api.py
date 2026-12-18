"""REST API for the trade store (FastAPI).

Run locally:  DB_PASSWORD=... uvicorn api:app --reload
"""
import logging
from contextlib import asynccontextmanager
from datetime import date
from typing import Callable, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine
from sqlalchemy.exc import InterfaceError, OperationalError

from config import database_url_from_env
from schemas import ExpiryResult, TradeIn, TradeOut
from trade_store import (
    TRADE_ID_PATTERN,
    IdempotencyKeyMismatchError,
    LowerVersionError,
    MaturityInPastError,
    TradeNotFoundError,
    TradeStore,
    TradeSubmission,
    utc_today,
)

logger = logging.getLogger("trade_store.api")


def get_store(request: Request) -> TradeStore:
    return request.app.state.store


def _submission(payload: TradeIn) -> TradeSubmission:
    return TradeSubmission(
        version=payload.version,
        counterparty_id=payload.counterparty_id,
        portfolio_id=payload.portfolio_id,
        maturity_date=payload.maturity_date,
    )


def create_app(
    database_url: Optional[str] = None,
    today_provider: Callable[[], date] = utc_today,
    store: Optional[TradeStore] = None,
) -> FastAPI:
    """Build the application.

    Production uses environment configuration. Tests pass `database_url`,
    `today_provider`, or a ready-made `store`.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if store is not None:
            app.state.store = store
            yield
            return

        engine = create_engine(database_url or database_url_from_env(), pool_pre_ping=True)
        app.state.engine = engine
        app.state.store = TradeStore(engine, today_provider=today_provider)
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(title="Trade Store API", version="2.1.0", lifespan=lifespan)

    async def trade_not_found_handler(request: Request, exc: TradeNotFoundError):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    async def lower_version_handler(request: Request, exc: LowerVersionError):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    async def unprocessable_handler(request: Request, exc: Exception):
        # MaturityInPastError and IdempotencyKeyMismatchError both map to 422.
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    async def database_unavailable_handler(request: Request, exc: Exception):
        logger.error("Database unavailable: %s", exc)
        return JSONResponse(status_code=503, content={"detail": "Database unavailable"})

    app.add_exception_handler(TradeNotFoundError, trade_not_found_handler)
    app.add_exception_handler(LowerVersionError, lower_version_handler)
    app.add_exception_handler(MaturityInPastError, unprocessable_handler)
    app.add_exception_handler(IdempotencyKeyMismatchError, unprocessable_handler)
    app.add_exception_handler(OperationalError, database_unavailable_handler)
    app.add_exception_handler(InterfaceError, database_unavailable_handler)

    @app.post(
        "/trades",
        response_model=TradeOut,
        status_code=201,
        responses={
            422: {"description": "Maturity date is before today, idempotency key reused "
                                 "with different details, or invalid payload"},
        },
    )
    def create_trade(
        payload: TradeIn,
        response: Response,
        idempotency_key: Optional[str] = Header(
            default=None, alias="Idempotency-Key", min_length=1, max_length=255,
        ),
        store: TradeStore = Depends(get_store),
    ) -> TradeOut:
        """Create a trade. The store assigns the next sequential trade_id (T1, T2, ...).

        Send an Idempotency-Key to make retries safe: the same key with the same
        body returns the version created the first time, and the same key with a
        different body is rejected with 422.
        """
        if idempotency_key is not None:
            idempotency_key = idempotency_key.strip()
            if not idempotency_key:
                raise HTTPException(status_code=422, detail="Idempotency-Key must not be blank")
        trade = store.create(_submission(payload), idempotency_key=idempotency_key)
        response.headers["Location"] = f"/trades/{trade.trade_id}"
        return TradeOut.model_validate(trade, from_attributes=True)

    @app.put(
        "/trades/{trade_id}",
        response_model=TradeOut,
        responses={
            404: {"description": "No trade with this trade_id"},
            409: {"description": "A higher version is already stored"},
            422: {"description": "Maturity date is before today, trade_id malformed, "
                                 "or invalid payload"},
        },
    )
    def revise_trade(
        payload: TradeIn,
        trade_id: str = Path(pattern=TRADE_ID_PATTERN),
        store: TradeStore = Depends(get_store),
    ) -> TradeOut:
        """Submit a version of an existing trade.

        A version lower than the latest stored version is rejected with 409. An
        equal version replaces that version's record. A higher version is added as
        a new version.
        """
        trade = store.revise(trade_id, _submission(payload))
        return TradeOut.model_validate(trade, from_attributes=True)

    @app.get("/trades", response_model=List[TradeOut])
    def list_trades(
        limit: Optional[int] = Query(default=None, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
        store: TradeStore = Depends(get_store),
    ) -> List[TradeOut]:
        """Latest version of every trade, in trade ID order (T1, T2, ...)."""
        trades = store.all_sorted(limit=limit, offset=offset)
        return [TradeOut.model_validate(t, from_attributes=True) for t in trades]

    @app.get(
        "/trades/{trade_id}",
        response_model=TradeOut,
        responses={404: {"description": "Trade not found"}},
    )
    def get_trade(
        trade_id: str = Path(pattern=TRADE_ID_PATTERN),
        store: TradeStore = Depends(get_store),
    ) -> TradeOut:
        """Latest stored version of a trade."""
        stored = store.get(trade_id)
        if stored is None:
            raise HTTPException(status_code=404, detail=f"Trade {trade_id} not found")
        return TradeOut.model_validate(stored, from_attributes=True)

    @app.get(
        "/trades/{trade_id}/versions",
        response_model=List[TradeOut],
        responses={404: {"description": "Trade not found"}},
    )
    def get_trade_versions(
        trade_id: str = Path(pattern=TRADE_ID_PATTERN),
        store: TradeStore = Depends(get_store),
    ) -> List[TradeOut]:
        """Every stored version of a trade, oldest version first."""
        versions = store.history(trade_id)
        if versions is None:
            raise HTTPException(status_code=404, detail=f"Trade {trade_id} not found")
        return [TradeOut.model_validate(v, from_attributes=True) for v in versions]

    @app.post("/trades/expiry", response_model=ExpiryResult)
    def run_expiry(store: TradeStore = Depends(get_store)) -> ExpiryResult:
        """Mark matured versions as expired. Idempotent. Run daily by a scheduled job."""
        return ExpiryResult(expired_trade_ids=store.expire_matured())

    @app.get("/health")
    def health(store: TradeStore = Depends(get_store)) -> dict:
        store.ping()  # raises a database error, mapped to 503 above
        return {"status": "ok"}

    return app


app = create_app()
