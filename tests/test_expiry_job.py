import unittest
from datetime import date, datetime, time, timedelta, timezone

from test_support import make_store
from trade_store import TradeSubmission
from expiry_job import main, next_run, run_daily, run_once


def submission(maturity):
    return TradeSubmission(version=1, counterparty_id="CP-1", portfolio_id="B1", maturity_date=maturity)


class FakeClock:
    """Simulated clock: sleep() advances time instead of waiting."""

    def __init__(self, start):
        self.current = start
        self.slept = []

    def now(self):
        return self.current

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.current += timedelta(seconds=seconds)


class FailingStore:
    """Fails the first sweep, then behaves normally."""

    def __init__(self):
        self.calls = 0

    def expire_matured(self):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("database unavailable")
        return []


class NextRunTests(unittest.TestCase):
    def test_time_later_today_runs_today(self):
        self.assertEqual(next_run(datetime(2026, 12, 18, 0, 0), time(0, 5)),
                         datetime(2026, 12, 18, 0, 5))

    def test_time_already_passed_runs_tomorrow(self):
        self.assertEqual(next_run(datetime(2026, 12, 18, 9, 0), time(0, 5)),
                         datetime(2026, 12, 19, 0, 5))

    def test_exactly_at_the_time_runs_tomorrow(self):
        self.assertEqual(next_run(datetime(2026, 12, 18, 0, 5), time(0, 5)),
                         datetime(2026, 12, 19, 0, 5))

    def test_preserves_utc_timezone(self):
        now = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            next_run(now, time(0, 5)),
            datetime(2026, 12, 18, 0, 5, tzinfo=timezone.utc),
        )


class RunOnceTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 12, 18)
        self.store = make_store(self, lambda: self.today)

    def test_expires_matured_trades_and_reports_them(self):
        trade = self.store.create(submission(date(2026, 12, 20)))
        self.today = date(2026, 12, 21)
        self.assertEqual(run_once(self.store), [trade.trade_id])
        self.assertTrue(self.store.get(trade.trade_id).expired)

    def test_second_run_finds_nothing_to_do(self):
        self.store.create(submission(date(2026, 12, 20)))
        self.today = date(2026, 12, 21)
        run_once(self.store)
        self.assertEqual(run_once(self.store), [])

    def test_logs_the_outcome(self):
        self.store.create(submission(date(2026, 12, 20)))
        self.today = date(2026, 12, 21)
        with self.assertLogs("trade_store.expiry", level="INFO") as logs:
            run_once(self.store)
        self.assertIn("1 trade(s) newly expired", logs.output[0])


class RunDailyTests(unittest.TestCase):
    def test_runs_at_the_configured_time_each_day(self):
        clock = FakeClock(datetime(2026, 12, 18, 0, 0))
        store = make_store(self, lambda: clock.now().date())
        runs = run_daily(store, time(0, 5), now=clock.now, sleep=clock.sleep, max_runs=2)
        self.assertEqual(runs, 2)
        self.assertEqual(clock.slept, [300, 86400])  # 00:00 -> 00:05, then one day

    def test_run_on_start_catches_up_immediately_without_sleeping(self):
        clock = FakeClock(datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc))
        store = make_store(self, lambda: clock.now().date())
        runs = run_daily(
            store, time(0, 5), now=clock.now, sleep=clock.sleep, max_runs=1, run_on_start=True
        )
        self.assertEqual(runs, 1)
        self.assertEqual(clock.slept, [])

    def test_expires_a_trade_on_the_day_after_maturity_only(self):
        clock = FakeClock(datetime(2026, 12, 18, 0, 0))
        store = make_store(self, lambda: clock.now().date())
        trade = store.create(submission(date(2026, 12, 18)))  # matures today
        run_daily(store, time(0, 5), now=clock.now, sleep=clock.sleep, max_runs=1)
        self.assertFalse(store.get(trade.trade_id).expired)  # still today
        run_daily(store, time(0, 5), now=clock.now, sleep=clock.sleep, max_runs=1)
        self.assertTrue(store.get(trade.trade_id).expired)

    def test_failed_sweep_is_retried_instead_of_waiting_a_day(self):
        clock = FakeClock(datetime(2026, 12, 18, 0, 0))
        store = FailingStore()
        with self.assertLogs("trade_store.expiry", level="ERROR"):
            runs = run_daily(store, time(0, 5), now=clock.now, sleep=clock.sleep,
                             max_runs=1, retry_seconds=300)
        self.assertEqual(runs, 1)
        self.assertEqual(store.calls, 2)
        self.assertEqual(clock.slept, [300, 300])  # wait for 00:05, then retry after 5 minutes


class MainTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 12, 18)
        self.store = make_store(self, lambda: self.today)

    def test_once_runs_a_single_sweep(self):
        self.store.create(submission(date(2026, 12, 20)))
        self.today = date(2026, 12, 21)
        self.assertEqual(main(["--once"], store_factory=lambda: self.store), 0)
        self.assertEqual(self.store.all_sorted()[0].expired, True)

    def test_requires_exactly_one_mode(self):
        with self.assertRaises(SystemExit):
            main([], store_factory=lambda: self.store)
        with self.assertRaises(SystemExit):
            main(["--once", "--loop"], store_factory=lambda: self.store)

    def test_rejects_a_malformed_time(self):
        with self.assertRaises(SystemExit):
            main(["--loop", "--at", "25:99"], store_factory=lambda: self.store)


if __name__ == "__main__":
    unittest.main()
