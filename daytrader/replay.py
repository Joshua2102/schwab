"""Blind replay: a stand-in for SchwabData that only reveals the past.

One ReplayData = ONE trading day for every symbol on the watchlist. Future days
are never loaded. Inside the day, the bot only sees data up to the simulated
clock's "now":

  * minute_candles() returns only bars that have FINISHED by now (a bar that
    starts at 15:29 is visible from 15:30:00 on) - like live Schwab history.
  * quote()/quotes() return the price at this moment. Inside the current minute
    the price walks the bar's open -> low/high -> high/low -> close in 15-second
    steps, so stops trigger intra-minute the way they would live. A later part
    of the bar is never shown early.

`peek_attempts` counts requests for data after "now" (clipped, the way live
Schwab simply wouldn't have it yet).
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, timezone

from .history import DayBars
from .models import Quote

BAR_MS = 60_000
STEP_MS = 15_000


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class ReplayData:
    def __init__(self, clock, bars_by_symbol: dict[str, DayBars], spread_bps: float = 0.3,
                 daily: dict[str, list] | None = None):
        if not bars_by_symbol:
            raise ValueError("no symbols to replay")
        self.clock = clock
        self._daily = daily or {}
        self._bars = bars_by_symbol
        self._starts = {s: [b["t"] for b in db.bars] for s, db in bars_by_symbol.items()}
        self._any = next(iter(bars_by_symbol.values()))
        self.day = date.fromisoformat(self._any.day)
        self.spread_bps = spread_bps
        self.peek_attempts = 0

    def _db(self, symbol: str) -> DayBars:
        if symbol not in self._bars:
            raise RuntimeError(f"no replay data for {symbol} on {self.day}")
        return self._bars[symbol]

    def _price_now(self, symbol: str, now_ms: int) -> float:
        db, starts = self._db(symbol), self._starts[symbol]
        i = bisect_right(starts, now_ms) - 1          # last bar that has STARTED
        if i < 0:
            return db.prev_close                      # before the open
        bar = db.bars[i]
        offset = now_ms - bar["t"]
        if offset >= BAR_MS:
            return bar["c"]                           # finished bar (or no trades since): last close
        path = [bar["o"], bar["l"], bar["h"], bar["c"]] if bar["c"] >= bar["o"] \
            else [bar["o"], bar["h"], bar["l"], bar["c"]]
        return path[min(offset // STEP_MS, 3)]

    # ------------------------------------------------- SchwabData interface
    def quote(self, symbol: str) -> Quote:
        now = self.clock.now()
        price = self._price_now(symbol, _ms(now))
        half = max(0.005, price * self.spread_bps / 10_000 / 2)
        return Quote(symbol, round(price - half, 4), round(price + half, 4), price,
                     self._db(symbol).prev_close, now)

    def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Symbols with no data today (not listed yet, halted) are simply left out."""
        return {s: self.quote(s) for s in symbols if s in self._bars}

    def daily_bars(self, symbol: str, before: date, n: int = 260) -> list:
        """Finished daily bars strictly BEFORE today's replay day - never today, never the future."""
        if before > self.day:
            self.peek_attempts += 1
            before = self.day
        return [b for b in self._daily.get(symbol, []) if b.day < before.isoformat()][-n:]

    def minute_candles(self, symbol: str, start: datetime, end: datetime):
        now = self.clock.now()
        if end > now:
            self.peek_attempts += 1
        cutoff = min(_ms(end), _ms(now))
        lo = _ms(start)
        db = self._db(symbol)
        candles = [dict(datetime=b["t"], open=b["o"], high=b["h"], low=b["l"], close=b["c"], volume=b["v"])
                   for b in db.bars if b["t"] >= lo and b["t"] + BAR_MS <= cutoff]
        return candles, db.prev_close

    def regular_session(self, day: date):
        if day != self.day:
            return None
        return (datetime.fromtimestamp(self._any.open_ts / 1000, tz=timezone.utc),
                datetime.fromtimestamp(self._any.close_ts / 1000, tz=timezone.utc))
