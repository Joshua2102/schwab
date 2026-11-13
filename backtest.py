"""BLIND BACKTEST - replay a stretch of past days through the real bot, as if live.

    python backtest.py --from 2024-01-01 --to 2025-12-31
    python backtest.py --from 2022-01-03 --weeks 26 --symbols AAPL NVDA KO
    python backtest.py --from 2026-10-15 --to 2026-11-12 --resolution minute

Options:
  --symbols ...           stocks to test (default: the ones in watchlist.yaml, with its settings)
  --source yahoo|alpaca|schwab   (yahoo = free, years of daily data)
  --resolution daily|minute      daily  = each day revealed in 4 steps (open, low/high, high/low, close)
                                 minute = every minute (yahoo: last ~30 days only)
  --approve-losses never|always  how YOU would answer loss-sale requests (default never = hold)
  --cash 25000

Blind: the real SwingBot runs on a simulated clock. Each day it gets ONLY finished
past days for its averages, and today's price as of the simulated "now". Future
days are not even loaded into the replay. Holdings carry over night to night.

Results: backtests/<timestamp>/  summary.md, events.csv, equity.csv, bot.log
"""
from __future__ import annotations

import argparse
import csv
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

from bot import ET, SwingBot
from daytrader.approvals import ApprovalBox
from daytrader.broker import PaperBroker
from daytrader.clock import SimClock
from daytrader.config import ROOT, load_config
from daytrader.history import DailyStore, HistoryStore, make_source, synth_day_from_daily
from daytrader.journal import Journal
from daytrader.ledger import Ledger
from daytrader.notify import NullNotifier
from daytrader.replay import ReplayData
from daytrader.risk import RiskLimits, RiskManager
from daytrader.watchlist import Watchlist, parse_watchlist


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Blind multi-day replay of the swing bot")
    p.add_argument("--from", dest="start", required=True)
    p.add_argument("--to", dest="end")
    p.add_argument("--weeks", type=int)
    p.add_argument("--symbols", nargs="*")
    p.add_argument("--watchlist", default=str(ROOT / "watchlist.yaml"))
    p.add_argument("--source", default="yahoo", choices=["yahoo", "alpaca", "schwab"])
    p.add_argument("--resolution", default="daily", choices=["daily", "minute"])
    p.add_argument("--approve-losses", default="never", choices=["never", "always"])
    p.add_argument("--cash", type=float)
    p.add_argument("--out")
    return p.parse_args(argv)


def main(argv=None) -> Path:
    args = parse_args(argv)
    cfg = load_config()
    start = date.fromisoformat(args.start)
    yesterday = datetime.now(ET).date() - timedelta(days=1)
    end = date.fromisoformat(args.end) if args.end else \
        (start + timedelta(weeks=args.weeks) if args.weeks else yesterday)
    end = min(end, yesterday)
    out = Path(args.out) if args.out else ROOT / "backtests" / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    base, n = out, 2
    while out.exists() and any(out.iterdir()):        # never reuse a folder: old cash/holdings would leak in
        out = base.with_name(f"{base.name}_{n}")
        n += 1
    out.mkdir(parents=True, exist_ok=True)

    # stock list: the watchlist file, optionally narrowed/extended with --symbols
    wl_text = Path(args.watchlist).read_text(encoding="utf-8")
    if args.symbols:
        data = yaml.safe_load(wl_text) or {}
        old = data.get("stocks") or {}
        data["stocks"] = {s.upper(): (old.get(s.upper()) or {}) for s in args.symbols}
        wl_text = yaml.safe_dump(data, sort_keys=False)
    rules = parse_watchlist(wl_text)
    (out / "watchlist.yaml").write_text(wl_text, encoding="utf-8")
    symbols = list(rules)

    clock_ref = [SimClock(datetime.combine(start, datetime.min.time(), ET))]
    logging.basicConfig(filename=out / "bot.log", level=logging.INFO, encoding="utf-8", force=True,
                        format="%(sim)s %(levelname)-7s %(name)s: %(message)s")

    class SimTime(logging.Filter):
        def filter(self, rec):
            rec.sim = clock_ref[0].now().astimezone(ET).strftime("%Y-%m-%d %H:%M ET")
            return True
    for h in logging.getLogger().handlers:
        h.addFilter(SimTime())
    logging.getLogger("httpx").setLevel(logging.WARNING)

    print(f"Loading daily history for {', '.join(symbols)} ({args.source}) ...")
    store = DailyStore(args.source, ROOT / "data_cache", cfg)
    daily = {s: store.get(s, start - timedelta(days=420), end) for s in symbols}
    days = sorted({b.day for bars in daily.values() for b in bars if start.isoformat() <= b.day <= end.isoformat()})
    if not days:
        sys.exit("No trading days found in that range.")
    minute_store = HistoryStore(make_source(args.source, cfg), ROOT / "data_cache", "") \
        if args.resolution == "minute" else None
    print(f"Blind replay: {len(days)} trading days {days[0]} -> {days[-1]}, resolution {args.resolution}, "
          f"loss requests answered '{args.approve_losses}'  ->  {out}")

    cash = args.cash or float(cfg.get_path("trading.dry_run_starting_cash", 25000))
    holder: list[SwingBot] = []
    broker = PaperBroker(out / "paper_account.json", cash, float(cfg.get_path("trading.dry_run_slippage_bps", 2)),
                         quote_fn=lambda s: holder[0].data.quote(s), now_fn=lambda: clock_ref[0].now())
    box = ApprovalBox(out / "approvals.json", lambda: clock_ref[0].now(), policy=args.approve_losses)
    notifier = NullNotifier()
    if args.resolution == "daily":
        cfg.setdefault("loop", {})["poll_seconds"] = 300          # prices only change at 4 steps a day
    bot = SwingBot(cfg, None, broker, RiskManager(RiskLimits.from_config(cfg.get("risk")), out / "state", out),
                   Ledger(out / "ledger.json"), box, notifier, Watchlist(out / "watchlist.yaml"),
                   Journal(out / "trades.csv", "backtest"), clock_ref[0])
    holder.append(bot)

    events, curve = [], []
    by_day = {s: {b.day: (i, b) for i, b in enumerate(bars)} for s, bars in daily.items()}
    for i, day in enumerate(days):
        d = date.fromisoformat(day)
        intraday = {}
        for s in symbols:
            hit = by_day[s].get(day)
            if not hit:
                continue                                   # not trading that day
            idx, bar = hit
            prev_close = daily[s][idx - 1].c if idx > 0 else bar.o
            if minute_store:
                minute_store.symbol = s
                minute_store.dir = ROOT / "data_cache" / s
                minute_store.dir.mkdir(parents=True, exist_ok=True)
                db = minute_store.day(d)
                if db:
                    intraday[s] = db
            else:
                intraday[s] = synth_day_from_daily(bar, prev_close)
        if not intraday:
            continue
        # ONLY finished days go in - the future does not exist for this replay
        past = {s: [b for b in daily[s] if b.day < day] for s in symbols}
        any_db = next(iter(intraday.values()))
        clock = SimClock(datetime.fromtimestamp(any_db.open_ts / 1000, ET) - timedelta(minutes=5))
        clock_ref[0] = clock
        data = ReplayData(clock, intraday, float(cfg.get_path("trading.backtest_spread_bps", 2)), daily=past)
        bot.data, bot.clock = data, clock
        res = bot.run_day(*data.regular_session(d))
        events += res.events
        curve.append((day, res.end_equity, sum(h.cost for h in bot.ledger.holdings.values())))
        if (i + 1) % 20 == 0 or i == len(days) - 1:
            print(f"  {day}  equity {res.end_equity:,.2f}  holding {len(bot.ledger.holdings)}  "
                  f"({i + 1}/{len(days)} days)")

    write_report(out, args, symbols, days, cash, events, curve, bot, daily, notifier)
    print(f"\nFull summary: {out / 'summary.md'}")
    return out


def write_report(out, args, symbols, days, cash, events, curve, bot, daily, notifier):
    with open(out / "events.csv", "w", newline="", encoding="utf-8") as fh:
        keys = ["time", "symbol", "action", "qty", "price", "pnl", "held_days", "reason"]
        w = csv.DictWriter(fh, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        w.writerows(events)
    with open(out / "equity.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["day", "equity", "money_in_stocks_at_cost"])
        w.writerows(curve)

    sells = [e for e in events if e["action"] == "SELL"]
    wins = [e for e in sells if e.get("pnl", 0) > 0]
    losses = [e for e in sells if e.get("pnl", 0) <= 0]
    buys = [e for e in events if e["action"] == "BUY"]
    adds = [e for e in events if str(e["action"]).startswith("ADD")]
    asked = [e for e in events if e["action"].startswith("ASKED")]
    blocked = [e for e in events if e["action"] == "buy blocked"]
    final = curve[-1][1]
    peak, max_dd = cash, 0.0
    for _, e, _ in curve:
        peak = max(peak, e)
        max_dd = max(max_dd, (peak - e) / peak * 100)
    avg_in = sum(c[2] for c in curve) / len(curve) / cash * 100 if curve else 0
    realized = sum(e.get("pnl", 0) for e in sells)

    last_day = days[-1]
    open_rows = []
    for s, h in bot.ledger.holdings.items():
        last = next((b.c for b in reversed(daily[s]) if b.day <= last_day), h.avg_cost)
        held = (date.fromisoformat(last_day) - date.fromisoformat(h.opened[:10])).days
        open_rows.append(f"| {s} | {h.qty} | ${h.avg_cost:,.2f} | ${last:,.2f} | ${(last - h.avg_cost) * h.qty:+,.2f} "
                         f"({(last / h.avg_cost - 1) * 100:+.1f}%) | {held} days |")

    def bh(sym):
        bars = [b for b in daily[sym] if days[0] <= b.day <= last_day]
        return (bars[-1].c / bars[0].o - 1) * 100 if bars else 0.0
    bh_rows = [f"| {s} | {bh(s):+.1f}% |" for s in symbols]
    eq_weight = sum(bh(s) for s in symbols) / len(symbols)

    lines = [
        f"# Blind backtest: {', '.join(symbols)}",
        "",
        f"- {len(days)} trading days, {days[0]} to {last_day} | source {args.source} | resolution {args.resolution}",
        f"- Loss-sale requests answered: **{args.approve_losses}** | look-ahead requests clipped: 0 by design",
        "",
        "## Result",
        f"- Start ${cash:,.2f} -> end ${final:,.2f} (**{(final / cash - 1) * 100:+.2f}%**) "
        f"- includes stocks still held, valued at the last price",
        f"- Realized profit from sells: ${realized:+,.2f} over {len(sells)} sells "
        f"({len(wins)} profitable, {len(losses)} at a loss)",
        f"- Average hold: {sum(e.get('held_days', 0) for e in sells) / len(sells):.1f} days" if sells else "- No sells",
        (f"- Average gain per sell on the money used: "
         f"{sum(e['pnl'] / (e['qty'] * e['price'] - e['pnl']) for e in sells) / len(sells) * 100:+.2f}%")
        if sells else "",
        f"- Buys: {len(buys)} new positions, {len(adds)} extra buys; {len(blocked)} buy signals blocked by limits/cash",
        f"- Loss-sale permission requests: {len(asked)}",
        f"- Max drawdown (marked to market): {max_dd:.1f}%  |  average money in stocks: {avg_in:.0f}% of starting cash",
        "",
        "## Still holding at the end (money waiting for a recovery)",
        "| Stock | Shares | Paid avg | Last price | Unrealized | Held |",
        "|---|---|---|---|---|---|",
        *(open_rows or ["| (none) | | | | | |"]),
        "",
        "## Compare: just buying and holding the same stocks",
        "| Stock | Buy & hold |",
        "|---|---|",
        *bh_rows,
        f"| **Equal-weight all** | **{eq_weight:+.1f}%** |",
        "",
        "If the bot's result isn't clearly better than buy-and-hold for the same period, the rules aren't adding value.",
        "",
        "Every action with reasons: events.csv | daily account value: equity.csv | full log (simulated times): bot.log",
    ]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n" + "\n".join(lines[5:30]))


if __name__ == "__main__":
    main()
