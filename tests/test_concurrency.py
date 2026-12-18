import random
import sys
import threading
import unittest
from datetime import date, timedelta

from test_support import make_store
from trade_store import LowerVersionError, MaturityInPastError, TradeSubmission

TODAY = date(2024, 6, 1)


def new_trade(version, maturity=date(2030, 1, 1)):
    return TradeSubmission(version=version, counterparty_id="CP",
                           portfolio_id="B1", maturity_date=maturity)


def revision(version, maturity=date(2030, 1, 1)):
    return TradeSubmission(version=version, counterparty_id="CP",
                           portfolio_id="B1", maturity_date=maturity)


class ConcurrentStoreTests(unittest.TestCase):
    def setUp(self):
        self._old_interval = sys.getswitchinterval()
        # Force frequent thread switches so races surface reliably.
        sys.setswitchinterval(1e-6)

    def tearDown(self):
        sys.setswitchinterval(self._old_interval)

    def _run_threads(self, targets):
        barrier = threading.Barrier(len(targets))
        errors = []

        def wrap(fn):
            def runner():
                barrier.wait()
                try:
                    fn()
                except Exception as exc:  # collected and asserted below
                    errors.append(exc)
            return runner

        threads = [threading.Thread(target=wrap(t)) for t in targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return errors

    def test_highest_version_survives_concurrent_submissions(self):
        store = make_store(self, lambda: TODAY)
        for round_no in range(50):
            trade_id = store.create(new_trade(1)).trade_id
            versions = list(range(1, 21))
            random.shuffle(versions)
            outcomes = []

            def submit(v):
                try:
                    store.revise(trade_id, revision(v))
                    outcomes.append("accepted")
                except LowerVersionError:
                    outcomes.append("rejected")

            errors = self._run_threads([lambda v=v: submit(v) for v in versions])
            self.assertEqual(errors, [])
            self.assertEqual(store.get(trade_id).version, max(versions),
                             f"round {round_no}: a lower version overwrote a higher one")
            self.assertEqual(len(outcomes), len(versions))

    def test_every_submission_is_either_accepted_or_rejected_cleanly(self):
        store = make_store(self, lambda: TODAY)
        trade_id = store.create(new_trade(1)).trade_id
        results = {"accepted": 0, "rejected": 0, "other": 0}
        lock = threading.Lock()

        def submit(v):
            try:
                store.revise(trade_id, revision(v))
                key = "accepted"
            except LowerVersionError:
                key = "rejected"
            except Exception:
                key = "other"
            with lock:
                results[key] += 1

        targets = [lambda v=v: submit(v) for v in range(1, 101)]
        self.assertEqual(self._run_threads(targets), [])
        self.assertEqual(results["other"], 0)
        self.assertEqual(results["accepted"] + results["rejected"], 100)
        self.assertEqual(store.get(trade_id).version, 100)

    def test_concurrent_retries_with_one_key_create_a_single_trade(self):
        store = make_store(self, lambda: TODAY)
        results = []
        lock = threading.Lock()

        def submit():
            trade = store.create(new_trade(1), idempotency_key="same-key")
            with lock:
                results.append(trade.trade_id)

        errors = self._run_threads([submit for _ in range(20)])
        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(len(store.all_sorted()), 1)

    def test_concurrent_expiry_and_upserts_keep_store_consistent(self):
        today = {"value": date(2024, 6, 1)}
        store = make_store(self, lambda: today["value"])
        # Pre-load trades maturing at various dates, then advance the clock.
        ids = []
        for i in range(200):
            maturity = date(2024, 6, 1) + timedelta(days=1 + i % 30)
            ids.append(store.create(new_trade(1, maturity=maturity)).trade_id)
        today["value"] = date(2024, 7, 1)

        def expire():
            for _ in range(50):
                store.expire_matured()

        def insert_new():
            for _ in range(200):
                store.create(new_trade(1))

        def revise_existing():
            for i, trade_id in enumerate(ids):
                maturity = date(2024, 6, 1) + timedelta(days=1 + i % 30)
                try:
                    store.revise(trade_id, revision(2, maturity=maturity))
                except MaturityInPastError:
                    pass  # expected once the clock has advanced past maturity

        errors = self._run_threads([expire, expire, insert_new, revise_existing])
        self.assertEqual(errors, [])

        store.expire_matured()
        for t in store.all_sorted():
            matured = t.maturity_date < today["value"]
            self.assertEqual(t.expired, matured,
                             f"{t.trade_id} expired={t.expired} but matured={matured}")


if __name__ == "__main__":
    unittest.main()
