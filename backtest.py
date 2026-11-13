"""BLIND BACKTEST - replay past days through the real bot, as if they were live.

    python backtest.py --days 2025-03-10 2025-08-05 2026-01-14
    python backtest.py --from 2025-01-01 --to 2025-06-30
    python backtest.py --random 40 --from 2019-01-01 --to 2026-11-01      (no cherry-picking)

Options:  --source alpaca|schwab|yahoo   --cash 25000   --symbol SPY   --seed 7

How it stays blind:
  * The real Bot class runs on a simulated clock that only moves forward.
  * Each day is replayed ON ITS OWN: future days are not even loaded while a
    day runs, and within the day the bot only gets bars that have finished by
    the simulated "now" (see daytrader/replay.py).
  * Prices inside the current minute step open -> low/high -> close, so stops
    trigger like they would live. Fills pay the spread + slippage from config.
  * The benchmark columns are computed AFTER the day is over, only for the report.

Results land in backtests/<timestamp>/ : summary.md, days.csv, trades.csv, bot.log
"""
from __future__ import annotations

import argparse
import csv
import logging
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from bot import ET, Bot
from daytrader.broker import PaperBroker
from daytrader.clock import SimClock
from daytrader.config import ROOT, load_config
from daytrader.history import HistoryStore, make_source
from daytrader.journal import Journal
from daytrader.replay import ReplayData
from daytrader.risk import RiskLimits, RiskManager


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Blind day-by-day replay of the trading bot")
    p.add_argument("--days", nargs="*", help="specific days, YYYY-MM-DD")
    p.add_argument("--from", dest="start", help="range start YYYY-MM-DD")
    p.add_argument("--to", dest="end", help="range end YYYY-MM-DD (default: yesterday)")
    p.add_argument("--random", type=int, help="pick N random trading days inside --from/--to")
    p.add_argument("--seed", type=int, help="random seed (same seed = same days)")
    p.add_argument("--source", default="alpaca", choices=["alpaca", "schwab", "yahoo"])
    p.add_argument("--cash", type=float, help="starting pretend cash (default from config)")
    p.add_argument("--symbol", help="override strategy.symbol")
    p.add_argument("--out", help="output folder (default backtests/<timestamp>)")
    return p.parse_args(argv)


def weekdays(a: date, b: date) -> list[date]:
    out, d = [], a
    while d <= b:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def choose_days(args, store: HistoryStore) -> list[date]:
    if args.days:
        return sorted({date.fromisoformat(d) for d in args.days})
    if not args.start:
        sys.exit("Give --days, or --from (with optional --to / --random)")
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end) if args.end else datetime.now(ET).date() - timedelta(days=1)
    pool = weekdays(start, end)
    if not args.random:
        return pool
    rng = random.Random(args.seed)
    rng.shuffle(pool)
    picked = []
    for d in pool:                       # skip holidays until we have N real trading days
        if store.day(d):
            picked.append(d)
            if len(picked) == args.random:
                break
    return sorted(picked)


def price_at(db, when: datetime) -> float:
    """Report-only helper: last finished bar close at `when` (used after the day is over)."""
    ms = int(when.timestamp() * 1000)
    done = [b for b in db.bars if b["t"] + 60_000 <= ms]
    return done[-1]["c"] if done else db.prev_close


def main(argv=None) -> Path:
    args = parse_args(argv)
    cfg = load_config()
    if args.symbol:
        cfg.setdefault("strategy", {})["symbol"] = args.symbol
    symbol = cfg.get_path("strategy.symbol", "SPY")
    out = Path(args.out) if args.out else ROOT / "backtests" / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)

    logging.basicConfig(filename=out / "bot.log", level=logging.INFO, encoding="utf-8",
                        format="%(sim_time)s %(levelname)-7s %(name)s: %(message)s", force=True)
    clock_ref: list[SimClock] = [SimClock(datetime.now(ET))]

    class SimTime(logging.Filter):            # stamp log lines with SIMULATED time
        def filter(self, record):
            record.sim_time = clock_ref[0].now().astimezone(ET).strftime("%Y-%m-%d %H:%M:%S ET")
            return True
    for h in logging.getLogger().handlers:
        h.addFilter(SimTime())
    logging.getLogger("httpx").setLevel(logging.WARNING)

    store = HistoryStore(make_source(args.source, cfg), ROOT / "data_cache", symbol)
    days = choose_days(args, store)
    if not days:
        sys.exit("No days selected.")
    print(f"Blind replay of {len(days)} day(s) of {symbol} from {args.source} -> {out}")

    cash = args.cash or float(cfg.get_path("trading.dry_run_starting_cash", 25000))
    bot_holder: list[Bot] = []
    broker = PaperBroker(out / "paper_account.json", cash,
                         float(cfg.get_path("trading.dry_run_slippage_bps", 2)),
                         quote_fn=lambda s: bot_holder[0].data.quote(s),
                         now_fn=lambda: clock_ref[0].now())
    risk = RiskManager(RiskLimits.from_config(cfg.get("risk")), out / "state", out)  # kill switch file = out/STOP_TRADING
    journal = Journal(out / "trades.csv", "backtest")
    bot = Bot(cfg, None, broker, risk, journal, client=None, clock=clock_ref[0])
    bot_holder.append(bot)

    rows, equity_curve, peeks = [], [cash], 0
    for d in days:
        db = store.day(d)
        if db is None:
            print(f"  {d}  market closed - skipped")
            continue
        clock = SimClock(datetime.fromtimestamp(db.open_ts / 1000, ET) - timedelta(minutes=5))
        clock_ref[0] = clock
        data = ReplayData(clock, symbol, {d: db},
                          spread_bps=float(cfg.get_path("trading.backtest_spread_bps", 0.3)))
        bot.data, bot.clock = data, clock               # ONLY today's data is reachable
        sched = bot.schedule_for(data.regular_session(d))
        res = bot.run_day(sched)
        peeks += data.peek_attempts

        # ---- report-only benchmarks (computed after the day is over) ----
        day_ret = (db.bars[-1]["c"] / db.prev_close - 1) * 100
        last_half = (price_at(db, sched.exit_at) / price_at(db, sched.entry_start) - 1) * 100
        buy = next((f for f in res.fills if f.side in ("BUY", "SELL_SHORT")), None)
        sell = next((f for f in res.fills if f.side in ("SELL", "BUY_TO_COVER")), None)
        rows.append(dict(day=res.day, signal=res.signal, action=buy.side if buy else "none",
                         qty=buy.qty if buy else 0, entry=buy.price if buy else "",
                         exit=sell.price if sell else "", pnl=round(res.pnl, 2),
                         equity=round(res.end_equity, 2), notes="; ".join(res.notes),
                         spy_day_pct=round(day_ret, 3), spy_last_half_hour_pct=round(last_half, 3)))
        equity_curve.append(res.end_equity)
        print(f"  {res.day}  {rows[-1]['action']:<10} P&L {res.pnl:+9.2f}   equity {res.end_equity:,.2f}"
              f"   ({res.signal})")

    write_outputs(out, rows, equity_curve, cash, symbol, args, peeks)
    print(f"\nSummary: {out / 'summary.md'}")
    return out


def write_outputs(out: Path, rows, curve, cash, symbol, args, peeks) -> None:
    if rows:
        with open(out / "days.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    traded = [r for r in rows if r["action"] != "none"]
    wins = [r["pnl"] for r in traded if r["pnl"] > 0]
    losses = [r["pnl"] for r in traded if r["pnl"] <= 0]
    peak, max_dd = curve[0], 0.0
    for e in curve:
        peak = max(peak, e)
        max_dd = max(max_dd, (peak - e) / peak * 100)
    final = curve[-1]
    always_last_half = sum(r["spy_last_half_hour_pct"] for r in rows)
    traded_days_last_half = sum(r["spy_last_half_hour_pct"] for r in traded)
    pf = (sum(wins) / -sum(losses)) if losses and sum(losses) < 0 else float("inf") if wins else 0
    lines = [
        f"# Blind backtest: {symbol}",
        "",
        f"- Run: {datetime.now():%Y-%m-%d %H:%M}  |  source: {args.source}  |  days replayed: {len(rows)}",
        f"- Days asked for: {' '.join(args.days) if args.days else f'{args.start} to {args.end or 'yesterday'}'}"
        + (f" (random {args.random}, seed {args.seed})" if args.random else ""),
        f"- Look-ahead requests clipped: {peeks} (data the bot asked for that didn't exist yet at that moment)",
        "",
        "## Result",
        f"- Start {cash:,.2f} -> end {final:,.2f}  (**{(final / cash - 1) * 100:+.2f}%**, {final - cash:+,.2f})",
        f"- Days traded: {len(traded)} of {len(rows)}  |  wins {len(wins)}  losses {len(losses)}"
        + (f"  |  win rate {len(wins) / len(traded) * 100:.0f}%" if traded else ""),
        f"- Avg win {sum(wins) / len(wins):+.2f}" if wins else "- Avg win: n/a",
        f"- Avg loss {sum(losses) / len(losses):+.2f}" if losses else "- Avg loss: n/a",
        f"- Profit factor (gross wins / gross losses): {pf:.2f}",
        f"- Max drawdown: {max_dd:.2f}%",
        "",
        "## Is the signal adding anything? (report-only comparisons)",
        f"- SPY last-half-hour move summed over ALL replayed days: {always_last_half:+.3f}%  "
        "(= blindly buying the last 30 min every day, before costs)",
        f"- SPY last-half-hour move summed over the days the bot traded: {traded_days_last_half:+.3f}%  "
        "(the bot's choice of days, before costs)",
        "- If the bot's days aren't clearly better than all days, the morning signal isn't helping.",
        "",
        "Per-day detail: days.csv  |  every fill: trades.csv  |  full log (simulated times): bot.log",
    ]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n" + "\n".join(lines[6:15]))


if __name__ == "__main__":
    main()
