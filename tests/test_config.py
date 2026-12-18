import unittest

from sqlalchemy.engine import make_url

from config import database_url_from_env


class DatabaseUrlTests(unittest.TestCase):
    def test_database_url_takes_precedence(self):
        url = database_url_from_env({"DATABASE_URL": "sqlite:///x.db", "DB_PASSWORD": "ignored"})
        self.assertEqual(url, "sqlite:///x.db")

    def test_builds_postgres_url_from_parts(self):
        url = database_url_from_env({
            "DB_HOST": "db", "DB_PORT": "5433", "DB_NAME": "trades_prod",
            "DB_USER": "svc", "DB_PASSWORD": "secret",
        })
        self.assertEqual(url, "postgresql+psycopg2://svc:secret@db:5433/trades_prod")

    def test_defaults_apply_when_optional_parts_missing(self):
        url = make_url(database_url_from_env({"DB_PASSWORD": "secret"}))
        self.assertEqual((url.host, url.port, url.database, url.username),
                         ("localhost", 5432, "trades", "trades"))

    def test_password_with_special_characters_round_trips(self):
        password = "p@ss/w:rd#1"
        url = database_url_from_env({"DB_PASSWORD": password})
        self.assertEqual(make_url(url).password, password)

    def test_missing_password_fails_fast(self):
        with self.assertRaises(RuntimeError):
            database_url_from_env({})

    def test_empty_password_is_rejected(self):
        with self.assertRaises(RuntimeError):
            database_url_from_env({"DB_PASSWORD": ""})


if __name__ == "__main__":
    unittest.main()
