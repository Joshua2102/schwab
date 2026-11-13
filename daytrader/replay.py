"""Blind replay: a stand-in for SchwabData that only reveals the past.

The full day's bars sit inside this object, but the ONLY way the bot can see
them is through quote() / minute_candles(), and both cut everything off at the
simulated clock's "now":

  * minute_candles() returns only bars that have FINISHED by now (a bar that
    starts at 15:29 is visible from 15:30:00 on) - like live Schwab history.
  * quote() returns the price at this moment. Inside the current minute it walks
    the bar's open -> low/high -> high/low -> close in 15-second steps, so stop
    losses can trigger intra-minute the way they would live. It never shows a
    later part of the bar early.

`peek_attempts` counts requests for data after "now" (they get clipped, the way
live Schwab would simply not have it yet) so you can see if a strategy tried.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone

from .history import DayBars
from .models import Quote

BAR_MS = 60_000
STEP_MS = 15_000


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class ReplayData:
    def __init__(self, clock, symbol: str, days: dict[date, DayBars], spread_bps: float = 0.3):
        self.clock = clock
        self.symbol = symbol
        self._days = days
        self.spread_bps = spread_bps
        self.peek_attempts = 0
        self._starts: dict[date, list[int]] = {d: [b["t"] for b in db.bars] for d, db in days.items()}

    # ------------------------------------------------------------- helpers
    def _day_for(self, now: datetime) -> date | None:
        for d, db in self._days.items():
            if db.open_ts - 3_600_000 <= _ms(now) <= db.close_ts + 3_600_000:
                return d
        return None

    def _price_now(self, db: DayBars, starts: list[int], now_ms: int) -> float:
        i = bisect_right(starts, now_ms) - 1          # last bar that has STARTED
        if i < 0:
            return db.prev_close                      # before the open
        bar = db.bars[i]
        offset = now_ms - bar["t"]
        if offset >= BAR_MS:
            return bar["c"]                           # bar finished (or a gap): last close
        path = [bar["o"], bar["l"], bar["h"], bar["c"]] if bar["c"] >= bar["o"] \
            else [bar["o"], bar["h"], bar["l"], bar["c"]]
        return path[min(offset // STEP_MS, 3)]

    # ------------------------------------------------- SchwabData interface
    def quote(self, symbol: str) -> Quote:
        now = self.clock.now()
        d = self._day_for(now)
        if d is None:
            raise RuntimeError(f"replay has no data for {now.isoformat()}")
        db = self._days[d]
        price = self._price_now(db, self._starts[d], _ms(now))
        half = max(0.005, price * self.spread_bps / 10_000 / 2)
        return Quote(symbol, round(price - half, 4), round(price + half, 4), price, db.prev_close, now)

    def minute_candles(self, symbol: str, start: datetime, end: datetime):
        now = self.clock.now()
        d = self._day_for(now)
        if d is None:
            return [], 0.0
        if end > now:
            self.peek_attempts += 1
        cutoff = min(_ms(end), _ms(now))
        lo = _ms(start)
        candles = [dict(datetime=b["t"], open=b["o"], high=b["h"], low=b["l"], close=b["c"], volume=b["v"])
                   for b in self._days[d].bars
                   if b["t"] >= lo and b["t"] + BAR_MS <= cutoff]
        return candles, self._days[d].prev_close

    def regular_session(self, day: date):
        db = self._days.get(day)
        if not db:
            return None
        return (datetime.fromtimestamp(db.open_ts / 1000, tz=timezone.utc),
                datetime.fromtimestamp(db.close_ts / 1000, tz=timezone.utc))
