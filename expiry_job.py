"""Daily expiry job.

Marks every stored trade version whose maturity date is before today (UTC) as
expired. Safe to repeat and to run from several processes at once: the sweep is
one conditional UPDATE, so a run that finds nothing to change does nothing.

Usage:
  python expiry_job.py --once            run the sweep once and exit (for cron)
  python expiry_job.py --loop --at 00:05 run immediately on startup, then every day at 00:05 UTC

If the database is unavailable, a failed sweep is retried every few minutes
until it succeeds, so one outage does not delay expiry by a day.
"""
import argparse
import logging
import sys
import time as _time
from datetime import datetime, time, timedelta, timezone
from typing import Callable, List, Optional

from sqlalchemy import create_engine

from config import database_url_from_env
from trade_store import TradeStore

logger = logging.getLogger("trade_store.expiry")

DEFAULT_RUN_AT = "00:05"
RETRY_SECONDS = 300


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def next_run(now: datetime, at: time) -> datetime:
    """The next moment after `now` at which the daily time `at` occurs."""
    candidate = datetime.combine(now.date(), at, tzinfo=now.tzinfo)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def run_once(store: TradeStore) -> List[str]:
    """Run one expiry sweep and log which trades were newly expired."""
    expired = store.expire_matured()
    logger.info(
        "expiry sweep: %d trade(s) newly expired%s",
        len(expired),
        f": {', '.join(expired)}" if expired else "",
    )
    return expired


def _run_with_retry(
    store: TradeStore,
    sleep: Callable[[float], None],
    retry_seconds: int,
) -> None:
    while True:
        try:
            run_once(store)
            return
        except Exception:
            logger.exception("expiry sweep failed; retrying in %d seconds", retry_seconds)
            sleep(retry_seconds)


def run_daily(
    store: TradeStore,
    at: time,
    now: Callable[[], datetime] = utc_now,
    sleep: Callable[[float], None] = _time.sleep,
    max_runs: Optional[int] = None,
    retry_seconds: int = RETRY_SECONDS,
    run_on_start: bool = False,
) -> int:
    """Run the sweep at `at` every day. Returns the number of successful runs.

    Runs forever unless max_runs is given. If run_on_start is True, runs an
    initial sweep immediately so restarts after a missed window catch up right
    away. A failed sweep is retried every retry_seconds until it succeeds.
    """
    runs = 0
    if run_on_start and (max_runs is None or runs < max_runs):
        _run_with_retry(store, sleep, retry_seconds)
        runs += 1

    while max_runs is None or runs < max_runs:
        target = next_run(now(), at)
        wait = (target - now()).total_seconds()
        if wait > 0:
            sleep(wait)
        _run_with_retry(store, sleep, retry_seconds)
        runs += 1
    return runs


def build_store() -> TradeStore:
    engine = create_engine(database_url_from_env(), pool_pre_ping=True)
    return TradeStore(engine)


def main(argv: Optional[List[str]] = None, store_factory: Callable[[], TradeStore] = build_store) -> int:
    parser = argparse.ArgumentParser(description="Mark matured trades as expired.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="run one sweep and exit")
    mode.add_argument("--loop", action="store_true", help="run on startup and every day at --at (UTC)")
    parser.add_argument("--at", default=DEFAULT_RUN_AT, help="daily run time, HH:MM UTC (default 00:05)")
    args = parser.parse_args(argv)

    try:
        run_at = time.fromisoformat(args.at)
    except ValueError:
        parser.error("--at must be a time in HH:MM format")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store = store_factory()
    try:
        if args.once:
            run_once(store)
            return 0
        run_daily(store, run_at, run_on_start=True)
        return 0
    finally:
        if store_factory is build_store:
            store._engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
