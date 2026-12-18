import os
import shutil
import tempfile
import unittest
from datetime import date

from sqlalchemy import create_engine

from trade_store import LowerVersionError, TradeStore, TradeSubmission

TODAY = date(2024, 6, 1)


def new_trade(version, maturity=date(2030, 1, 1)):
    return TradeSubmission(version=version, counterparty_id="CP-1",
                           portfolio_id="B1", maturity_date=maturity)


def revision(version):
    return TradeSubmission(version=version, counterparty_id="CP-1",
                           portfolio_id="B1", maturity_date=date(2030, 1, 1))


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.url = f"sqlite:///{os.path.join(self.tmp, 'trades.db')}"

    def _open(self, today=TODAY):
        engine = create_engine(self.url, connect_args={"timeout": 30})
        self.addCleanup(engine.dispose)
        return TradeStore(engine, today_provider=lambda: today)

    def test_trades_survive_a_restart(self):
        first = self._open()
        t1 = first.create(new_trade(2))
        t3 = first.create(new_trade(1))

        restarted = self._open()  # new engine, same database file
        self.assertEqual(restarted.get(t1.trade_id), t1)
        self.assertEqual([t.trade_id for t in restarted.all_sorted()],
                         sorted([t1.trade_id, t3.trade_id]))

    def test_version_rule_still_applies_after_restart(self):
        trade = self._open().create(new_trade(2))
        restarted = self._open()
        with self.assertRaises(LowerVersionError):
            restarted.revise(trade.trade_id, revision(1))

    def test_idempotency_key_survives_a_restart(self):
        original = self._open().create(new_trade(1), idempotency_key="k-restart")
        restarted = self._open()
        self.assertEqual(restarted.create(new_trade(1), idempotency_key="k-restart"), original)
        self.assertEqual(len(restarted.all_sorted()), 1)

    def test_expiry_persists_across_restart(self):
        trade = self._open().create(new_trade(1, maturity=date(2024, 6, 5)))
        later = self._open(today=date(2024, 7, 1))
        self.assertEqual(later.expire_matured(), [trade.trade_id])
        self.assertTrue(self._open().get(trade.trade_id).expired)


if __name__ == "__main__":
    unittest.main()
