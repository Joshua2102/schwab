"""Historical 1-minute bars for blind backtests, with an on-disk cache.

Sources (pick with --source):
  alpaca  years of history (2016+). Needs ALPACA_API_KEY / ALPACA_SECRET_KEY in .env
          (a free Alpaca account works; data older than 15 min is free).
  schwab  last ~48 days of 1-minute bars, using your Schwab login.
  yahoo   last ~30 days, no account needed (unofficial; good for quick tests).

Each day is saved to data_cache/<SYMBOL>/<date>.json the first time, so it is
only downloaded once. Market holidays are cached as "closed".
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
log = logging.getLogger("history")


@dataclass
class DayBars:
    day: str
    open_ts: int       # epoch ms, regular-session open
    close_ts: int      # epoch ms, regular-session close (13:00 on early-close days)
    prev_close: float  # previous trading day's last regular-session price
    bars: list[dict]   # [{t (epoch ms, bar START), o, h, l, c, v}] regular session only


def _et(d: date, hh: int, mm: int) -> datetime:
    return datetime.combine(d, time(hh, mm), ET)


def _regular_only(d: date, bars: list[dict]) -> list[dict]:
    lo = int(_et(d, 9, 30).timestamp() * 1000)
    hi = int(_et(d, 16, 0).timestamp() * 1000)
    out = sorted((b for b in bars if lo <= b["t"] < hi), key=lambda b: b["t"])
    dedup = {b["t"]: b for b in out}
    return [dedup[k] for k in sorted(dedup)]


def _session_close(d: date, bars: list[dict]) -> datetime:
    """16:00, or 13:00 on early-close days (detected: no bars after 13:00)."""
    last = max(b["t"] for b in bars)
    one_pm = int(_et(d, 13, 0).timestamp() * 1000)
    return _et(d, 13, 0) if last < one_pm else _et(d, 16, 0)


# ------------------------------------------------------------------ sources
class AlpacaSource:
    URL = "https://data.alpaca.markets/v2/stocks/{sym}/bars"

    def __init__(self):
        key, secret = os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY")
        if not key or not secret:
            raise SystemExit("Alpaca source needs ALPACA_API_KEY and ALPACA_SECRET_KEY in .env")
        self.headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self.feed = os.environ.get("ALPACA_FEED", "sip")

    def bars(self, symbol: str, d: date) -> list[dict]:
        import httpx
        params = {"timeframe": "1Min", "start": _et(d, 9, 30).isoformat(), "end": _et(d, 16, 0).isoformat(),
                  "limit": 10000, "adjustment": "raw", "feed": self.feed}
        out, token = [], None
        while True:
            if token:
                params["page_token"] = token
            r = httpx.get(self.URL.format(sym=symbol), params=params, headers=self.headers, timeout=30)
            if r.status_code == 403 and self.feed == "sip":
                log.warning("Alpaca SIP feed not allowed on this plan; falling back to IEX feed")
                self.feed = params["feed"] = "iex"
                continue
            if r.status_code == 401:
                raise SystemExit("Alpaca rejected the API keys (401). Check ALPACA_API_KEY / ALPACA_SECRET_KEY.")
            r.raise_for_status()
            body = r.json()
            for b in body.get("bars") or []:
                t = datetime.fromisoformat(b["t"].replace("Z", "+00:00"))
                out.append(dict(t=int(t.timestamp() * 1000), o=b["o"], h=b["h"], l=b["l"], c=b["c"], v=b["v"]))
            token = body.get("next_page_token")
            if not token:
                return out


class SchwabSource:
    def __init__(self, cfg):
        from .auth import client_from_saved_token
        self.client = client_from_saved_token(cfg)

    def bars(self, symbol: str, d: date) -> list[dict]:
        r = self.client.get_price_history_every_minute(
            symbol, start_datetime=_et(d, 9, 30), end_datetime=_et(d, 16, 0), need_extended_hours_data=False)
        r.raise_for_status()
        return [dict(t=int(c["datetime"]), o=c["open"], h=c["high"], l=c["low"], c=c["close"], v=c["volume"])
                for c in r.json().get("candles", [])]


class YahooSource:
    def bars(self, symbol: str, d: date) -> list[dict]:
        try:
            import yfinance as yf
        except ImportError:
            raise SystemExit("Yahoo source needs:  .venv\\Scripts\\python -m pip install yfinance")
        if (date.today() - d).days > 29:
            raise SystemExit(f"Yahoo only has 1-minute bars for the last ~30 days ({d} is too old). "
                             "Use --source alpaca for older days.")
        df = yf.Ticker(symbol).history(start=d.isoformat(), end=(d + timedelta(days=1)).isoformat(),
                                       interval="1m", prepost=False, auto_adjust=False)
        out = []
        for ts, row in df.iterrows():
            out.append(dict(t=int(ts.to_pydatetime().astimezone(timezone.utc).timestamp() * 1000),
                            o=float(row["Open"]), h=float(row["High"]), l=float(row["Low"]),
                            c=float(row["Close"]), v=float(row["Volume"])))
        return out


def make_source(name: str, cfg=None):
    if name == "alpaca":
        return AlpacaSource()
    if name == "schwab":
        return SchwabSource(cfg)
    if name == "yahoo":
        return YahooSource()
    raise SystemExit(f"Unknown source '{name}' (use alpaca, schwab or yahoo)")


# -------------------------------------------------------------------- store
class HistoryStore:
    def __init__(self, source, cache_dir: Path, symbol: str):
        self.source = source
        self.symbol = symbol
        self.dir = Path(cache_dir) / symbol
        self.dir.mkdir(parents=True, exist_ok=True)

    def _raw_day(self, d: date) -> list[dict] | None:
        """Regular-session bars for d, or None if the market was closed."""
        f = self.dir / f"{d.isoformat()}.json"
        if f.exists():
            saved = json.loads(f.read_text(encoding="utf-8"))
            return None if saved.get("closed") else saved["bars"]
        if d.weekday() >= 5:
            return None
        if d >= datetime.now(ET).date():
            raise SystemExit(f"{d} is today or in the future - only finished days can be replayed.")
        bars = _regular_only(d, self.source.bars(self.symbol, d))
        if len(bars) < 100:            # holiday / no data
            f.write_text(json.dumps({"closed": True}), encoding="utf-8")
            return None
        f.write_text(json.dumps({"bars": bars}), encoding="utf-8")
        return bars

    def previous_trading_day(self, d: date) -> tuple[date, list[dict]] | None:
        for back in range(1, 10):
            p = d - timedelta(days=back)
            bars = self._raw_day(p)
            if bars:
                return p, bars
        return None

    def day(self, d: date) -> DayBars | None:
        bars = self._raw_day(d)
        if not bars:
            return None
        prev = self.previous_trading_day(d)
        if not prev:
            return None
        p_day, p_bars = prev
        p_close_ms = int(_session_close(p_day, p_bars).timestamp() * 1000)
        prev_close = [b for b in p_bars if b["t"] < p_close_ms][-1]["c"]
        return DayBars(day=d.isoformat(), open_ts=int(_et(d, 9, 30).timestamp() * 1000),
                       close_ts=int(_session_close(d, bars).timestamp() * 1000),
                       prev_close=float(prev_close), bars=bars)


__all__ = ["DayBars", "HistoryStore", "make_source", "asdict"]


# ======================================================================
# DAILY bars (for the averages, and for long multi-year swing backtests)
# ======================================================================
from .indicators import DailyBar  # noqa: E402


def _daily_yahoo(symbol: str, start: date, end: date) -> list[DailyBar]:
    try:
        import yfinance as yf
    except ImportError:
        raise SystemExit("Yahoo source needs:  .venv\Scripts\python -m pip install yfinance")
    df = yf.Ticker(symbol).history(start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                                   interval="1d", auto_adjust=False)
    return [DailyBar(ts.date().isoformat(), float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"]))
            for ts, r in df.iterrows()]


def _daily_alpaca(symbol: str, start: date, end: date) -> list[DailyBar]:
    import httpx
    src = AlpacaSource()
    params = {"timeframe": "1Day", "start": start.isoformat(), "end": end.isoformat(), "limit": 10000,
              "adjustment": "split", "feed": src.feed}
    out, token = [], None
    while True:
        if token:
            params["page_token"] = token
        r = httpx.get(AlpacaSource.URL.format(sym=symbol), params=params, headers=src.headers, timeout=30)
        r.raise_for_status()
        body = r.json()
        for b in body.get("bars") or []:
            d = datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET).date()
            out.append(DailyBar(d.isoformat(), b["o"], b["h"], b["l"], b["c"]))
        token = body.get("next_page_token")
        if not token:
            return out


class DailyStore:
    """All daily bars per symbol, cached in data_cache/daily/<SYMBOL>.json."""

    def __init__(self, source_name: str, cache_dir: Path, cfg=None):
        self.source_name = source_name
        self.cfg = cfg
        self.dir = Path(cache_dir) / "daily"
        self.dir.mkdir(parents=True, exist_ok=True)

    def _fetch(self, symbol, start, end) -> list[DailyBar]:
        if self.source_name == "alpaca":
            return _daily_alpaca(symbol, start, end)
        if self.source_name == "schwab":
            from .broker import SchwabData
            return SchwabData(SchwabSource(self.cfg).client).daily_bars(symbol, end + timedelta(days=1), 5000)
        return _daily_yahoo(symbol, start, end)

    def get(self, symbol: str, start: date, end: date) -> list[DailyBar]:
        f = self.dir / f"{symbol}.json"
        if f.exists():
            saved = json.loads(f.read_text(encoding="utf-8"))
            if saved["from"] <= start.isoformat() and saved["to"] >= end.isoformat():
                return [DailyBar(**b) for b in saved["bars"]]
        bars = self._fetch(symbol, start, end)
        bars = [b for b in bars if start.isoformat() <= b.day <= end.isoformat()]
        f.write_text(json.dumps({"from": start.isoformat(), "to": end.isoformat(),
                                 "bars": [asdict(b) for b in bars]}), encoding="utf-8")
        return bars


def synth_day_from_daily(bar: DailyBar, prev_close: float) -> DayBars:
    """Daily-resolution replay: the day is revealed in 4 steps -
    9:30 open, 10:30 first extreme, 12:30 second extreme, 15:00 close
    (low first on up days, high first on down days). Coarser than minute data."""
    d = date.fromisoformat(bar.day)
    first, second = (bar.l, bar.h) if bar.c >= bar.o else (bar.h, bar.l)
    pts = [((9, 30), bar.o), ((10, 30), first), ((12, 30), second), ((15, 0), bar.c)]
    bars = [dict(t=int(_et(d, hh, mm).timestamp() * 1000), o=p, h=p, l=p, c=p, v=0) for (hh, mm), p in pts]
    # hold each step's price until the next step
    return DayBars(day=bar.day, open_ts=int(_et(d, 9, 30).timestamp() * 1000),
                   close_ts=int(_et(d, 16, 0).timestamp() * 1000), prev_close=prev_close, bars=bars)
