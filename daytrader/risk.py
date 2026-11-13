"""The single risk gate. EVERY order must be approved here first.

Limits come from the research report (prop-firm rules, Rule 15c3-5 style
pre-trade checks, Knight Capital lessons). They are deliberately strict.
"""
from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


@dataclass
class DayState:
    day: str
    start_equity: float
    peak_equity: float               # all-time peak, carried across days
    entries_today: int = 0
    locked_today: bool = False       # daily loss limit hit
    locked_reason: str = ""


@dataclass
class Decision:
    ok: bool
    reason: str = ""
    qty: int = 0


@dataclass
class RiskLimits:
    risk_per_trade_pct: float = 0.5
    stop_loss_pct: float = 0.75
    max_position_dollars: float = 2000
    max_position_pct_of_equity: float = 50
    daily_loss_limit_pct: float = 2.0
    max_drawdown_pct: float = 10.0
    max_trades_per_day: int = 3
    max_orders_per_minute: int = 5
    max_quote_age_seconds: float = 15
    kill_switch_file: str = "STOP_TRADING"

    @classmethod
    def from_config(cls, cfg: dict) -> "RiskLimits":
        known = {k: v for k, v in (cfg or {}).items() if k in cls.__dataclass_fields__}
        return cls(**known)


class RiskManager:
    def __init__(self, limits: RiskLimits, state_dir: Path, bot_dir: Path):
        self.limits = limits
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.bot_dir = Path(bot_dir)
        self._order_times: deque[datetime] = deque()
        self.state: DayState | None = None

    # ---------- persistence ----------
    def _state_file(self) -> Path:
        return self.state_dir / "risk_state.json"

    def start_day(self, today: date, equity: float) -> DayState:
        """Load today's state (survives restarts) or start a fresh day."""
        saved = None
        if self._state_file().exists():
            try:
                saved = json.loads(self._state_file().read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = None
        peak = max(equity, float(saved.get("peak_equity", 0)) if saved else 0)
        if saved and saved.get("day") == today.isoformat():
            self.state = DayState(**{**saved, "peak_equity": peak})
        else:
            self.state = DayState(day=today.isoformat(), start_equity=equity, peak_equity=peak)
        self._save()
        return self.state

    def _save(self) -> None:
        if self.state:
            self._state_file().write_text(json.dumps(asdict(self.state), indent=2), encoding="utf-8")

    # ---------- checks ----------
    def kill_switch_on(self) -> bool:
        return (self.bot_dir / self.limits.kill_switch_file).exists()

    def drawdown_locked(self, equity: float) -> bool:
        s = self.state
        return s is not None and s.peak_equity > 0 and \
            equity <= s.peak_equity * (1 - self.limits.max_drawdown_pct / 100)

    def update_equity(self, equity: float) -> str | None:
        """Call every loop. Returns a reason string if trading must stop now."""
        s = self.state
        if s is None:
            return "risk state not started"
        if equity > s.peak_equity:
            s.peak_equity = equity
            self._save()
        if self.kill_switch_on():
            return f"kill switch file '{self.limits.kill_switch_file}' present"
        if self.drawdown_locked(equity):
            return (f"max drawdown hit: equity {equity:.2f} is "
                    f"{self.limits.max_drawdown_pct}% below peak {s.peak_equity:.2f}")
        loss_pct = (s.start_equity - equity) / s.start_equity * 100 if s.start_equity else 0
        if loss_pct >= self.limits.daily_loss_limit_pct:
            if not s.locked_today:
                s.locked_today = True
                s.locked_reason = f"daily loss {loss_pct:.2f}% >= {self.limits.daily_loss_limit_pct}%"
                self._save()
            return s.locked_reason
        if s.locked_today:
            return s.locked_reason
        return None

    def _rate_ok(self, now: datetime) -> bool:
        cutoff = now - timedelta(minutes=1)
        while self._order_times and self._order_times[0] < cutoff:
            self._order_times.popleft()
        return len(self._order_times) < self.limits.max_orders_per_minute

    def record_order(self, now: datetime) -> None:
        self._order_times.append(now)

    def size_entry(self, price: float, equity: float, buying_power: float) -> int:
        """Shares so that hitting the stop loses <= risk_per_trade_pct of equity,
        capped by dollar, %-of-equity and buying-power limits."""
        if price <= 0 or equity <= 0:
            return 0
        lim = self.limits
        risk_dollars = equity * lim.risk_per_trade_pct / 100
        stop_dollars_per_share = price * lim.stop_loss_pct / 100
        by_risk = risk_dollars / stop_dollars_per_share
        by_cap = lim.max_position_dollars / price
        by_pct = equity * lim.max_position_pct_of_equity / 100 / price
        by_bp = max(buying_power, 0) * 0.98 / price      # 2% cushion for price moves
        return max(0, math.floor(min(by_risk, by_cap, by_pct, by_bp)))

    def approve_entry(self, *, now: datetime, quote_time: datetime, price: float,
                      equity: float, buying_power: float, has_position: bool,
                      has_open_order: bool) -> Decision:
        s = self.state
        if s is None:
            return Decision(False, "risk state not started")
        stop_reason = self.update_equity(equity)
        if stop_reason:
            return Decision(False, stop_reason)
        if has_position:
            return Decision(False, "already holding a position")
        if has_open_order:
            return Decision(False, "an order is already working (duplicate-order guard)")
        if s.entries_today >= self.limits.max_trades_per_day:
            return Decision(False, f"max trades per day ({self.limits.max_trades_per_day}) reached")
        age = (now - quote_time).total_seconds()
        if age > self.limits.max_quote_age_seconds:
            return Decision(False, f"stale quote ({age:.0f}s old)")
        if not self._rate_ok(now):
            return Decision(False, "order rate limit reached")
        qty = self.size_entry(price, equity, buying_power)
        if qty < 1:
            return Decision(False, "position size rounds to 0 shares")
        return Decision(True, "ok", qty)

    def approve_exit(self, now: datetime) -> Decision:
        """Exits are always allowed except by the runaway-order throttle."""
        if not self._rate_ok(now):
            return Decision(False, "order rate limit reached")
        return Decision(True, "ok")

    def record_entry(self) -> None:
        if self.state:
            self.state.entries_today += 1
            self._save()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
