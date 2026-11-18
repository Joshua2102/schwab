"""Your stock list + per-stock settings (watchlist.yaml). Re-read every loop,
so you can edit it any time - in a text editor or on the dashboard page."""
from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path

import yaml


@dataclass
class StockRule:
    symbol: str
    dollars: float = 1000            # spend this much per buy
    average: str = "sma"             # sma | ema
    average_days: int = 20
    band: str = "stdev"              # pct | stdev | atr
    buy_below: float = 2.0           # buy when price <= average - buy_below units
    sell_above: float = 1.0          # sell when price >= average + sell_above units (AND above cost)
    min_profit_pct: float = 0.5      # never sell for less than cost + this %
    min_profit_move: float = 0.0     # also never sell for less than cost + this many average daily moves (0 = off)
    move_days: int = 5               # days averaged for the "daily move" (high-to-low range)
    max_adds: int = 2                # extra buys while it keeps falling (only with rebound evidence)
    add_step_pct: float = 3.0        # each extra buy needs the price this % under the previous buy
    loss_alert_pct: float = 8.0      # ask you whether to sell when down this % (again at 2x, 3x...)
    drop_stop_pct: float = 0.0       # SAFETY NET: if it falls this % within drop_stop_days while held,
    drop_stop_days: int = 5          #   no more buys of it until everything held is sold (0 = off)
    avoid_failing: bool = True      # don't buy a stock that's in a sustained downtrend ("falling knife")
    enabled: bool = True             # false = no NEW buys (still manages what it holds)


RULE_FIELDS = {f.name for f in fields(StockRule)} - {"symbol"}


class WatchlistError(ValueError):
    pass


def parse_watchlist(text: str) -> dict[str, StockRule]:
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise WatchlistError(f"not valid YAML: {e}") from e
    if not isinstance(data, dict):
        raise WatchlistError("watchlist must have 'defaults:' and 'stocks:' sections")
    defaults = data.get("defaults") or {}
    stocks = data.get("stocks") or {}
    if isinstance(stocks, list):
        stocks = {s: {} for s in stocks}
    bad = set(defaults) - RULE_FIELDS
    if bad:
        raise WatchlistError(f"unknown setting(s) in defaults: {', '.join(sorted(bad))}")
    out = {}
    for sym, overrides in stocks.items():
        sym = str(sym).strip().upper()
        overrides = overrides or {}
        bad = set(overrides) - RULE_FIELDS
        if bad:
            raise WatchlistError(f"unknown setting(s) for {sym}: {', '.join(sorted(bad))}")
        rule = StockRule(symbol=sym, **{**defaults, **overrides})
        if rule.average not in ("sma", "ema"):
            raise WatchlistError(f"{sym}: average must be sma or ema")
        if rule.band not in ("pct", "stdev", "atr"):
            raise WatchlistError(f"{sym}: band must be pct, stdev or atr")
        if rule.dollars <= 0 or rule.average_days < 2 or rule.buy_below <= 0:
            raise WatchlistError(f"{sym}: dollars, average_days and buy_below must be positive")
        if rule.min_profit_move < 0 or rule.move_days < 1:
            raise WatchlistError(f"{sym}: min_profit_move can't be negative and move_days must be at least 1")
        if rule.drop_stop_pct < 0 or rule.drop_stop_days < 1:
            raise WatchlistError(f"{sym}: drop_stop_pct can't be negative and drop_stop_days must be at least 1")
        out[sym] = rule
    return out


class Watchlist:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._mtime = None
        self.rules: dict[str, StockRule] = {}
        self.error = ""

    def refresh(self) -> dict[str, StockRule]:
        """Reload if the file changed. A broken edit keeps the last good list."""
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            self.error = f"{self.path} not found"
            return self.rules
        if mtime != self._mtime:
            self._mtime = mtime
            try:
                self.rules = parse_watchlist(self.path.read_text(encoding="utf-8"))
                self.error = ""
            except WatchlistError as e:
                self.error = str(e)
        return self.rules
