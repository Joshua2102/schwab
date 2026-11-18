"""The bot's memory of EVERY share it bought: exact price, quantity, time.

Only shares in this ledger are ever sold by the bot - anything else you own in
the account is never touched.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Lot:
    qty: int
    price: float
    time: str


@dataclass
class Holding:
    symbol: str
    lots: list[Lot] = field(default_factory=list)
    adds: int = 0                 # extra buys made while it was falling
    alert_level: int = 0          # how many loss heads-ups were already sent
    opened: str = ""
    paused: str = ""              # safety net tripped: why/when. No more buys until all of it is sold.

    @property
    def qty(self) -> int:
        return sum(l.qty for l in self.lots)

    @property
    def cost(self) -> float:
        return sum(l.qty * l.price for l in self.lots)

    @property
    def avg_cost(self) -> float:
        return self.cost / self.qty if self.qty else 0.0

    @property
    def last_buy_price(self) -> float:
        return self.lots[-1].price if self.lots else 0.0


class Ledger:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.holdings: dict[str, Holding] = {}
        if self.path.exists():
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            for sym, h in raw.items():
                self.holdings[sym] = Holding(sym, [Lot(**l) for l in h["lots"]], h.get("adds", 0),
                                             h.get("alert_level", 0), h.get("opened", ""), h.get("paused", ""))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({s: asdict(h) for s, h in self.holdings.items()}, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, symbol: str) -> Holding | None:
        return self.holdings.get(symbol)

    def record_buy(self, symbol: str, qty: int, price: float, when: str) -> Holding:
        h = self.holdings.get(symbol)
        if h is None:
            h = self.holdings[symbol] = Holding(symbol, opened=when)
        elif h.lots:
            h.adds += 1
        h.lots.append(Lot(qty, round(price, 4), when))
        self.save()
        return h

    def record_sell(self, symbol: str, qty: int) -> None:
        """Remove sold shares, oldest lots first (FIFO, like the default tax-lot method)."""
        h = self.holdings[symbol]
        left = qty
        while left > 0 and h.lots:
            lot = h.lots[0]
            take = min(lot.qty, left)
            lot.qty -= take
            left -= take
            if lot.qty == 0:
                h.lots.pop(0)
        if not h.lots:
            del self.holdings[symbol]
        self.save()

    def shrink_to(self, symbol: str, broker_qty: int) -> int:
        """If you sold shares yourself, trim the ledger to what's really there. Returns shares removed."""
        h = self.holdings.get(symbol)
        if not h or broker_qty >= h.qty:
            return 0
        removed = h.qty - max(broker_qty, 0)
        self.record_sell(symbol, removed)
        return removed
