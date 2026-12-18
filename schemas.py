"""Request and response models for the REST API."""
from datetime import date
from typing import List

from pydantic import BaseModel, ConfigDict, Field, StrictInt

# PostgreSQL 32-bit signed INTEGER upper bound, preventing unhandled DataError (500).
MAX_VERSION = 2_147_483_647


class TradeIn(BaseModel):
    """Payload for creating a trade (POST) or submitting a new version (PUT).

    The trade_id is not part of the payload. The store assigns it on create, and
    the client supplies it in the URL on update. Dates use ISO 8601.
    """

    # extra="forbid": clients cannot set trade_id, created_date or expired in the body.
    # str_strip_whitespace=True: rejects whitespace-only counterparty_id/portfolio_id.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: StrictInt = Field(ge=1, le=MAX_VERSION)
    counterparty_id: str = Field(min_length=1, max_length=64)
    portfolio_id: str = Field(min_length=1, max_length=64)
    maturity_date: date


class TradeOut(BaseModel):
    trade_id: str
    version: int
    counterparty_id: str
    portfolio_id: str
    maturity_date: date
    created_date: date
    expired: bool


class ExpiryResult(BaseModel):
    expired_trade_ids: List[str]
