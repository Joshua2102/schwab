"""Permission requests for LOSING sales. The bot can never sell below cost
without an 'approved' record here. Each request has a one-time secret token,
expires, and is re-checked against the live price before it is acted on."""
from __future__ import annotations

import json
import secrets
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable


@dataclass
class Approval:
    id: str
    token: str
    symbol: str
    qty: int
    request_price: float
    avg_cost: float
    est_loss: float
    reason: str
    created: str
    expires: str
    status: str = "pending"      # pending | approved | denied | expired | done | stale
    resolved_by: str = ""


class ApprovalBox:
    def __init__(self, path: Path, now_fn: Callable[[], datetime], policy: str | None = None,
                 ttl_minutes: int = 240):
        """policy: None = ask a human; 'always' / 'never' = automatic answers (backtests only)."""
        self.path = Path(path)
        self.now_fn = now_fn
        self.policy = policy
        self.ttl = timedelta(minutes=ttl_minutes)
        self._lock = threading.Lock()
        self.items: dict[str, Approval] = {}
        if self.path.exists():
            for k, v in json.loads(self.path.read_text(encoding="utf-8")).items():
                self.items[k] = Approval(**v)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({k: asdict(v) for k, v in self.items.items()}, indent=2), encoding="utf-8")

    def open_for(self, symbol: str) -> Approval | None:
        with self._lock:
            return next((a for a in self.items.values()
                         if a.symbol == symbol and a.status in ("pending", "approved")), None)

    def request(self, symbol: str, qty: int, price: float, avg_cost: float, reason: str) -> tuple[Approval, bool]:
        """Returns (approval, is_new)."""
        existing = self.open_for(symbol)
        if existing:
            return existing, False
        now = self.now_fn()
        with self._lock:
            a = Approval(id=f"{symbol}-{now:%m%d%H%M%S}", token=secrets.token_urlsafe(8), symbol=symbol,
                         qty=qty, request_price=round(price, 2), avg_cost=round(avg_cost, 4),
                         est_loss=round((price - avg_cost) * qty, 2), reason=reason,
                         created=now.isoformat(), expires=(now + self.ttl).isoformat())
            if self.policy in ("always", "never"):
                a.status = "approved" if self.policy == "always" else "denied"
                a.resolved_by = f"backtest policy '{self.policy}'"
            self.items[a.id] = a
            self._save()
            return a, True

    def resolve(self, approval_id: str, token: str, approve: bool, via: str) -> str:
        with self._lock:
            a = self.items.get(approval_id)
            if not a or not secrets.compare_digest(a.token, token or ""):
                return "Unknown request or wrong code."
            if a.status != "pending":
                return f"Already {a.status}."
            a.status = "approved" if approve else "denied"
            a.resolved_by = via
            self._save()
            return f"{a.symbol}: {'APPROVED - the bot will sell' if approve else 'DENIED - the bot keeps holding'}."

    def expire_old(self) -> list[Approval]:
        now = self.now_fn()
        gone = []
        with self._lock:
            for a in self.items.values():
                if a.status == "pending" and datetime.fromisoformat(a.expires) <= now:
                    a.status = "expired"
                    gone.append(a)
            if gone:
                self._save()
        return gone

    def set_status(self, approval_id: str, status: str) -> None:
        with self._lock:
            self.items[approval_id].status = status
            self._save()

    def approved(self) -> list[Approval]:
        with self._lock:
            return [a for a in self.items.values() if a.status == "approved"]

    def pending(self) -> list[Approval]:
        with self._lock:
            return [a for a in self.items.values() if a.status == "pending"]
