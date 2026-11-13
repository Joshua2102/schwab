"""Clocks. The bot never calls datetime.now()/time.sleep() directly - it asks
its clock. Live uses the wall clock; backtests use SimClock, so the exact same
bot code runs on a replayed day."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone


class WallClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class SimClock:
    """Time only moves when the bot sleeps."""

    def __init__(self, start: datetime):
        self._now = start

    def now(self) -> datetime:
        return self._now

    def set(self, when: datetime) -> None:
        if when < self._now:
            raise ValueError("SimClock cannot go backwards")
        self._now = when

    def sleep(self, seconds: float) -> None:
        self._now += timedelta(seconds=max(seconds, 0))
