"""The trading rules. Pure functions: given past daily bars (finished days only),
today's live price and what we hold, decide what to do. No orders here.

Primary goal = profit. So:
  * SELL only at a profit: price >= average + sell_above AND >= cost + min_profit.
  * PROTECT PROFIT: a failing stock that is still above cost + min_profit is sold.
  * A LOSING sale is only ever PROPOSED (you must approve) when the stock is
    failing with no sign of an upswing AND the cash is needed.
  * Extra buys while falling only with rebound evidence.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import indicators as ind
from .indicators import DailyBar
from .ledger import Holding
from .watchlist import StockRule


@dataclass
class Levels:
    average: float
    buy_at: float
    sell_at: float          # before the "above cost" rule
    daily_move: float = 0.0  # average high-to-low range ($) of recent finished days


@dataclass
class Health:
    failing: bool
    rebound: bool
    reasons: list[str] = field(default_factory=list)


def levels(rule: StockRule, bars: list[DailyBar]) -> Levels | None:
    closes = [b.c for b in bars]
    avg = ind.average(rule.average, closes, rule.average_days)
    if avg is None:
        return None
    unit = ind.band_unit(rule.band, bars, rule.average_days, avg)
    if not unit:
        return None
    move = ind.avg_daily_move(bars, rule.move_days) or 0.0
    return Levels(avg, avg - rule.buy_below * unit, avg + rule.sell_above * unit, move)


def sell_target(rule: StockRule, lv: Levels, h: Holding) -> float:
    """The lowest price the bot will sell at on its own: above the band AND above cost
    (cost + min_profit_pct, and cost + min_profit_move average daily moves when that's set)."""
    return max(lv.sell_at, h.avg_cost * (1 + rule.min_profit_pct / 100),
               h.avg_cost + rule.min_profit_move * lv.daily_move)


def health(bars: list[DailyBar], price: float) -> Health:
    """Is the stock failing, or showing signs of a rebound? Uses finished days + live price."""
    closes = [b.c for b in bars]
    reasons: list[str] = []
    sma200 = ind.sma(closes, 200)
    sma50_now = ind.sma(closes, 50)
    sma50_before = ind.sma(closes[:-10], 50) if len(closes) > 60 else None
    rsi_now = ind.rsi(closes + [price], 14)
    yesterday = closes[-1] if closes else price
    recent = closes[-5:]
    worst_day = min((b / a - 1) * 100 for a, b in zip(closes[-6:-1], closes[-5:])) if len(closes) >= 6 else 0

    long_trend_up = sma200 is not None and price > sma200
    mid_trend_falling = sma50_now is not None and sma50_before is not None and sma50_now < sma50_before
    stuck_at_lows = bool(recent) and price <= min(recent) * 1.01 and price <= yesterday
    oversold = rsi_now is not None and rsi_now < 35
    turning_up = price > yesterday
    crashed = worst_day <= -12

    reasons.append(f"200-day avg {'n/a' if sma200 is None else f'{sma200:.2f}'}: "
                   f"{'price ABOVE (long-term uptrend)' if long_trend_up else 'price below / unknown'}")
    reasons.append(f"50-day avg {'falling' if mid_trend_falling else 'not falling'}")
    reasons.append(f"RSI {'n/a' if rsi_now is None else f'{rsi_now:.0f}'}"
                   f"{' (oversold)' if oversold else ''}")
    reasons.append("up today (turning up)" if turning_up else "not up today")
    if stuck_at_lows:
        reasons.append("stuck at its 5-day lows")
    if crashed:
        reasons.append(f"crashed {worst_day:.1f}% in one day recently (news?)")

    # sustained downtrend: 50-day average clearly under the 200-day (a "death cross") and still falling
    downtrend = sma200 is not None and sma50_now is not None and sma50_now < sma200 * 0.99
    if downtrend:
        reasons.append("50-day avg is below the 200-day avg (sustained downtrend)")
    failing = (not long_trend_up) and mid_trend_falling and downtrend and stuck_at_lows
    rebound = long_trend_up and oversold and turning_up and not crashed
    return Health(failing, rebound, reasons)


def want_buy(rule: StockRule, lv: Levels | None, price: float) -> bool:
    return rule.enabled and lv is not None and price <= lv.buy_at


def want_add(rule: StockRule, lv: Levels | None, h: Holding, price: float, hl: Health) -> bool:
    return (rule.enabled and lv is not None and not h.paused and h.adds < rule.max_adds
            and price <= h.last_buy_price * (1 - rule.add_step_pct / 100)
            and price <= lv.buy_at and hl.rebound)


def safety_net_trips(rule: StockRule, bars: list[DailyBar], h: Holding, price: float) -> float | None:
    """SAFETY NET: returns the drop % if the stock fell drop_stop_pct+ from its highest close of the
    last drop_stop_days while the bot holds it (and the net hasn't tripped already), else None."""
    if rule.drop_stop_pct <= 0 or h.paused:
        return None
    drop = ind.drop_from_peak(bars, price, rule.drop_stop_days)
    return drop if drop is not None and drop >= rule.drop_stop_pct - 1e-9 else None   # 1e-9: float rounding


def loss_pct(h: Holding, price: float) -> float:
    return (1 - price / h.avg_cost) * 100 if h.avg_cost else 0.0


def next_alert_due(rule: StockRule, h: Holding, price: float) -> bool:
    """Heads-up when down loss_alert_pct, then again at 2x, 3x ... (information only)."""
    return rule.loss_alert_pct > 0 and loss_pct(h, price) >= rule.loss_alert_pct * (h.alert_level + 1)
