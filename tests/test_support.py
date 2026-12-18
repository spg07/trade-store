"""Helpers that give each test its own database-backed TradeStore."""
import os
import shutil
import tempfile

from sqlalchemy import create_engine

from trade_store import TradeStore


def make_store(testcase, today_provider):
    tmp = tempfile.mkdtemp()
    testcase.addCleanup(shutil.rmtree, tmp, True)
    url = f"sqlite:///{os.path.join(tmp, 'trades.db')}"
    engine = create_engine(url, connect_args={"timeout": 30})
    testcase.addCleanup(engine.dispose)
    return TradeStore(engine, today_provider=today_provider)
