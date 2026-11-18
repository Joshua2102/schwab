"""Price averages and indicators, computed ONLY from finished days (never today's close).

Averages:
  sma  simple moving average  - plain average of the last N closes (every day counts the same)
  ema  exponential moving avg - recent days count more, so it reacts faster

Band widths (how far from the average counts as "cheap" / "expensive"):
  pct    fixed percent of the average            (e.g. 3% below)
  stdev  standard deviations of the last N closes (Bollinger Bands; adapts to each stock's normal swings)
  atr    multiples of Average True Range          (Keltner-style; adapts to the daily trading range)
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class DailyBar:
    day: str
    o: float
    h: float
    l: float
    c: float


def sma(closes: list[float], n: int) -> float | None:
    if len(closes) < n or n <= 0:
        return None
    return sum(closes[-n:]) / n


def ema(closes: list[float], n: int) -> float | None:
    if len(closes) < n or n <= 0:
        return None
    k = 2 / (n + 1)
    value = sum(closes[:n]) / n            # seed with the first SMA, then roll forward
    for c in closes[n:]:
        value = c * k + value * (1 - k)
    return value


def stdev(closes: list[float], n: int) -> float | None:
    if len(closes) < n or n <= 1:
        return None
    window = closes[-n:]
    m = sum(window) / n
    return math.sqrt(sum((c - m) ** 2 for c in window) / n)   # population sd, as Bollinger used


def atr(bars: list[DailyBar], n: int = 14) -> float | None:
    if len(bars) < n + 1:
        return None
    trs = []
    for prev, cur in zip(bars[-n - 1:-1], bars[-n:]):
        trs.append(max(cur.h - cur.l, abs(cur.h - prev.c), abs(cur.l - prev.c)))
    return sum(trs) / n


def avg_daily_move(bars: list[DailyBar], n: int = 5) -> float | None:
    """Average high-to-low range ($) over the last n finished days: how much the stock typically moves in a day."""
    if len(bars) < n or n <= 0:
        return None
    return sum(b.h - b.l for b in bars[-n:]) / n


def drop_from_peak(bars: list[DailyBar], price: float, n: int = 5) -> float | None:
    """How far (%) the price is below the highest close of the last n finished days. 0 if not below."""
    if len(bars) < n or n <= 0:
        return None
    peak = max(b.c for b in bars[-n:])
    return max(0.0, (1 - price / peak) * 100) if peak else None


def rsi(closes: list[float], n: int = 14) -> float | None:
    """Wilder's RSI (0-100). Under ~30 = oversold."""
    if len(closes) < n + 1:
        return None
    gains, losses = [], []
    for a, b in zip(closes[:-1], closes[1:]):
        gains.append(max(b - a, 0))
        losses.append(max(a - b, 0))
    avg_g = sum(gains[:n]) / n
    avg_l = sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        avg_g = (avg_g * (n - 1) + g) / n
        avg_l = (avg_l * (n - 1) + l) / n
    if avg_l == 0:
        return 100.0
    return 100 - 100 / (1 + avg_g / avg_l)


def average(kind: str, closes: list[float], n: int) -> float | None:
    if kind == "sma":
        return sma(closes, n)
    if kind == "ema":
        return ema(closes, n)
    raise ValueError(f"unknown average '{kind}' (use sma or ema)")


def band_unit(kind: str, bars: list[DailyBar], n: int, avg: float) -> float | None:
    """Dollar size of ONE unit of band width for this stock today."""
    if kind == "pct":
        return avg / 100
    if kind == "stdev":
        return stdev([b.c for b in bars], n)
    if kind == "atr":
        return atr(bars, 14)
    raise ValueError(f"unknown band '{kind}' (use pct, stdev or atr)")
