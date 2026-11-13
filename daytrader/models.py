"""Plain data types shared by every module (no Schwab imports here)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass
class Quote:
    symbol: str
    bid: float
    ask: float
    last: float
    prev_close: float
    time: datetime  # when Schwab last updated the quote (aware, UTC)

    @property
    def mid(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2
        return self.last


@dataclass
class Position:
    symbol: str
    qty: int          # positive = long, negative = short
    avg_price: float


@dataclass
class Account:
    equity: float         # total account value
    buying_power: float   # what the broker says you can spend right now


@dataclass
class Fill:
    symbol: str
    side: str        # BUY / SELL / SELL_SHORT / BUY_TO_COVER
    qty: int
    price: float
    order_id: str
    time: datetime
