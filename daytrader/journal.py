"""Trade journal (CSV) + rotating log files. Every fill is written down."""
from __future__ import annotations

import csv
import logging
import logging.handlers
from pathlib import Path

from .models import Fill

FIELDS = ["time_utc", "mode", "symbol", "side", "qty", "price", "order_id", "note"]


def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.TimedRotatingFileHandler(log_dir / "bot.log", when="midnight", backupCount=60,
                                                   encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.handlers[:] = [fh, sh]
    logging.getLogger("httpx").setLevel(logging.WARNING)


class Journal:
    def __init__(self, path: Path, mode: str):
        self.path = Path(path)
        self.mode = mode
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            with open(self.path, "w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow(FIELDS)

    def record(self, fill: Fill, note: str = "") -> None:
        with open(self.path, "a", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow([fill.time.isoformat(), self.mode, fill.symbol, fill.side,
                                     fill.qty, f"{fill.price:.4f}", fill.order_id, note])
