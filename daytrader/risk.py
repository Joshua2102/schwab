"""The single risk gate. EVERY order goes through here.

Because the bot never sells at a loss on its own, protection works on the BUY
side: caps on how much goes into one stock and into the market in total, a cash
reserve, and automatic pauses on NEW buys after a bad day or a big drawdown.
Plus the runaway-order throttle, stale-price check and kill switch.
"""
from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


@dataclass
class RiskLimits:
    max_open_positions: int = 10
    max_dollars_per_stock: float = 3000      # total in one stock, including extra buys
    max_total_invested_pct: float = 90       # all positions together vs account value
    min_cash_reserve: float = 0              # never spend below this much cash
    max_buys_per_day: int = 10
    max_orders_per_minute: int = 5
    max_quote_age_seconds: float = 120
    pause_buys_daily_drop_pct: float = 5     # account down this much today -> no new buys today
    pause_buys_drawdown_pct: float = 20      # down this much from peak -> no new buys until you reset
    kill_switch_file: str = "STOP_TRADING"   # file present -> NO orders at all

    @classmethod
    def from_config(cls, cfg: dict) -> "RiskLimits":
        return cls(**{k: v for k, v in (cfg or {}).items() if k in cls.__dataclass_fields__})


@dataclass
class DayState:
    day: str
    start_equity: float
    peak_equity: float
    buys_today: int = 0


@dataclass
class Decision:
    ok: bool
    reason: str = ""
    qty: int = 0


class RiskManager:
    def __init__(self, limits: RiskLimits, state_dir: Path, bot_dir: Path):
        self.limits = limits
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.bot_dir = Path(bot_dir)
        self._orders: deque[datetime] = deque()
        self.state: DayState | None = None

    def _file(self) -> Path:
        return self.state_dir / "risk_state.json"

    def _save(self) -> None:
        if self.state:
            self._file().write_text(json.dumps(asdict(self.state), indent=2), encoding="utf-8")

    def start_day(self, today: date, equity: float) -> DayState:
        saved = None
        if self._file().exists():
            try:
                saved = json.loads(self._file().read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = None
        peak = max(equity, float(saved.get("peak_equity", 0)) if saved else 0)
        if saved and saved.get("day") == today.isoformat():
            self.state = DayState(**{**saved, "peak_equity": peak})
        else:
            self.state = DayState(today.isoformat(), equity, peak)
        self._save()
        return self.state

    def kill_switch_on(self) -> bool:
        return (self.bot_dir / self.limits.kill_switch_file).exists()

    def buy_pause_reason(self, equity: float) -> str | None:
        s = self.state
        if s is None:
            return "risk state not started"
        if equity > s.peak_equity:
            s.peak_equity = equity
            self._save()
        lim = self.limits
        if s.start_equity and (s.start_equity - equity) / s.start_equity * 100 >= lim.pause_buys_daily_drop_pct:
            return f"account down {lim.pause_buys_daily_drop_pct}%+ today - no new buys today"
        if s.peak_equity and (s.peak_equity - equity) / s.peak_equity * 100 >= lim.pause_buys_drawdown_pct:
            return (f"account {lim.pause_buys_drawdown_pct}%+ below its peak ({s.peak_equity:,.2f}) - "
                    "no new buys until you delete state/*/risk_state.json")
        return None

    def _rate_ok(self, now: datetime) -> bool:
        cutoff = now - timedelta(minutes=1)
        while self._orders and self._orders[0] < cutoff:
            self._orders.popleft()
        return len(self._orders) < self.limits.max_orders_per_minute

    def record_order(self, now: datetime) -> None:
        self._orders.append(now)

    def approve_buy(self, *, now: datetime, quote_time: datetime, price: float, dollars: float,
                    equity: float, cash: float, invested: float, symbol_invested: float,
                    open_positions: int, is_new_position: bool) -> Decision:
        lim, s = self.limits, self.state
        if s is None:
            return Decision(False, "risk state not started")
        if self.kill_switch_on():
            return Decision(False, "kill switch on")
        pause = self.buy_pause_reason(equity)
        if pause:
            return Decision(False, pause)
        if s.buys_today >= lim.max_buys_per_day:
            return Decision(False, f"max buys per day ({lim.max_buys_per_day}) reached")
        if is_new_position and open_positions >= lim.max_open_positions:
            return Decision(False, f"already holding the max {lim.max_open_positions} stocks")
        age = (now - quote_time).total_seconds()
        if age > lim.max_quote_age_seconds:
            return Decision(False, f"stale price ({age:.0f}s old)")
        if not self._rate_ok(now):
            return Decision(False, "order rate limit reached")
        if price <= 0:
            return Decision(False, "no price")
        room = min(dollars,
                   lim.max_dollars_per_stock - symbol_invested,
                   equity * lim.max_total_invested_pct / 100 - invested,
                   cash - lim.min_cash_reserve)
        qty = max(0, math.floor(room * 0.995 / price))      # small cushion for the fill price
        if qty < 1:
            return Decision(False, f"no room to buy (cash {cash:,.2f}, invested {invested:,.2f})")
        return Decision(True, "ok", qty)

    def approve_sell(self, now: datetime) -> Decision:
        if self.kill_switch_on():
            return Decision(False, "kill switch on")
        if not self._rate_ok(now):
            return Decision(False, "order rate limit reached")
        return Decision(True, "ok")

    def record_buy(self) -> None:
        if self.state:
            self.state.buys_today += 1
            self._save()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
