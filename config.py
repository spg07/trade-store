"""Database configuration read from environment variables."""
import os
from typing import Mapping, Optional

from sqlalchemy.engine import URL


def database_url_from_env(env: Optional[Mapping[str, str]] = None) -> str:
    """Return the SQLAlchemy database URL.

    DATABASE_URL, if set, takes precedence (used for local tests).
    Otherwise the URL is built from DB_* variables. DB_PASSWORD is required
    and is never given a default.
    """
    env = os.environ if env is None else env

    if env.get("DATABASE_URL"):
        return env["DATABASE_URL"]

    password = env.get("DB_PASSWORD")
    if not password:
        raise RuntimeError("DB_PASSWORD must be set when DATABASE_URL is not set")

    url = URL.create(
        drivername="postgresql+psycopg2",
        username=env.get("DB_USER", "trades"),
        password=password,
        host=env.get("DB_HOST", "localhost"),
        port=int(env.get("DB_PORT", "5432")),
        database=env.get("DB_NAME", "trades"),
    )
    return url.render_as_string(hide_password=False)
