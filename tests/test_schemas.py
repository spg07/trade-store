import unittest
from datetime import date

from pydantic import ValidationError

from schemas import MAX_VERSION, TradeIn

VALID = {
    "version": 1, "counterparty_id": "CP-1",
    "portfolio_id": "B1", "maturity_date": "2030-05-20",
}


class TradeInSchemaTests(unittest.TestCase):
    def test_valid_payload_is_parsed(self):
        trade = TradeIn(**VALID)
        self.assertEqual(trade.maturity_date, date(2030, 5, 20))

    def test_client_cannot_supply_trade_id(self):
        with self.assertRaises(ValidationError):
            TradeIn(**VALID, trade_id="3f2b8c1e-0000-4000-8000-000000000000")

    def test_client_cannot_set_created_date(self):
        with self.assertRaises(ValidationError):
            TradeIn(**VALID, created_date="2024-06-01")

    def test_client_cannot_set_expired(self):
        with self.assertRaises(ValidationError):
            TradeIn(**VALID, expired=True)

    def test_version_must_be_positive(self):
        with self.assertRaises(ValidationError):
            TradeIn(**{**VALID, "version": 0})

    def test_version_rejects_boolean(self):
        with self.assertRaises(ValidationError):
            TradeIn(**{**VALID, "version": True})

    def test_version_rejects_32bit_overflow(self):
        with self.assertRaises(ValidationError):
            TradeIn(**{**VALID, "version": MAX_VERSION + 1})

    def test_counterparty_has_a_length_limit(self):
        with self.assertRaises(ValidationError):
            TradeIn(**{**VALID, "counterparty_id": "X" * 65})

    def test_whitespace_only_ids_are_rejected(self):
        with self.assertRaises(ValidationError):
            TradeIn(**{**VALID, "counterparty_id": "   "})
        with self.assertRaises(ValidationError):
            TradeIn(**{**VALID, "portfolio_id": "\t "})

    def test_dates_must_be_iso_format(self):
        with self.assertRaises(ValidationError):
            TradeIn(**{**VALID, "maturity_date": "20/05/2030"})


if __name__ == "__main__":
    unittest.main()
