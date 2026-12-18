"""API tests. Require fastapi and httpx (see requirements-dev.txt)."""
import os
import re
import shutil
import tempfile
import unittest
from datetime import date

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from api import create_app

TRADE = {
    "version": 1,
    "counterparty_id": "CP-1",
    "portfolio_id": "B1",
    "maturity_date": "2030-05-20",
}
TRADE_ID = re.compile(r"^T(1|2|3|4|5|6|7|8|9)\d*$")


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self.today = date(2024, 6, 1)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        url = f"sqlite:///{os.path.join(tmp, 'api.db')}"
        app = create_app(database_url=url, today_provider=lambda: self.today)
        self.client = TestClient(app)
        self.client.__enter__()  # starts the application lifespan
        self.addCleanup(self.client.__exit__, None, None, None)

    def create(self, key=None, **overrides):
        """POST a new trade and return the response body."""
        headers = {"Idempotency-Key": key} if key is not None else {}
        r = self.client.post("/trades", json={**TRADE, **overrides}, headers=headers)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def put(self, trade_id, **overrides):
        return self.client.put(f"/trades/{trade_id}", json={**TRADE, **overrides})


class CreateTradeTests(ApiTestCase):
    def test_new_trade_gets_sequential_id_and_created_date(self):
        body = self.create()
        self.assertEqual(body["trade_id"], "T1")
        self.assertEqual(body["created_date"], "2024-06-01")
        self.assertFalse(body["expired"])

    def test_ids_increase_by_one(self):
        self.assertEqual(self.create()["trade_id"], "T1")
        self.assertEqual(self.create()["trade_id"], "T2")

    def test_create_returns_location_header(self):
        r = self.client.post("/trades", json=TRADE)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.headers["Location"], f"/trades/{r.json()['trade_id']}")

    def test_client_cannot_supply_trade_id_on_create(self):
        r = self.client.post("/trades", json={**TRADE, "trade_id": "T50"})
        self.assertEqual(r.status_code, 422)

    def test_client_cannot_choose_created_date(self):
        r = self.client.post("/trades", json={**TRADE, "created_date": "2020-01-01"})
        self.assertEqual(r.status_code, 422)

    def test_client_cannot_set_expired(self):
        r = self.client.post("/trades", json={**TRADE, "expired": True})
        self.assertEqual(r.status_code, 422)

    def test_past_maturity_returns_422(self):
        r = self.client.post("/trades", json={**TRADE, "maturity_date": "2014-05-20"})
        self.assertEqual(r.status_code, 422)
        self.assertIn("before today", r.json()["detail"])

    def test_rejected_create_does_not_consume_an_id(self):
        self.client.post("/trades", json={**TRADE, "maturity_date": "2014-05-20"})
        self.assertEqual(self.create()["trade_id"], "T1")

    def test_malformed_payload_returns_422(self):
        r = self.client.post("/trades", json={**TRADE, "version": 0})
        self.assertEqual(r.status_code, 422)

    def test_version_overflow_returns_422(self):
        r = self.client.post("/trades", json={**TRADE, "version": 3_000_000_000})
        self.assertEqual(r.status_code, 422)


class IdempotencyTests(ApiTestCase):
    def test_same_key_and_body_returns_original_trade(self):
        first = self.create(key="k1")
        second = self.create(key="k1")
        self.assertEqual(first, second)
        self.assertEqual(len(self.client.get("/trades").json()), 1)

    def test_same_key_with_different_body_returns_422(self):
        self.create(key="k1", counterparty_id="CP-1")
        r = self.client.post("/trades", json={**TRADE, "counterparty_id": "CP-2"},
                             headers={"Idempotency-Key": "k1"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(len(self.client.get("/trades").json()), 1)

    def test_different_keys_create_different_trades(self):
        self.assertNotEqual(self.create(key="k1")["trade_id"], self.create(key="k2")["trade_id"])

    def test_replay_after_maturity_has_passed_returns_original(self):
        first = self.create(key="k1", maturity_date="2024-06-05")
        self.today = date(2024, 7, 1)
        r = self.client.post("/trades", json={**TRADE, "maturity_date": "2024-06-05"},
                             headers={"Idempotency-Key": "k1"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json(), first)

    def test_replay_returns_the_version_originally_created(self):
        first = self.create(key="k1", version=1)
        self.put(first["trade_id"], version=2)
        r = self.client.post("/trades", json=TRADE, headers={"Idempotency-Key": "k1"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["version"], 1)

    def test_empty_key_returns_422(self):
        r = self.client.post("/trades", json=TRADE, headers={"Idempotency-Key": ""})
        self.assertEqual(r.status_code, 422)

    def test_whitespace_only_key_returns_422(self):
        r = self.client.post("/trades", json=TRADE, headers={"Idempotency-Key": "   "})
        self.assertEqual(r.status_code, 422)

    def test_key_longer_than_255_characters_returns_422(self):
        r = self.client.post("/trades", json=TRADE, headers={"Idempotency-Key": "k" * 256})
        self.assertEqual(r.status_code, 422)


class ReviseTradeTests(ApiTestCase):
    def test_higher_version_is_added_and_becomes_latest(self):
        trade_id = self.create(version=1, counterparty_id="CP-1")["trade_id"]
        r = self.put(trade_id, version=2, counterparty_id="CP-2")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["version"], 2)
        latest = self.client.get(f"/trades/{trade_id}").json()
        self.assertEqual(latest["version"], 2)
        self.assertEqual(latest["counterparty_id"], "CP-2")

    def test_lower_version_returns_409(self):
        trade_id = self.create(version=2)["trade_id"]
        r = self.put(trade_id, version=1)
        self.assertEqual(r.status_code, 409)
        self.assertIn("lower than stored version", r.json()["detail"])

    def test_same_version_replaces_record_and_keeps_created_date(self):
        created = self.create()
        self.today = date(2024, 6, 3)
        self.put(created["trade_id"], counterparty_id="CP-9")
        current = self.client.get(f"/trades/{created['trade_id']}").json()
        self.assertEqual(current["counterparty_id"], "CP-9")
        self.assertEqual(current["created_date"], created["created_date"])

    def test_unknown_trade_id_returns_404(self):
        self.assertEqual(self.put("T999").status_code, 404)

    def test_path_trade_id_must_match_the_format(self):
        for bad in ["T0", "T01", "X1", "3f2b8c1e-0000-4000-8000-000000000000", "t1"]:
            with self.subTest(trade_id=bad):
                self.assertEqual(self.put(bad).status_code, 422)

    def test_trade_id_in_body_is_rejected(self):
        trade_id = self.create()["trade_id"]
        r = self.client.put(f"/trades/{trade_id}", json={**TRADE, "trade_id": trade_id})
        self.assertEqual(r.status_code, 422)

    def test_past_maturity_returns_422_and_adds_no_version(self):
        trade_id = self.create(version=1)["trade_id"]
        r = self.put(trade_id, version=2, maturity_date="2014-05-20")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(len(self.client.get(f"/trades/{trade_id}/versions").json()), 1)


class QueryTradeTests(ApiTestCase):
    def test_get_existing_trade_by_generated_id(self):
        trade_id = self.create()["trade_id"]
        r = self.client.get(f"/trades/{trade_id}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["trade_id"], trade_id)

    def test_get_unknown_trade_returns_404(self):
        self.assertEqual(self.client.get("/trades/T999").status_code, 404)

    def test_get_malformed_trade_id_returns_422(self):
        self.assertEqual(self.client.get("/trades/not-an-id").status_code, 422)

    def test_list_returns_trades_in_numeric_order(self):
        for _ in range(10):
            self.create()
        ids = [t["trade_id"] for t in self.client.get("/trades").json()]
        self.assertEqual(ids, [f"T{n}" for n in range(1, 11)])

    def test_list_supports_limit_and_offset(self):
        for _ in range(5):
            self.create()
        page = self.client.get("/trades", params={"limit": 2, "offset": 2}).json()
        self.assertEqual([t["trade_id"] for t in page], ["T3", "T4"])

    def test_list_shows_latest_version_only(self):
        trade_id = self.create(version=1)["trade_id"]
        self.put(trade_id, version=2)
        listed = self.client.get("/trades").json()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["version"], 2)


class VersionHistoryTests(ApiTestCase):
    def test_history_lists_every_version_oldest_first(self):
        trade_id = self.create(version=1)["trade_id"]
        self.put(trade_id, version=2)
        self.put(trade_id, version=3)
        versions = self.client.get(f"/trades/{trade_id}/versions").json()
        self.assertEqual([v["version"] for v in versions], [1, 2, 3])

    def test_history_of_unknown_trade_returns_404(self):
        self.assertEqual(self.client.get("/trades/T999/versions").status_code, 404)

    def test_history_with_malformed_id_returns_422(self):
        self.assertEqual(self.client.get("/trades/T0/versions").status_code, 422)


class ExpiryEndpointTests(ApiTestCase):
    def test_expiry_marks_matured_trades_and_reports_them(self):
        trade_id = self.create(maturity_date="2024-06-05")["trade_id"]
        self.today = date(2024, 7, 1)
        r = self.client.post("/trades/expiry")
        self.assertEqual(r.json(), {"expired_trade_ids": [trade_id]})
        self.assertTrue(self.client.get(f"/trades/{trade_id}").json()["expired"])

    def test_expiry_is_idempotent(self):
        self.create(maturity_date="2024-06-05")
        self.today = date(2024, 7, 1)
        self.client.post("/trades/expiry")
        self.assertEqual(self.client.post("/trades/expiry").json(), {"expired_trade_ids": []})


class HealthTests(unittest.TestCase):
    def test_health_ok_when_database_reachable(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        app = create_app(database_url=f"sqlite:///{os.path.join(tmp, 'h.db')}")
        with TestClient(app) as client:
            self.assertEqual(client.get("/health").json(), {"status": "ok"})

    def test_health_returns_503_when_database_down(self):
        class DownStore:
            def ping(self):
                raise OperationalError("SELECT 1", {}, Exception("connection refused"))

        app = create_app(store=DownStore())
        with TestClient(app) as client:
            r = client.get("/health")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json(), {"detail": "Database unavailable"})


if __name__ == "__main__":
    unittest.main()
