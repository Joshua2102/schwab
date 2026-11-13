"""Market intraday momentum (Gao, Han, Li & Zhou, JFE 2018).

Signal  = return from yesterday's close to 10:00 ET (the "first half hour").
Trade   = if the signal is up, buy 30 minutes before the close; if down and
          shorting is allowed, short. Always flat just before the bell.

This is the one intraday pattern with peer-reviewed support in the research
report. It is a WEAK edge: expect small wins/losses and let costs be the judge.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta


@dataclass
class Signal:
    direction: int      # +1 buy, -1 short, 0 no trade
    morning_return_pct: float
    reason: str


@dataclass
class Schedule:
    open: datetime
    close: datetime
    entry_start: datetime
    entry_end: datetime     # stop trying to enter after this
    exit_at: datetime


def build_schedule(market_open: datetime, market_close: datetime,
                   entry_minutes_before_close: int, exit_minutes_before_close: int) -> Schedule:
    entry_start = market_close - timedelta(minutes=entry_minutes_before_close)
    exit_at = market_close - timedelta(minutes=exit_minutes_before_close)
    entry_end = min(entry_start + timedelta(minutes=5), exit_at - timedelta(minutes=5))
    return Schedule(market_open, market_close, entry_start, entry_end, exit_at)


def price_at_1000(candles: list[dict], session_open: datetime) -> float | None:
    """Close of the last 1-minute bar that STARTS before open+30min (the 9:59 bar).

    candles: Schwab price-history candles ({'datetime': epoch ms, 'close': ...}).
    """
    cutoff_ms = int((session_open + timedelta(minutes=30)).timestamp() * 1000)
    open_ms = int(session_open.timestamp() * 1000)
    eligible = [c for c in candles if open_ms <= c["datetime"] < cutoff_ms]
    if not eligible:
        return None
    return float(max(eligible, key=lambda c: c["datetime"])["close"])


def compute_signal(prev_close: float, price_10am: float | None, *,
                   long_only: bool, min_signal_pct: float) -> Signal:
    if not prev_close or price_10am is None:
        return Signal(0, 0.0, "missing data for the morning signal")
    r = (price_10am / prev_close - 1) * 100
    if abs(r) < min_signal_pct:
        return Signal(0, r, f"morning move {r:+.3f}% smaller than threshold {min_signal_pct}%")
    if r > 0:
        return Signal(1, r, f"up morning ({r:+.3f}%) -> buy into the close")
    if r < 0 and not long_only:
        return Signal(-1, r, f"down morning ({r:+.3f}%) -> short into the close")
    return Signal(0, r, f"down morning ({r:+.3f}%) and long-only -> sit out")


def stop_price(entry_price: float, direction: int, stop_loss_pct: float) -> float:
    move = entry_price * stop_loss_pct / 100
    return round(entry_price - move if direction > 0 else entry_price + move, 2)


REGULAR_OPEN = time(9, 30)
