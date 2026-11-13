"""Talking to Schwab (data + real orders) and a paper broker for dry runs.

Both brokers expose the same methods, so the bot code never changes when you
flip from dry_run to live:
    account() / position(symbol) / has_open_order(symbol)
    submit(symbol, side, qty, ref_quote) -> Fill | None
"""
from __future__ import annotations

import json
import logging
import time as _time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

from .models import Account, Fill, Position, Quote

log = logging.getLogger("broker")

BUY_SIDES = {"BUY", "BUY_TO_COVER"}


def _ms_to_dt(ms) -> datetime:
    return datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc)


# ---------------------------------------------------------------- Schwab data
class SchwabData:
    """Read-only market data from Schwab (used in BOTH dry_run and live)."""

    def __init__(self, client):
        self.client = client

    @staticmethod
    def _parse(symbol: str, q: dict) -> Quote:
        stamp = max(q.get("quoteTime", 0) or 0, q.get("tradeTime", 0) or 0)
        return Quote(symbol=symbol, bid=float(q.get("bidPrice", 0)), ask=float(q.get("askPrice", 0)),
                     last=float(q.get("lastPrice", 0)), prev_close=float(q.get("closePrice", 0)),
                     time=_ms_to_dt(stamp))

    def quote(self, symbol: str) -> Quote:
        return self.quotes([symbol])[symbol]

    def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """ONE request for the whole watchlist (Schwab allows ~120 requests/min)."""
        r = self.client.get_quotes(symbols)
        r.raise_for_status()
        body = r.json()
        missing = [s for s in symbols if s not in body or "quote" not in body[s]]
        if missing:
            raise RuntimeError(f"Schwab returned no quote for {missing} (bad symbol?)")
        return {s: self._parse(s, body[s]["quote"]) for s in symbols}

    def daily_bars(self, symbol: str, before: date, n: int = 260) -> list:
        """Finished daily bars BEFORE `before` (never today's unfinished day)."""
        from datetime import timedelta as _td
        from .indicators import DailyBar
        start = datetime.combine(before - _td(days=int(n * 1.6) + 10), datetime.min.time(), timezone.utc)
        end = datetime.combine(before, datetime.min.time(), timezone.utc)
        r = self.client.get_price_history_every_day(symbol, start_datetime=start, end_datetime=end)
        r.raise_for_status()
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        out = []
        for c in r.json().get("candles", []):
            d = datetime.fromtimestamp(c["datetime"] / 1000, tz=et).date()
            if d < before:
                out.append(DailyBar(d.isoformat(), float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])))
        return out[-n:]

    def minute_candles(self, symbol: str, start: datetime, end: datetime) -> tuple[list[dict], float]:
        r = self.client.get_price_history_every_minute(
            symbol, start_datetime=start, end_datetime=end, need_previous_close=True)
        r.raise_for_status()
        body = r.json()
        return body.get("candles", []), float(body.get("previousClose") or 0)

    def regular_session(self, day: date) -> tuple[datetime, datetime] | None:
        """(open, close) for regular hours, or None if the market is closed.
        Handles early-close days (e.g. 1:00 pm the day after Thanksgiving)."""
        from schwab.client import Client
        r = self.client.get_market_hours([Client.MarketHours.Market.EQUITY], date=day)
        r.raise_for_status()
        for market in r.json().values():
            for info in market.values():
                if not info.get("isOpen"):
                    continue
                sessions = (info.get("sessionHours") or {}).get("regularMarket") or []
                if sessions:
                    return (datetime.fromisoformat(sessions[0]["start"]),
                            datetime.fromisoformat(sessions[-1]["end"]))
        return None


# -------------------------------------------------------------- Schwab orders
class SchwabBroker:
    """REAL orders. Only constructed when mode == live."""

    def __init__(self, client, account_hash: str, fill_timeout_s: float = 20):
        self.client = client
        self.account_hash = account_hash
        self.fill_timeout_s = fill_timeout_s
        self._open_orders: dict[str, str] = {}   # symbol -> order id we are waiting on

    @staticmethod
    def pick_account_hash(client, last4: str | None) -> str:
        r = client.get_account_numbers()
        r.raise_for_status()
        accounts = r.json()
        if last4:
            accounts = [a for a in accounts if str(a["accountNumber"]).endswith(str(last4))]
        if len(accounts) != 1:
            raise RuntimeError(
                f"Found {len(accounts)} matching Schwab accounts; set schwab.account_last4 in config.yaml")
        return accounts[0]["hashValue"]

    def _raw_account(self) -> dict:
        from schwab.client import Client
        r = self.client.get_account(self.account_hash, fields=[Client.Account.Fields.POSITIONS])
        r.raise_for_status()
        return r.json()["securitiesAccount"]

    def account(self) -> Account:
        acct = self._raw_account()
        bal = acct.get("currentBalances", {})
        equity = float(bal.get("liquidationValue") or bal.get("equity") or 0)
        if acct.get("type") == "CASH":
            cash = float(bal.get("cashAvailableForTrading") or 0)   # settled cash only
        else:
            # Never borrow: in a margin account use real cash, not margin buying power.
            cash_bal = bal.get("cashBalance")
            if cash_bal is None:
                cash_bal = equity - float(bal.get("longMarketValue") or 0)
            cash = min(float(bal.get("buyingPower") or 0), float(cash_bal))
        return Account(equity=equity, buying_power=max(cash, 0.0))

    def positions(self) -> dict[str, Position]:
        out = {}
        for p in self._raw_account().get("positions", []) or []:
            sym = p.get("instrument", {}).get("symbol")
            qty = int(round(float(p.get("longQuantity", 0)) - float(p.get("shortQuantity", 0))))
            if sym and qty:
                out[sym] = Position(sym, qty, float(p.get("averagePrice", 0)))
        return out

    def position(self, symbol: str) -> Position | None:
        return self.positions().get(symbol)

    def all_positions(self) -> dict[str, Position]:
        return self.positions()

    def has_open_order(self, symbol: str) -> bool:
        return symbol in self._open_orders

    def submit(self, symbol: str, side: str, qty: int, ref_quote: Quote) -> Fill | None:
        """Marketable LIMIT order (never a plain market order): buys at ask + 0.1%,
        sells at bid - 0.1%. Waits for the fill; cancels whatever is left after the timeout."""
        from schwab.orders import equities
        from schwab.utils import Utils

        if side in BUY_SIDES:
            limit = round(ref_quote.ask * 1.001, 2)
        else:
            limit = round(ref_quote.bid * 0.999, 2)
        builders = {
            "BUY": equities.equity_buy_limit,
            "SELL": equities.equity_sell_limit,
            "SELL_SHORT": equities.equity_sell_short_limit,
            "BUY_TO_COVER": equities.equity_buy_to_cover_limit,
        }
        spec = builders[side](symbol, qty, f"{limit:.2f}")
        r = self.client.place_order(self.account_hash, spec)
        if r.status_code not in (200, 201):
            log.error("Schwab rejected %s %s x%d @ %.2f: HTTP %s %s",
                      side, symbol, qty, limit, r.status_code, r.text[:500])
            return None
        order_id = str(Utils(self.client, self.account_hash).extract_order_id(r))
        self._open_orders[symbol] = order_id
        log.info("LIVE order %s placed: %s %s x%d limit %.2f", order_id, side, symbol, qty, limit)
        try:
            return self._wait_for_fill(symbol, side, order_id)
        finally:
            self._open_orders.pop(symbol, None)

    def _wait_for_fill(self, symbol: str, side: str, order_id: str) -> Fill | None:
        deadline = _time.monotonic() + self.fill_timeout_s
        order = {}
        while _time.monotonic() < deadline:
            order = self.client.get_order(order_id, self.account_hash).json()
            if order.get("status") in ("FILLED", "REJECTED", "CANCELED", "EXPIRED"):
                break
            _time.sleep(1)
        if order.get("status") != "FILLED":
            log.warning("Order %s status %s after %ss -> cancelling remainder",
                        order_id, order.get("status"), self.fill_timeout_s)
            self.client.cancel_order(order_id, self.account_hash)
            _time.sleep(1)
            order = self.client.get_order(order_id, self.account_hash).json()
        legs = [leg for act in order.get("orderActivityCollection", []) or []
                for leg in act.get("executionLegs", []) or []]
        filled = int(sum(float(l["quantity"]) for l in legs))
        if filled <= 0:
            return None
        avg = sum(float(l["price"]) * float(l["quantity"]) for l in legs) / filled
        return Fill(symbol, side, filled, round(avg, 4), order_id, datetime.now(timezone.utc))


# --------------------------------------------------------------- Paper broker
class PaperBroker:
    """Dry-run broker: real Schwab quotes in, pretend fills out. Nothing is sent to Schwab.
    Fills at the WORSE side of the spread plus slippage so results aren't flattering."""

    def __init__(self, state_file: Path, starting_cash: float, slippage_bps: float,
                 quote_fn: Callable[[str], Quote],
                 now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.state_file = Path(state_file)
        self.slippage = slippage_bps / 10_000
        self.quote_fn = quote_fn
        self.now_fn = now_fn
        self._counter = 0
        if self.state_file.exists():
            s = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.cash = float(s["cash"])
            self.positions = {k: Position(**v) for k, v in s["positions"].items()}
        else:
            self.cash = float(starting_cash)
            self.positions: dict[str, Position] = {}
            self._save()

    def _save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps({
            "cash": self.cash,
            "positions": {k: vars(v) for k, v in self.positions.items()},
        }, indent=2), encoding="utf-8")

    def account(self) -> Account:
        value = self.cash
        for sym, pos in self.positions.items():
            try:
                value += pos.qty * self.quote_fn(sym).mid
            except Exception:                      # no price right now (e.g. no data that day)
                value += pos.qty * pos.avg_price
        return Account(equity=value, buying_power=max(self.cash, 0))

    def position(self, symbol: str) -> Position | None:
        return self.positions.get(symbol)

    def all_positions(self) -> dict[str, Position]:
        return dict(self.positions)

    def has_open_order(self, symbol: str) -> bool:
        return False   # paper fills are instant

    def submit(self, symbol: str, side: str, qty: int, ref_quote: Quote) -> Fill | None:
        if side in BUY_SIDES:
            price = (ref_quote.ask or ref_quote.last) * (1 + self.slippage)
            signed = qty
        else:
            price = (ref_quote.bid or ref_quote.last) * (1 - self.slippage)
            signed = -qty
        price = round(price, 4)
        pos = self.positions.get(symbol)
        old_qty = pos.qty if pos else 0
        new_qty = old_qty + signed
        self.cash -= signed * price
        if new_qty == 0:
            self.positions.pop(symbol, None)
        elif old_qty == 0 or (old_qty > 0) != (new_qty > 0):
            self.positions[symbol] = Position(symbol, new_qty, price)
        elif abs(new_qty) > abs(old_qty):
            avg = (pos.avg_price * abs(old_qty) + price * qty) / abs(new_qty)
            self.positions[symbol] = Position(symbol, new_qty, round(avg, 4))
        else:
            self.positions[symbol] = Position(symbol, new_qty, pos.avg_price)
        self._save()
        self._counter += 1
        now = self.now_fn()
        oid = f"PAPER-{now:%Y%m%d%H%M%S}-{self._counter}"
        log.info("PAPER fill %s: %s %s x%d @ %.4f", oid, side, symbol, qty, price)
        return Fill(symbol, side, qty, price, oid, now)
