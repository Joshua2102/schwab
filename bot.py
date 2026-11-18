"""Swing-trading bot for Schwab. Buys stocks on your list when they dip below
their average, sells them above the average - ONLY at a profit - and can hold
for days or weeks. It never sells below what you paid unless you approve it
(phone / computer popup / email).

    python bot.py                 # mode from config.yaml (default: dry_run)

dry_run : real Schwab prices, pretend orders. Nothing is sent to Schwab.
live    : real orders. Needs config mode: live AND SCHWAB_LIVE_CONFIRM=I_UNDERSTAND in .env.

Your list + settings:  watchlist.yaml  (or the page at http://127.0.0.1:8765)
Emergency stop:        create a file named STOP_TRADING in this folder (no orders at all)
"""
from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from daytrader import rules as R
from daytrader.approvals import ApprovalBox
from daytrader.clock import WallClock
from daytrader.config import ROOT, load_config
from daytrader.journal import Journal, setup_logging
from daytrader.ledger import Ledger
from daytrader.risk import RiskLimits, RiskManager
from daytrader.watchlist import StockRule, Watchlist

ET = ZoneInfo("America/New_York")
log = logging.getLogger("bot")


@dataclass
class DayResult:
    day: str
    start_equity: float
    end_equity: float
    events: list[dict] = field(default_factory=list)


class SwingBot:
    def __init__(self, cfg, data, broker, risk: RiskManager, ledger: Ledger, box: ApprovalBox,
                 notifier, watchlist: Watchlist, journal: Journal, clock=None, client=None,
                 dashboard=None, live: bool = False):
        self.cfg, self.data, self.broker, self.risk = cfg, data, broker, risk
        self.ledger, self.box, self.notifier, self.watchlist = ledger, box, notifier, watchlist
        self.journal, self.clock, self.client, self.dashboard = journal, clock or WallClock(), client, dashboard
        self.live = live
        self.poll = float(cfg.get_path("loop.poll_seconds", 60))
        self.start_delay = int(cfg.get_path("loop.start_minutes_after_open", 5))
        self.reply_every = float(cfg.get_path("loop.check_phone_replies_seconds", 30))
        self.daily_summary = bool(cfg.get_path("notify.daily_summary", True))
        self._bars: dict[str, list] = {}
        self._bars_day: date | None = None
        self._last_rules: dict[str, StockRule] = {}
        self._said: set[str] = set()
        self._last_reply_check = None
        self.result: DayResult | None = None

    # ------------------------------------------------------------- helpers
    def _say_once(self, key: str, title: str, msg: str, urgent=False) -> None:
        if key not in self._said:
            self._said.add(key)
            log.warning("%s: %s", title, msg)
            self.notifier.send(title, msg, urgent)

    def _event(self, **kw) -> None:
        kw["time"] = self.clock.now().astimezone(ET).strftime("%Y-%m-%d %H:%M")
        if self.result:
            self.result.events.append(kw)

    def bars(self, sym: str, today: date) -> list:
        if self._bars_day != today:
            self._bars, self._bars_day = {}, today
        if sym not in self._bars:
            try:
                self._bars[sym] = self.data.daily_bars(sym, today, 260)
            except Exception as e:
                log.warning("No daily history for %s: %s", sym, e)
                self._bars[sym] = []
        return self._bars[sym]

    def rule_for(self, sym: str, rules: dict[str, StockRule]) -> StockRule:
        """Stocks removed from the list are still managed with their last settings."""
        if sym in rules:
            self._last_rules[sym] = rules[sym]
            return rules[sym]
        return self._last_rules.get(sym) or StockRule(sym, enabled=False)

    def _fill_note(self, fill, note):
        self.journal.record(fill, note)

    # ------------------------------------------------------------- orders
    def buy(self, sym, rule, q, acct, positions, quotes, why) -> bool:
        h = self.ledger.get(sym)
        invested = sum(abs(p.qty) * (quotes[s].mid if s in quotes else p.avg_price)
                       for s, p in self.bot_positions(positions).items())
        d = self.risk.approve_buy(now=self.clock.now(), quote_time=q.time, price=q.ask, dollars=rule.dollars,
                                  equity=acct.equity, cash=acct.buying_power, invested=invested,
                                  symbol_invested=(h.cost if h else 0.0),
                                  open_positions=len(self.ledger.holdings), is_new_position=h is None)
        if not d.ok:
            key = f"blocked:{sym}:{self.clock.now().astimezone(ET).date()}"
            if key not in self._said:                    # log/count once per stock per day
                self._said.add(key)
                log.info("%s buy signal but BLOCKED: %s", sym, d.reason)
                self._event(symbol=sym, action="buy blocked", reason=d.reason)
            return False
        self.risk.record_order(self.clock.now())
        fill = self.broker.submit(sym, "BUY", d.qty, q)
        if not fill:
            return False
        self.risk.record_buy()
        h = self.ledger.record_buy(sym, fill.qty, fill.price, fill.time.isoformat())
        msg = (f"Bought {fill.qty} {sym} @ ${fill.price:,.2f} (${fill.qty * fill.price:,.2f}). {why}. "
               f"Now {h.qty} shares, avg cost ${h.avg_cost:,.2f}.")
        log.info(msg)
        self._fill_note(fill, why)
        self._event(symbol=sym, action="BUY" if h.adds == 0 else f"ADD #{h.adds}", qty=fill.qty,
                    price=round(fill.price, 4), reason=why)
        self.notifier.send(f"Bought {sym}", msg)
        return True

    def sell_all(self, sym, q, why, positions, approved_loss=False) -> bool:
        h = self.ledger.get(sym)
        if not h:
            return False
        qty = h.qty
        if self.live and sym in positions:
            qty = min(qty, positions[sym].qty)
        if q.bid < h.avg_cost and not approved_loss:          # the hard rule, enforced here too
            log.error("REFUSED to sell %s below cost without approval (bid %.2f < cost %.2f)",
                      sym, q.bid, h.avg_cost)
            return False
        d = self.risk.approve_sell(self.clock.now())
        if not d.ok:
            log.warning("%s sell blocked: %s", sym, d.reason)
            return False
        self.risk.record_order(self.clock.now())
        fill = self.broker.submit(sym, "SELL", qty, q)
        if not fill:
            return False
        if fill.price < h.avg_cost and not approved_loss:
            log.error("%s filled below cost (%.4f < %.4f) - price moved during the order", sym, fill.price, h.avg_cost)
        pnl = (fill.price - h.avg_cost) * fill.qty
        held_days = (self.clock.now() - datetime.fromisoformat(h.opened)).days if h.opened else 0
        self.ledger.record_sell(sym, fill.qty)
        msg = (f"Sold {fill.qty} {sym} @ ${fill.price:,.2f}. Paid avg ${h.avg_cost:,.2f}. "
               f"{'Profit' if pnl >= 0 else 'Loss'} ${pnl:+,.2f} after {held_days} day(s). {why}.")
        log.info(msg)
        self._fill_note(fill, f"{why}; pnl {pnl:.2f}")
        self._event(symbol=sym, action="SELL", qty=fill.qty, price=round(fill.price, 4), pnl=round(pnl, 2),
                    held_days=held_days, reason=why)
        self.notifier.send(f"Sold {sym}: ${pnl:+,.2f}", msg)
        return True

    def bot_positions(self, positions):
        """Only what the bot bought (from the ledger)."""
        from daytrader.models import Position
        return {s: Position(s, h.qty, h.avg_cost) for s, h in self.ledger.holdings.items()}

    # ------------------------------------------------------------- one pass
    def tick(self, today: date) -> None:
        now = self.clock.now()
        if self._last_reply_check is None or (now - self._last_reply_check).total_seconds() >= self.reply_every:
            self.notifier.poll_replies(self.box)
            self._last_reply_check = now
        for a in self.box.expire_old():
            self.notifier.send(f"{a.symbol}: no answer - still holding",
                               f"Your OK to sell {a.symbol} at a loss expired, so the bot kept the shares.")
        rules = self.watchlist.refresh()
        if self.watchlist.error:
            self._say_once("wl:" + self.watchlist.error, "Stock list problem",
                           f"watchlist.yaml: {self.watchlist.error}. Using the last good list.")
        if self.risk.kill_switch_on():
            self._say_once(f"kill:{today}", "Bot stopped", "STOP_TRADING file is present - no orders.")
            return
        acct = self.broker.account()
        positions = self.broker.all_positions()
        symbols = sorted(set(rules) | set(self.ledger.holdings))
        if not symbols:
            return
        quotes = self.data.quotes(symbols)

        # keep the ledger honest if you sold shares yourself (live only)
        if self.live:
            for sym in list(self.ledger.holdings):
                have = positions[sym].qty if sym in positions else 0
                removed = self.ledger.shrink_to(sym, have)
                if removed:
                    self.notifier.send(f"{sym}: shares missing",
                                       f"The account has {have} {sym} but the bot remembered more. "
                                       f"Removed {removed} from its memory (sold outside the bot?).")

        # 1) approved loss sales
        for a in self.box.approved():
            q = quotes.get(a.symbol)
            if not q or a.symbol not in self.ledger.holdings:
                self.box.set_status(a.id, "done")
                continue
            if q.bid < a.request_price * 0.98:
                self.box.set_status(a.id, "stale")
                self.notifier.send(f"{a.symbol}: price dropped more - not sold",
                                   f"You approved selling around ${a.request_price:,.2f} but it's now "
                                   f"${q.bid:,.2f}. Kept holding; it will ask again if still needed.")
                continue
            if self.sell_all(a.symbol, q, f"loss sale you approved ({a.resolved_by})", positions, approved_loss=True):
                self.box.set_status(a.id, "done")

        # 2) manage holdings: profit sells, protect-profit, extra buys, heads-ups
        health = {}
        for sym in list(self.ledger.holdings):
            q = quotes.get(sym)
            h = self.ledger.get(sym)
            if not q or not h:
                continue
            rule = self.rule_for(sym, rules)
            bars = self.bars(sym, today)
            lv = R.levels(rule, bars)
            hl = health[sym] = R.health(bars, q.last)
            if lv and q.bid >= R.sell_target(rule, lv, h):
                self.sell_all(sym, q, f"hit sell target (avg {lv.average:.2f}, target "
                                      f"{R.sell_target(rule, lv, h):.2f})", positions)
                continue
            if hl.failing and q.bid >= h.avg_cost * (1 + rule.min_profit_pct / 100):
                self.sell_all(sym, q, "stock is failing - took the profit while it's still above cost", positions)
                continue
            drop = R.safety_net_trips(rule, bars, h, q.last)
            if drop is not None:
                h.paused = (f"{today}: fell {drop:.1f}% in {rule.drop_stop_days} days "
                            f"(limit {rule.drop_stop_pct:g}%)")
                self.ledger.save()
                log.warning("%s SAFETY NET: %s - no more buys until all %d shares are sold", sym, h.paused, h.qty)
                self._event(symbol=sym, action="SAFETY NET (buying paused)", reason=h.paused)
                self.notifier.send(f"{sym}: safety net - buying paused",
                                   f"{sym} {h.paused}. The bot won't buy more {sym} until it has sold the "
                                   f"{h.qty} shares it holds (still only at a profit). Nothing was sold.")
            if R.want_add(rule, lv, h, q.ask, hl):
                self.buy(sym, rule, q, acct, positions, quotes,
                         f"extra buy #{h.adds + 1}: {q.ask:.2f} is {rule.add_step_pct}%+ under last buy "
                         f"and rebound signs ({'; '.join(hl.reasons)})")
                acct = self.broker.account()
            if R.next_alert_due(rule, h, q.last):
                h.alert_level += 1
                self.ledger.save()
                self.notifier.send(f"{sym} is down {R.loss_pct(h, q.last):.1f}%",
                                   f"Heads-up only - nothing sold. Paid avg ${h.avg_cost:,.2f}, now ${q.last:,.2f}. "
                                   f"{'Looks FAILING' if hl.failing else 'Not failing yet'}: {'; '.join(hl.reasons)}.")

        # 3) new buys, cheapest-vs-average first
        wanted = []
        for sym, rule in rules.items():
            q = quotes.get(sym)
            if not q or sym in self.ledger.holdings:
                continue
            bars = self.bars(sym, today)
            lv = R.levels(rule, bars)
            if R.want_buy(rule, lv, q.ask):
                if rule.avoid_failing:
                    hl = R.health(bars, q.last)
                    if hl.failing:
                        key = f"skip:{sym}:{today}"
                        if key not in self._said:
                            self._said.add(key)
                            log.info("%s is at its buy level but FAILING - not buying (%s)", sym, "; ".join(hl.reasons))
                            self._event(symbol=sym, action="skipped (failing)", reason="; ".join(hl.reasons))
                        continue
                wanted.append(((q.ask - lv.average) / lv.average, sym, rule, q, lv))
        unfunded = []
        for _, sym, rule, q, lv in sorted(wanted, key=lambda w: w[0]):
            ok = self.buy(sym, rule, q, acct, positions, quotes,
                          f"price {q.ask:.2f} at/below buy level {lv.buy_at:.2f} ({rule.average.upper()}"
                          f"{rule.average_days} {lv.average:.2f})")
            if ok:
                acct = self.broker.account()
            elif acct.buying_power - self.risk.limits.min_cash_reserve < rule.dollars:
                unfunded.append(sym)

        # 4) cash needed + a failing loser -> ASK permission (never automatic)
        low_cash = acct.buying_power < self.risk.limits.min_cash_reserve
        if unfunded or low_cash:
            losers = []
            for sym, h in self.ledger.holdings.items():
                q, hl = quotes.get(sym), health.get(sym)
                if q and hl and hl.failing and q.bid < h.avg_cost:
                    losers.append((R.loss_pct(h, q.bid), sym, h, q, hl))
            if losers:
                _, sym, h, q, hl = min(losers, key=lambda x: x[0])     # cheapest loss to free cash
                need = f"cash for {', '.join(unfunded)}" if unfunded else "cash is below your reserve"
                reason = (f"{sym} looks like it's failing with no sign of an upswing ({'; '.join(hl.reasons)}), "
                          f"and the bot needs {need}.")
                a, new = self.box.request(sym, h.qty, q.bid, h.avg_cost, reason)
                if new:
                    self._event(symbol=sym, action="ASKED to sell at loss", reason=reason)
                    self.notifier.send(f"OK to sell {sym} at a loss?",
                                       f"Sell {h.qty} {sym} at about ${q.bid:,.2f}? You paid ${h.avg_cost:,.2f} "
                                       f"(loss about ${(q.bid - h.avg_cost) * h.qty:,.2f}). {reason} "
                                       f"If you don't answer, it keeps holding.", urgent=True, approval=a)

        if self.dashboard:
            self.dashboard.update(self.snapshot(quotes, rules, today))

    def snapshot(self, quotes, rules, today) -> dict:
        hs = []
        for sym, h in self.ledger.holdings.items():
            q = quotes.get(sym)
            price = q.last if q else h.avg_cost
            lv = R.levels(self.rule_for(sym, rules), self.bars(sym, today))
            hs.append(dict(symbol=sym, qty=h.qty, avg_cost=h.avg_cost, price=price,
                           pnl=(price - h.avg_cost) * h.qty, pnl_pct=(price / h.avg_cost - 1) * 100,
                           sell_at=R.sell_target(self.rule_for(sym, rules), lv, h) if lv else None,
                           lots=", ".join(f"{l.qty}@{l.price:.2f}" for l in h.lots)
                           + (" | BUYING PAUSED (safety net)" if h.paused else ""), opened=h.opened))
        return {"status": f"Updated {self.clock.now().astimezone(ET):%a %b %d %H:%M} ET - watching "
                          f"{', '.join(rules) or 'nothing'}", "holdings": hs}

    # ------------------------------------------------------------- day loop
    def run_day(self, session_open: datetime, session_close: datetime) -> DayResult:
        today = session_open.astimezone(ET).date()
        acct = self.broker.account()
        self.risk.start_day(today, acct.equity)
        self.result = DayResult(today.isoformat(), acct.equity, acct.equity)
        log.info("=== %s | equity %.2f | holding %s ===", today, acct.equity, ", ".join(self.ledger.holdings) or "nothing")
        self._check_token()
        start = session_open + timedelta(minutes=self.start_delay)
        while self.clock.now() < start:
            self.clock.sleep(min(60, (start - self.clock.now()).total_seconds()))
        errors = 0
        while self.clock.now() < session_close:
            try:
                self.tick(today)
                errors = 0
            except Exception:
                errors += 1
                log.exception("Loop error #%d", errors)
                if errors == 5:
                    self.notifier.send("Bot having trouble", "5 errors in a row - check logs/bot.log", True)
                if errors >= 30:
                    raise
            self.clock.sleep(self.poll)
        acct = self.broker.account()
        self.result.end_equity = acct.equity
        if self.daily_summary:
            held = ", ".join(f"{s} {h.qty}@{h.avg_cost:.2f}" for s, h in self.ledger.holdings.items()) or "nothing"
            self.notifier.send("Daily summary",
                               f"{today}: account ${acct.equity:,.2f} ({acct.equity - self.result.start_equity:+,.2f} "
                               f"today). Holding: {held}.")
        return self.result

    def _check_token(self) -> None:
        if self.client is None:
            return
        from daytrader.auth import token_days_left
        left = token_days_left(self.client)
        if left <= float(self.cfg.get_path("schwab.token_warn_days", 1.0)):
            self.notifier.send("Schwab login needed soon",
                               f"Token expires in {left:.1f} days. Run login.py on the trading PC.", True)

    def run_forever(self) -> None:
        while True:
            now_et = self.clock.now().astimezone(ET)
            session = self.data.regular_session(now_et.date())
            tomorrow = datetime.combine(now_et.date() + timedelta(days=1), datetime.min.time(), ET) + timedelta(hours=8)
            if not session or self.clock.now() >= session[1]:
                while self.clock.now() < tomorrow:      # keep answering phone replies overnight
                    self.notifier.poll_replies(self.box)
                    self.clock.sleep(min(300, (tomorrow - self.clock.now()).total_seconds()))
                continue
            while self.clock.now() < session[0] - timedelta(minutes=5):
                self.clock.sleep(min(300, (session[0] - self.clock.now()).total_seconds()))
            self.run_day(*session)


def main() -> None:
    from daytrader.auth import client_from_saved_token
    from daytrader.broker import PaperBroker, SchwabBroker, SchwabData
    from daytrader.dashboard import Dashboard
    from daytrader.notify import Notifier

    cfg = load_config()
    setup_logging(ROOT / "logs")
    mode = cfg.get_path("trading.mode", "dry_run")
    if mode not in ("dry_run", "live"):
        sys.exit(f"Unknown trading.mode '{mode}'")
    if mode == "live" and os.environ.get("SCHWAB_LIVE_CONFIRM") != "I_UNDERSTAND":
        sys.exit("Refusing LIVE mode: set SCHWAB_LIVE_CONFIRM=I_UNDERSTAND in .env to trade real money.")
    state_dir = ROOT / "state" / mode
    clock = WallClock()
    client = client_from_saved_token(cfg)
    data = SchwabData(client)
    if mode == "live":
        broker = SchwabBroker(client, SchwabBroker.pick_account_hash(client, cfg.get_path("schwab.account_last4") or None))
        log.warning("*** LIVE MODE - REAL MONEY ***")
    else:
        broker = PaperBroker(state_dir / "paper_account.json", float(cfg.get_path("trading.dry_run_starting_cash", 25000)),
                             float(cfg.get_path("trading.dry_run_slippage_bps", 2)), data.quote)
        log.info("DRY RUN - real Schwab prices, pretend orders.")
    box = ApprovalBox(state_dir / "approvals.json", clock.now,
                      ttl_minutes=int(cfg.get_path("notify.approval_expires_minutes", 240)))
    dash = Dashboard(box, ROOT / "watchlist.yaml", int(cfg.get_path("notify.dashboard_port", 8765)))
    dash.start()
    notifier = Notifier(ROOT / "state", dash.url)
    bot = SwingBot(cfg, data, broker, RiskManager(RiskLimits.from_config(cfg.get("risk")), state_dir, ROOT),
                   Ledger(state_dir / "ledger.json"), box, notifier, Watchlist(ROOT / "watchlist.yaml"),
                   Journal(ROOT / "logs" / f"trades_{mode}.csv", mode), clock, client, dash, live=(mode == "live"))
    notifier.send("Trading bot started", f"Mode: {mode}. Approval page: {dash.url}")
    bot.run_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Stopped by Ctrl+C")
