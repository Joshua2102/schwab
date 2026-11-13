"""Schwab day-trading bot.

    python bot.py            # mode comes from config.yaml (default: dry_run)

dry_run : real Schwab prices, pretend orders (PaperBroker). SAFE.
live    : real orders. Requires config mode: live AND env SCHWAB_LIVE_CONFIRM=I_UNDERSTAND.

Stop it any time:  create a file named STOP_TRADING in this folder
(the bot flattens its position and halts), or Ctrl+C.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from daytrader import strategy as strat
from daytrader.auth import client_from_saved_token, token_days_left
from daytrader.broker import PaperBroker, SchwabBroker, SchwabData
from daytrader.config import ROOT, load_config
from daytrader.journal import Journal, setup_logging
from daytrader.models import Position
from daytrader.risk import RiskLimits, RiskManager, utcnow

ET = ZoneInfo("America/New_York")
log = logging.getLogger("bot")


class Bot:
    def __init__(self, cfg, data, broker, risk: RiskManager, journal: Journal, client=None):
        self.cfg = cfg
        self.data = data
        self.broker = broker
        self.risk = risk
        self.journal = journal
        self.client = client
        self.symbol = cfg.get_path("strategy.symbol", "SPY")
        self.poll = float(cfg.get_path("loop.poll_seconds", 5))
        self.stop_pct = float(cfg.get_path("risk.stop_loss_pct", 0.75))
        self.stop_level: float | None = None
        self._halt_logged = ""

    # ------------------------------------------------------------ helpers
    def _sleep_until(self, when: datetime, why: str) -> None:
        secs = (when - utcnow()).total_seconds()
        if secs > 0:
            log.info("Sleeping until %s ET (%s)", when.astimezone(ET).strftime("%a %H:%M"), why)
            while secs > 0:
                time.sleep(min(secs, 60))
                secs = (when - utcnow()).total_seconds()

    def _check_token(self) -> None:
        if self.client is None:
            return
        left = token_days_left(self.client)
        warn = float(self.cfg.get_path("schwab.token_warn_days", 1.0))
        if left <= 0:
            log.error("Schwab token EXPIRED. Run: python login.py")
        elif left <= warn:
            log.warning("Schwab token expires in %.1f days. Run: python login.py", left)

    def flatten(self, pos: Position, why: str) -> None:
        now = utcnow()
        if not self.risk.approve_exit(now).ok:
            log.error("Exit throttled by order-rate limit; will retry next loop")
            return
        q = self.data.quote(self.symbol)
        side = "SELL" if pos.qty > 0 else "BUY_TO_COVER"
        self.risk.record_order(now)
        fill = self.broker.submit(self.symbol, side, abs(pos.qty), q)
        if fill:
            pnl = (fill.price - pos.avg_price) * pos.qty
            log.info("EXIT %s x%d @ %.4f (%s). Trade P&L %.2f", side, fill.qty, fill.price, why, pnl)
            self.journal.record(fill, f"exit: {why}; pnl {pnl:.2f}")
            self.stop_level = None
        else:
            log.error("EXIT FAILED for %s x%d (%s) - will retry", side, abs(pos.qty), why)

    def try_entry(self, sched: strat.Schedule) -> None:
        sc = self.cfg.get_path
        candles, prev_close = self.data.minute_candles(
            self.symbol, sched.open, sched.open + timedelta(minutes=31))
        q = self.data.quote(self.symbol)
        prev_close = prev_close or q.prev_close
        sig = strat.compute_signal(prev_close, strat.price_at_1000(candles, sched.open),
                                   long_only=bool(sc("strategy.long_only", True)),
                                   min_signal_pct=float(sc("strategy.min_signal_pct", 0.0)))
        log.info("Signal: %s", sig.reason)
        if sig.direction == 0:
            return
        acct = self.broker.account()
        now = utcnow()
        price = q.ask if sig.direction > 0 else q.bid
        d = self.risk.approve_entry(now=now, quote_time=q.time, price=price, equity=acct.equity,
                                    buying_power=acct.buying_power,
                                    has_position=self.broker.position(self.symbol) is not None,
                                    has_open_order=self.broker.has_open_order(self.symbol))
        if not d.ok:
            log.warning("Entry BLOCKED by risk gate: %s", d.reason)
            return
        side = "BUY" if sig.direction > 0 else "SELL_SHORT"
        self.risk.record_order(now)
        fill = self.broker.submit(self.symbol, side, d.qty, q)
        if fill:
            self.risk.record_entry()
            self.stop_level = strat.stop_price(fill.price, sig.direction, self.stop_pct)
            log.info("ENTRY %s x%d @ %.4f, stop %.2f", side, fill.qty, fill.price, self.stop_level)
            self.journal.record(fill, f"entry: {sig.reason}; stop {self.stop_level}")

    # ------------------------------------------------------------ main loop
    def run_day(self, sched: strat.Schedule) -> None:
        today = sched.open.astimezone(ET).date()
        acct = self.broker.account()
        state = self.risk.start_day(today, acct.equity)
        log.info("=== %s | equity %.2f | entries so far %d | entry %s ET | exit %s ET ===",
                 today, acct.equity, state.entries_today,
                 sched.entry_start.astimezone(ET).strftime("%H:%M"),
                 sched.exit_at.astimezone(ET).strftime("%H:%M"))
        self._check_token()
        attempted_entry = state.entries_today > 0
        errors = 0
        while utcnow() < sched.close + timedelta(minutes=1):
            try:
                now = utcnow()
                acct = self.broker.account()
                pos = self.broker.position(self.symbol)
                halt = self.risk.update_equity(acct.equity)
                if halt:
                    if halt != self._halt_logged:
                        log.error("TRADING HALTED: %s", halt)
                        self._halt_logged = halt
                    if pos:
                        self.flatten(pos, f"halt: {halt}")
                elif pos:
                    if self.stop_level is None:   # restarted mid-trade: rebuild the stop
                        self.stop_level = strat.stop_price(pos.avg_price, 1 if pos.qty > 0 else -1,
                                                           self.stop_pct)
                    q = self.data.quote(self.symbol)
                    if (pos.qty > 0 and q.bid <= self.stop_level) or (pos.qty < 0 and q.ask >= self.stop_level):
                        self.flatten(pos, f"stop {self.stop_level} hit")
                    elif now >= sched.exit_at:
                        self.flatten(pos, "end of day")
                elif not attempted_entry and sched.entry_start <= now <= sched.entry_end:
                    attempted_entry = True      # one attempt per day, success or not
                    self.try_entry(sched)
                errors = 0
            except Exception:
                errors += 1
                log.exception("Loop error #%d", errors)
                if errors >= 10:
                    log.critical("10 errors in a row - halting the bot. Check the log, then restart.")
                    raise
                time.sleep(min(30, 3 * errors))
            time.sleep(self.poll)
        acct = self.broker.account()
        change = acct.equity - state.start_equity
        log.info("=== Day done: equity %.2f (%+.2f, %+.3f%%) ===", acct.equity, change,
                 change / state.start_equity * 100 if state.start_equity else 0)

    def run_forever(self) -> None:
        sc = self.cfg.get_path
        while True:
            now_et = utcnow().astimezone(ET)
            session = self.data.regular_session(now_et.date())
            tomorrow = datetime.combine(now_et.date() + timedelta(days=1),
                                        datetime.min.time(), ET) + timedelta(hours=8)
            if not session or utcnow() > session[1]:
                self._sleep_until(tomorrow, "market closed")
                continue
            sched = strat.build_schedule(session[0], session[1],
                                         int(sc("strategy.entry_minutes_before_close", 30)),
                                         int(sc("strategy.exit_minutes_before_close", 2)))
            self._sleep_until(sched.open - timedelta(minutes=5), "waiting for the open")
            self.run_day(sched)


def main() -> None:
    cfg = load_config()
    setup_logging(ROOT / "logs")
    mode = cfg.get_path("trading.mode", "dry_run")
    if mode not in ("dry_run", "live"):
        sys.exit(f"Unknown trading.mode '{mode}'")
    if mode == "live" and os.environ.get("SCHWAB_LIVE_CONFIRM") != "I_UNDERSTAND":
        sys.exit("Refusing LIVE mode: set SCHWAB_LIVE_CONFIRM=I_UNDERSTAND in .env to trade real money.")

    client = client_from_saved_token(cfg)
    data = SchwabData(client)
    state_dir = ROOT / "state"
    if mode == "live":
        account_hash = SchwabBroker.pick_account_hash(client, cfg.get_path("schwab.account_last4") or None)
        broker = SchwabBroker(client, account_hash)
        log.warning("*** LIVE MODE - REAL MONEY ***")
    else:
        broker = PaperBroker(state_dir / "paper_account.json",
                             float(cfg.get_path("trading.dry_run_starting_cash", 25000)),
                             float(cfg.get_path("trading.dry_run_slippage_bps", 2)),
                             data.quote)
        log.info("DRY RUN mode - real Schwab prices, pretend orders. Nothing is sent to Schwab.")
    risk = RiskManager(RiskLimits.from_config(cfg.get("risk")), state_dir / mode, ROOT)
    journal = Journal(ROOT / "logs" / f"trades_{mode}.csv", mode)
    Bot(cfg, data, broker, risk, journal, client).run_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Stopped by Ctrl+C")
