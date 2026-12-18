"""End-to-end PostgreSQL integration and regression tests.

Requires TEST_DATABASE_URL pointing to a disposable PostgreSQL database whose
name contains "test" (tables are dropped before each test).
"""
import os
import threading
import unittest
from datetime import date

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from api import create_app
from trade_store import LowerVersionError, TradeStore, TradeSubmission, metadata

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL")

TRADE = {
    "version": 1,
    "counterparty_id": "CP-1",
    "portfolio_id": "B1",
    "maturity_date": "2030-05-20",
}


def _assert_safe_test_database(url: str) -> None:
    db_name = make_url(url).database or ""
    if "test" not in db_name.lower():
        raise RuntimeError(
            f"Refusing to drop tables on database {db_name!r}: "
            "TEST_DATABASE_URL database name must contain 'test'."
        )


def _reset_schema(url: str) -> None:
    _assert_safe_test_database(url)
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text("DROP TABLE IF EXISTS idempotency_keys, trades, trade_heads, counters CASCADE")
            )
    finally:
        engine.dispose()


@unittest.skipUnless(TEST_DB_URL, "TEST_DATABASE_URL is not set")
class PostgresIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.url = TEST_DB_URL
        self.today = date(2024, 6, 1)
        _reset_schema(self.url)
        app = create_app(database_url=self.url, today_provider=lambda: self.today)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def create(self, key=None, **overrides):
        headers = {"Idempotency-Key": key} if key is not None else {}
        r = self.client.post("/trades", json={**TRADE, **overrides}, headers=headers)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def put(self, trade_id, **overrides):
        return self.client.put(f"/trades/{trade_id}", json={**TRADE, **overrides})

    def test_health_check(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "ok"})

    def test_create_revise_history_and_version_rules(self):
        created = self.create(version=1, counterparty_id="CP-1")
        trade_id = created["trade_id"]
        self.assertEqual(trade_id, "T1")

        # Equal version replaces row and preserves created_date.
        self.today = date(2024, 6, 3)
        r_same = self.put(trade_id, version=1, counterparty_id="CP-1A")
        self.assertEqual(r_same.status_code, 200)
        self.assertEqual(r_same.json()["counterparty_id"], "CP-1A")
        self.assertEqual(r_same.json()["created_date"], "2024-06-01")

        # Higher version adds a new row dated with today.
        r_higher = self.put(trade_id, version=2, counterparty_id="CP-2")
        self.assertEqual(r_higher.status_code, 200)
        self.assertEqual(r_higher.json()["created_date"], "2024-06-03")

        # Lower version is rejected with 409.
        r_lower = self.put(trade_id, version=1, counterparty_id="CP-OLD")
        self.assertEqual(r_lower.status_code, 409)

        # History contains both versions oldest-first.
        versions = self.client.get(f"/trades/{trade_id}/versions").json()
        self.assertEqual([v["version"] for v in versions], [1, 2])
        self.assertEqual(versions[0]["counterparty_id"], "CP-1A")
        self.assertEqual(versions[1]["counterparty_id"], "CP-2")

    def test_idempotent_replay_across_revisions_and_mismatch(self):
        first = self.create(key="pg-key-1", version=1, counterparty_id="CP-1")
        self.put(first["trade_id"], version=2, counterparty_id="CP-2")

        replay = self.client.post(
            "/trades",
            json={**TRADE, "version": 1, "counterparty_id": "CP-1"},
            headers={"Idempotency-Key": "pg-key-1"},
        )
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(replay.json()["trade_id"], first["trade_id"])
        self.assertEqual(replay.json()["version"], 1)

        mismatch = self.client.post(
            "/trades",
            json={**TRADE, "version": 1, "counterparty_id": "CP-OTHER"},
            headers={"Idempotency-Key": "pg-key-1"},
        )
        self.assertEqual(mismatch.status_code, 422)

    def test_rejected_create_does_not_consume_id(self):
        r = self.client.post("/trades", json={**TRADE, "maturity_date": "2014-05-20"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.create()["trade_id"], "T1")

    def test_numeric_ordering_and_pagination_over_ten_trades(self):
        for _ in range(12):
            self.create()
        all_ids = [t["trade_id"] for t in self.client.get("/trades").json()]
        self.assertEqual(all_ids, [f"T{n}" for n in range(1, 13)])

        page = self.client.get("/trades", params={"limit": 3, "offset": 8}).json()
        self.assertEqual([t["trade_id"] for t in page], ["T9", "T10", "T11"])

    def test_expiry_endpoint_and_idempotency(self):
        early = self.create(maturity_date="2024-06-05")["trade_id"]
        late = self.create(maturity_date="2030-01-01")["trade_id"]
        self.today = date(2024, 7, 1)

        first = self.client.post("/trades/expiry")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {"expired_trade_ids": [early]})
        self.assertTrue(self.client.get(f"/trades/{early}").json()["expired"])
        self.assertFalse(self.client.get(f"/trades/{late}").json()["expired"])

        second = self.client.post("/trades/expiry")
        self.assertEqual(second.json(), {"expired_trade_ids": []})

    def test_404_and_validation_errors(self):
        self.assertEqual(self.client.get("/trades/T999").status_code, 404)
        self.assertEqual(self.put("T999").status_code, 404)
        self.assertEqual(self.client.get("/trades/T0").status_code, 422)
        self.assertEqual(
            self.client.post("/trades", json={**TRADE, "version": 3_000_000_000}).status_code,
            422,
        )

    def test_concurrent_revisions_against_postgres(self):
        engine = create_engine(self.url, pool_pre_ping=True)
        self.addCleanup(engine.dispose)
        store = TradeStore(engine, today_provider=lambda: self.today)
        trade_id = store.create(
            TradeSubmission(1, "CP-1", "B1", date(2030, 1, 1))
        ).trade_id

        versions = list(range(1, 21))
        barrier = threading.Barrier(len(versions))
        errors = []

        def worker(v):
            barrier.wait()
            try:
                store.revise(trade_id, TradeSubmission(v, f"CP-{v}", "B1", date(2030, 1, 1)))
            except LowerVersionError:
                pass
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(v,)) for v in versions]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(store.get(trade_id).version, 20)


if __name__ == "__main__":
    unittest.main()
