import re
import unittest
from datetime import date

from test_support import make_store
from trade_store import (
    IdempotencyKeyMismatchError,
    LowerVersionError,
    MaturityInPastError,
    TradeNotFoundError,
    TradeSubmission,
)

TODAY = date(2024, 6, 1)
TRADE_ID = re.compile(r"^T(1|2|3|4|5|6|7|8|9)\d*$")


def terms(version=1, cp="CP-1", portfolio="B1", maturity=date(2025, 1, 1)):
    return TradeSubmission(
        version=version,
        counterparty_id=cp,
        portfolio_id=portfolio,
        maturity_date=maturity,
    )


class TradeStoreTestCase(unittest.TestCase):
    def setUp(self):
        self.today = TODAY
        self.store = make_store(self, lambda: self.today)

    def create(self, key=None, **kwargs):
        """Create a trade (the store assigns trade_id) and return it."""
        return self.store.create(terms(**kwargs), idempotency_key=key)

    def revise(self, trade_id, **kwargs):
        return self.store.revise(trade_id, terms(**kwargs))


class TestIdentifiers(TradeStoreTestCase):
    def test_first_trade_is_t1(self):
        self.assertEqual(self.create().trade_id, "T1")

    def test_ids_are_sequential(self):
        ids = [self.create().trade_id for _ in range(3)]
        self.assertEqual(ids, ["T1", "T2", "T3"])

    def test_listing_sorts_numerically_not_alphabetically(self):
        for _ in range(10):
            self.create()
        ids = [t.trade_id for t in self.store.all_sorted()]
        self.assertEqual(ids, [f"T{n}" for n in range(1, 11)])

    def test_rejected_create_does_not_consume_an_id(self):
        with self.assertRaises(MaturityInPastError):
            self.create(maturity=date(2014, 5, 20))
        self.assertEqual(self.create().trade_id, "T1")

    def test_idempotency_mismatch_does_not_consume_an_id(self):
        self.create(key="k1", cp="CP-1")
        with self.assertRaises(IdempotencyKeyMismatchError):
            self.create(key="k1", cp="CP-2")
        self.assertEqual(self.create().trade_id, "T2")


class TestInsert(TradeStoreTestCase):
    def test_store_assigns_a_trade_id(self):
        trade = self.create()
        self.assertRegex(trade.trade_id, TRADE_ID)
        self.assertFalse(trade.expired)
        self.assertEqual(self.store.get(trade.trade_id), trade)

    def test_created_date_is_set_by_the_store(self):
        self.assertEqual(self.create().created_date, TODAY)

    def test_maturity_equal_to_today_is_accepted(self):
        trade = self.create(maturity=TODAY)
        self.assertEqual(self.store.get(trade.trade_id), trade)

    def test_creating_past_maturity_is_rejected(self):
        with self.assertRaises(MaturityInPastError):
            self.create(maturity=date(2014, 5, 20))
        self.assertEqual(self.store.all_sorted(), [])


class TestVersioning(TradeStoreTestCase):
    def test_same_version_replaces_existing_record(self):
        trade = self.create(cp="CP-1", version=1)
        self.revise(trade.trade_id, cp="CP-9", version=1)
        self.assertEqual(self.store.get(trade.trade_id).counterparty_id, "CP-9")
        self.assertEqual(len(self.store.history(trade.trade_id)), 1)

    def test_same_version_replacement_keeps_created_date(self):
        trade = self.create(version=1)
        self.today = date(2024, 6, 3)
        self.revise(trade.trade_id, version=1, cp="CP-9")
        self.assertEqual(self.store.get_version(trade.trade_id, 1).created_date, TODAY)

    def test_higher_version_is_added_as_a_new_row(self):
        trade = self.create(version=1, cp="CP-1")
        self.revise(trade.trade_id, version=2, cp="CP-2")
        history = self.store.history(trade.trade_id)
        self.assertEqual([t.version for t in history], [1, 2])
        self.assertEqual(history[0].counterparty_id, "CP-1")
        self.assertEqual(history[1].counterparty_id, "CP-2")
        self.assertEqual(self.store.get(trade.trade_id).version, 2)

    def test_each_version_keeps_its_own_created_date(self):
        trade = self.create(version=1)
        self.today = date(2024, 6, 3)
        self.revise(trade.trade_id, version=2)
        self.assertEqual(self.store.get_version(trade.trade_id, 1).created_date, TODAY)
        self.assertEqual(self.store.get_version(trade.trade_id, 2).created_date, date(2024, 6, 3))

    def test_lower_version_is_rejected_with_exception(self):
        trade = self.create(version=2)
        with self.assertRaises(LowerVersionError):
            self.revise(trade.trade_id, version=1)

    def test_lower_version_than_latest_is_rejected_even_when_a_middle_version_exists(self):
        trade = self.create(version=1)
        self.revise(trade.trade_id, version=3)
        with self.assertRaises(LowerVersionError):
            self.revise(trade.trade_id, version=2)
        self.assertEqual([t.version for t in self.store.history(trade.trade_id)], [1, 3])

    def test_lower_version_leaves_store_unchanged(self):
        trade = self.create(version=2, cp="CP-2")
        try:
            self.revise(trade.trade_id, version=1, cp="CP-1")
        except LowerVersionError:
            pass
        current = self.store.get(trade.trade_id)
        self.assertEqual(current.version, 2)
        self.assertEqual(current.counterparty_id, "CP-2")
        self.assertEqual(len(self.store.history(trade.trade_id)), 1)

    def test_versions_can_skip_numbers(self):
        trade = self.create(version=1)
        self.revise(trade.trade_id, version=5)
        self.assertEqual(self.store.get(trade.trade_id).version, 5)

    def test_versions_are_tracked_per_trade(self):
        first = self.create(version=5)
        second = self.create(version=1)
        self.assertEqual(self.store.get(first.trade_id).version, 5)
        self.assertEqual(self.store.get(second.trade_id).version, 1)

    def test_revising_unknown_trade_is_rejected(self):
        with self.assertRaises(TradeNotFoundError):
            self.revise("T999", version=1)

    def test_rejected_unknown_trade_is_not_created(self):
        try:
            self.revise("T999", version=1)
        except TradeNotFoundError:
            pass
        self.assertEqual(self.store.all_sorted(), [])

    def test_history_of_unknown_trade_is_none(self):
        self.assertIsNone(self.store.history("T999"))

    def test_history_lists_versions_oldest_first(self):
        trade = self.create(version=1)
        self.revise(trade.trade_id, version=2)
        self.revise(trade.trade_id, version=3)
        self.assertEqual([t.version for t in self.store.history(trade.trade_id)], [1, 2, 3])


class TestMaturityValidation(TradeStoreTestCase):
    def test_maturity_rejection_does_not_add_a_version(self):
        trade = self.create(version=1)
        with self.assertRaises(MaturityInPastError):
            self.revise(trade.trade_id, version=2, maturity=date(2014, 1, 1))
        self.assertEqual([t.version for t in self.store.history(trade.trade_id)], [1])


class TestIdempotency(TradeStoreTestCase):
    def test_same_key_and_details_returns_the_original_trade(self):
        first = self.create(key="k1")
        second = self.create(key="k1")
        self.assertEqual(first, second)
        self.assertEqual(len(self.store.all_sorted()), 1)

    def test_same_key_with_different_details_is_rejected(self):
        self.create(key="k1", cp="CP-1")
        with self.assertRaises(IdempotencyKeyMismatchError):
            self.create(key="k1", cp="CP-2")
        self.assertEqual(len(self.store.all_sorted()), 1)

    def test_different_keys_create_different_trades(self):
        self.assertNotEqual(self.create(key="k1").trade_id, self.create(key="k2").trade_id)

    def test_no_key_creates_a_trade_every_time(self):
        self.create()
        self.create()
        self.assertEqual(len(self.store.all_sorted()), 2)

    def test_replay_after_maturity_has_passed_returns_the_original(self):
        first = self.create(key="k1", maturity=date(2024, 6, 5))
        self.today = date(2024, 7, 1)
        self.assertEqual(self.create(key="k1", maturity=date(2024, 6, 5)), first)

    def test_replay_returns_the_version_originally_created(self):
        first = self.create(key="k1", version=1)
        self.revise(first.trade_id, version=2)
        replay = self.create(key="k1", version=1)
        self.assertEqual(replay.version, 1)
        self.assertEqual(replay, first)


class TestExpiry(TradeStoreTestCase):
    def test_trade_past_maturity_is_marked_expired(self):
        trade = self.create(maturity=date(2024, 6, 10))
        self.today = date(2024, 6, 11)
        self.assertEqual(self.store.expire_matured(), [trade.trade_id])
        self.assertTrue(self.store.get(trade.trade_id).expired)

    def test_trade_maturing_today_is_not_expired(self):
        trade = self.create(maturity=TODAY)
        self.assertEqual(self.store.expire_matured(), [])
        self.assertFalse(self.store.get(trade.trade_id).expired)

    def test_only_matured_trades_are_expired(self):
        early = self.create(maturity=date(2024, 6, 5))
        late = self.create(maturity=date(2030, 1, 1))
        self.today = date(2024, 7, 1)
        self.store.expire_matured()
        self.assertTrue(self.store.get(early.trade_id).expired)
        self.assertFalse(self.store.get(late.trade_id).expired)

    def test_expiry_is_idempotent(self):
        trade = self.create(maturity=date(2024, 6, 5))
        self.today = date(2024, 7, 1)
        self.assertEqual(self.store.expire_matured(), [trade.trade_id])
        self.assertEqual(self.store.expire_matured(), [])

    def test_superseded_matured_version_is_expired_but_latest_is_not(self):
        trade = self.create(version=1, maturity=date(2024, 6, 5))
        self.revise(trade.trade_id, version=2, maturity=date(2030, 1, 1))
        self.today = date(2024, 7, 1)
        self.assertEqual(self.store.expire_matured(), [trade.trade_id])
        self.assertTrue(self.store.get_version(trade.trade_id, 1).expired)
        self.assertFalse(self.store.get(trade.trade_id).expired)

    def test_same_version_revision_with_later_maturity_is_not_expired(self):
        trade = self.create(version=1, maturity=date(2024, 6, 5))
        self.revise(trade.trade_id, version=1, maturity=date(2030, 1, 1))
        self.today = date(2024, 7, 1)
        self.assertEqual(self.store.expire_matured(), [])

    def test_expired_trade_is_not_expired_twice(self):
        trade = self.create(maturity=date(2024, 6, 5))
        self.today = date(2024, 7, 1)
        self.store.expire_matured()
        self.assertTrue(self.store.get(trade.trade_id).expired)


class TestListing(TradeStoreTestCase):
    def test_listing_returns_latest_version_of_each_trade(self):
        trade = self.create(version=1)
        self.revise(trade.trade_id, version=2)
        listed = self.store.all_sorted()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].version, 2)


class TestHealth(TradeStoreTestCase):
    def test_ping_succeeds_when_database_is_reachable(self):
        self.store.ping()


if __name__ == "__main__":
    unittest.main()
