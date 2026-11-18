"""Offline tests - no Schwab, no internet.   Run:  .venv\\Scripts\\python -m pytest -q"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import ET, SwingBot  # noqa: E402
from daytrader import indicators as ind  # noqa: E402
from daytrader import rules as R  # noqa: E402
from daytrader.approvals import ApprovalBox  # noqa: E402
from daytrader.broker import PaperBroker  # noqa: E402
from daytrader.clock import SimClock  # noqa: E402
from daytrader.config import Config  # noqa: E402
from daytrader.history import synth_day_from_daily  # noqa: E402
from daytrader.indicators import DailyBar  # noqa: E402
from daytrader.journal import Journal  # noqa: E402
from daytrader.ledger import Ledger  # noqa: E402
from daytrader.notify import NullNotifier  # noqa: E402
from daytrader.replay import ReplayData  # noqa: E402
from daytrader.risk import RiskLimits, RiskManager  # noqa: E402
from daytrader.watchlist import StockRule, Watchlist, WatchlistError, parse_watchlist  # noqa: E402


# ------------------------------------------------------------ indicators
def test_indicators():
    c = [float(x) for x in range(1, 31)]
    assert ind.sma(c, 5) == 28
    assert ind.sma(c, 50) is None
    assert ind.ema(c, 10) == pytest.approx(25.5, abs=0.01)
    assert ind.stdev([2, 4, 4, 4, 5, 5, 7, 9], 8) == pytest.approx(2.0)
    assert ind.rsi(c, 14) == 100.0
    assert ind.rsi(list(reversed(c)), 14) == pytest.approx(0.0)


# ------------------------------------------------------------- watchlist
def test_watchlist_defaults_and_overrides():
    r = parse_watchlist("defaults: {dollars: 500, band: pct, buy_below: 3}\nstocks:\n  aapl: {}\n  NVDA: {dollars: 900}\n")
    assert r["AAPL"].dollars == 500 and r["AAPL"].buy_below == 3 and r["AAPL"].band == "pct"
    assert r["NVDA"].dollars == 900
    with pytest.raises(WatchlistError):
        parse_watchlist("stocks:\n  AAPL: {buy_belw: 3}\n")
    with pytest.raises(WatchlistError):
        parse_watchlist("stocks:\n  AAPL: {average: wma}\n")


def test_broken_edit_keeps_last_good_list(tmp_path):
    f = tmp_path / "w.yaml"
    f.write_text("stocks:\n  AAPL: {}\n")
    w = Watchlist(f)
    assert list(w.refresh()) == ["AAPL"]
    import os, time
    f.write_text("stocks: [[[")
    os.utime(f, (time.time() + 5, time.time() + 5))
    assert list(w.refresh()) == ["AAPL"] and w.error


# ---------------------------------------------------------------- ledger
def test_ledger_remembers_every_purchase(tmp_path):
    L = Ledger(tmp_path / "l.json")
    L.record_buy("AAPL", 10, 100.0, "t1")
    L.record_buy("AAPL", 10, 90.0, "t2")
    h = Ledger(tmp_path / "l.json").get("AAPL")           # survives restart
    assert h.qty == 20 and h.avg_cost == 95.0 and h.adds == 1 and h.last_buy_price == 90.0
    L.record_sell("AAPL", 15)                              # FIFO
    assert [(l.qty, l.price) for l in L.get("AAPL").lots] == [(5, 90.0)]
    assert L.shrink_to("AAPL", 2) == 3


# ----------------------------------------------------------------- rules
def bars_from(closes, start=date(2025, 1, 1)):
    out, d = [], start
    for c in closes:
        out.append(DailyBar(d.isoformat(), c, c * 1.01, c * 0.99, c))
        d += timedelta(days=1)
    return out


def test_sell_target_never_below_cost():
    rule = StockRule("X", band="pct", buy_below=3, sell_above=2, min_profit_pct=0.5)
    lv = R.levels(rule, bars_from([100.0] * 25))
    from daytrader.ledger import Holding, Lot
    h = Holding("X", [Lot(10, 110.0, "t")])
    assert lv.sell_at == pytest.approx(102.0)
    assert R.sell_target(rule, lv, h) == pytest.approx(110.55)   # cost + 0.5% wins


def test_sell_target_daily_move():
    from daytrader.ledger import Holding, Lot
    lv = R.levels(StockRule("X", band="pct", buy_below=3, sell_above=2), bars_from([100.0] * 25))
    assert lv.daily_move == pytest.approx(2.0)                  # each test bar ranges 99 -> 101
    h = Holding("X", [Lot(10, 110.0, "t")])
    t = lambda m: R.sell_target(StockRule("X", band="pct", buy_below=3, sell_above=2, min_profit_move=m), lv, h)
    assert t(0) == pytest.approx(110.55)                        # off: unchanged behaviour
    assert t(1.0) == pytest.approx(112.0)                       # cost + one full daily move
    assert t(0.5) == pytest.approx(111.0)
    assert t(0.25) == pytest.approx(110.55)                     # +0.50 is less than cost + 0.5%, so that wins
    with pytest.raises(WatchlistError):
        parse_watchlist("stocks:\n  X: {min_profit_move: -1}\n")


def test_safety_net_pauses_buying_until_sold(tmp_path):
    from daytrader.ledger import Holding, Lot
    bars = bars_from([100.0] * 20 + [110, 108, 105, 103, 101])      # peak close 110 in the last 5 days
    assert ind.drop_from_peak(bars, 99.0, 5) == pytest.approx(10.0)
    assert ind.drop_from_peak(bars, 120.0, 5) == 0.0
    rule = StockRule("X", drop_stop_pct=10, drop_stop_days=5)
    h = Holding("X", [Lot(10, 105.0, "t")])
    assert R.safety_net_trips(StockRule("X"), bars, h, 90.0) is None       # off by default
    assert R.safety_net_trips(rule, bars, h, 100.0) is None                # only -9.1%
    assert R.safety_net_trips(rule, bars, h, 99.0) == pytest.approx(10.0)  # -10% -> trips
    # once tripped: no extra buys, even with every other reason to add
    lv = R.Levels(average=120, buy_at=115, sell_at=130)
    hl = R.Health(failing=False, rebound=True)
    assert R.want_add(rule, lv, h, 90.0, hl)
    h.paused = "tripped"
    assert not R.want_add(rule, lv, h, 90.0, hl)
    assert R.safety_net_trips(rule, bars, h, 80.0) is None                 # doesn't re-trip / re-notify
    # remembered across restarts, and cleared once everything is sold
    led = Ledger(tmp_path / "l.json")
    led.record_buy("X", 10, 105.0, "t")
    led.get("X").paused = "tripped"
    led.save()
    assert Ledger(tmp_path / "l.json").get("X").paused == "tripped"
    led.record_sell("X", 10)
    led.record_buy("X", 5, 95.0, "t2")
    assert led.get("X").paused == ""                                       # fresh start after selling out
    with pytest.raises(WatchlistError):
        parse_watchlist("stocks:\n  X: {drop_stop_pct: -5}\n")


def test_health_failing_vs_rebound():
    down = bars_from([200 - i * 0.5 for i in range(260)])          # long steady decline
    hl = R.health(down, down[-1].c * 0.995)
    assert hl.failing and not hl.rebound
    up = bars_from([100 + i * 0.4 for i in range(250)] + [200, 196, 192, 188, 184, 180, 176, 172, 168, 164])
    hl2 = R.health(up, 167.0)                                       # uptrend, sharp dip, bouncing today
    assert hl2.rebound and not hl2.failing


# -------------------------------------------------------------- approvals
def test_approval_needs_right_code_and_expires(tmp_path):
    now = [datetime(2026, 1, 5, 15, tzinfo=timezone.utc)]
    box = ApprovalBox(tmp_path / "a.json", lambda: now[0], ttl_minutes=60)
    a, new = box.request("X", 10, 90, 100, "test")
    assert new and box.request("X", 10, 89, 100, "again")[1] is False   # no duplicates
    assert "wrong code" in box.resolve(a.id, "nope", True, "t")
    now[0] += timedelta(minutes=61)
    assert box.expire_old() and box.pending() == []
    b, _ = box.request("X", 10, 90, 100, "test")
    assert "APPROVED" in box.resolve(b.id, b.token, True, "phone")


# --------------------------------------------- blind multi-day bot replay
def run_swing(tmp_path, closes_hist, days_path, watch_yaml, policy="never", cash=10_000, **risk):
    """closes_hist / days_path: list (symbol X) or {symbol: list}. days_path items are (o,h,l,c)."""
    if not isinstance(closes_hist, dict):
        closes_hist, days_path = {"X": closes_hist}, {"X": days_path}
    n_days = len(next(iter(days_path.values())))
    replay_days, d = [], date(2026, 1, 5)
    while len(replay_days) < n_days:
        if d.weekday() < 5:
            replay_days.append(d)
        d += timedelta(days=1)
    all_bars = {}
    for sym, closes in closes_hist.items():
        bars = bars_from(closes, date(2024, 1, 1))
        for day, (o, h, l, c) in zip(replay_days, days_path[sym]):
            bars.append(DailyBar(day.isoformat(), o, h, l, c))
        all_bars[sym] = bars
    (tmp_path / "w.yaml").write_text(watch_yaml)
    clock = [SimClock(datetime(2026, 1, 5, 9, tzinfo=ET))]
    holder = []
    broker = PaperBroker(tmp_path / "p.json", cash, 0, lambda s: holder[0].data.quote(s), lambda: clock[0].now())
    box = ApprovalBox(tmp_path / "a.json", lambda: clock[0].now(), policy=policy)
    notes = NullNotifier()
    cfg = Config({"loop": {"poll_seconds": 300, "start_minutes_after_open": 0}})
    bot = SwingBot(cfg, None, broker, RiskManager(RiskLimits(**risk), tmp_path / "s", tmp_path),
                   Ledger(tmp_path / "l.json"), box, notes, Watchlist(tmp_path / "w.yaml"),
                   Journal(tmp_path / "t.csv", "test"), clock[0])
    holder.append(bot)
    events = []
    for day in replay_days:
        intraday, past = {}, {}
        for sym, bars in all_bars.items():
            i = next(k for k, b in enumerate(bars) if b.day == day.isoformat())
            intraday[sym] = synth_day_from_daily(bars[i], bars[i - 1].c)
            past[sym] = bars[:i]
        db = next(iter(intraday.values()))
        clock[0] = SimClock(datetime.fromtimestamp(db.open_ts / 1000, ET) - timedelta(minutes=5))
        bot.data = ReplayData(clock[0], intraday, 0, daily=past)
        bot.clock = clock[0]
        events += bot.run_day(*bot.data.regular_session(day)).events
    return bot, events, notes


WL = "defaults: {dollars: 1000, band: pct, buy_below: 3, sell_above: 2, min_profit_pct: 0.5, max_adds: 0}\nstocks:\n  X: {}\n"


def test_buys_dip_holds_overnight_sells_at_profit(tmp_path):
    hist = [100.0] * 260
    path = [(99, 99.5, 96.0, 97.0),      # day 1: dips to 96 (<97 buy level) -> buy
            (97, 98.0, 96.5, 97.5),      # day 2: hold overnight
            (98, 103.0, 97.8, 102.5)]    # day 3: hits 102 (avg 100 + 2%) -> sell
    bot, ev, _ = run_swing(tmp_path, hist, path, WL)
    acts = [e["action"] for e in ev if e["action"] in ("BUY", "SELL")]
    assert acts == ["BUY", "SELL"]
    sell = next(e for e in ev if e["action"] == "SELL")
    assert sell["pnl"] > 0 and sell["held_days"] >= 2
    assert not bot.ledger.holdings


def test_never_sells_below_cost_without_ok(tmp_path):
    hist = [100.0] * 260
    path = [(99, 99.5, 96.0, 97.0)] + [(95 - i, 95.5 - i, 93 - i, 94 - i) for i in range(6)]  # keeps falling
    bot, ev, notes = run_swing(tmp_path, hist, path, WL)
    assert [e["action"] for e in ev if e["action"] in ("BUY", "SELL")] == ["BUY"]
    assert "X" in bot.ledger.holdings                       # still holding, no forced sale
    assert any("down" in t for t, _ in notes.sent)          # heads-up was sent


def test_asks_permission_only_when_failing_and_cash_needed(tmp_path):
    # long decline -> X is "failing"; tiny account so a 2nd stock's buy can't be funded
    hist = [200 - i * 0.35 for i in range(260)]
    last = hist[-1]
    wl = ("defaults: {dollars: 1000, band: pct, buy_below: 3, sell_above: 2, max_adds: 0, loss_alert_pct: 50, avoid_failing: false}\n"
          "stocks:\n  X: {}\n")
    falling = [(last * 0.97 - i, last * 0.97 - i + 0.2, last * 0.96 - i, last * 0.965 - i) for i in range(4)]
    bot, ev, notes = run_swing(tmp_path, hist, falling, wl, policy="never", cash=1100)
    # only one stock and nothing else wants cash -> must NOT ask
    assert not [e for e in ev if e["action"].startswith("ASKED")]
    assert "X" in bot.ledger.holdings


def test_kill_switch_blocks_everything(tmp_path):
    (tmp_path / "STOP_TRADING").write_text("")
    bot, ev, _ = run_swing(tmp_path, [100.0] * 260, [(99, 99.5, 96.0, 97.0)], WL)
    assert not [e for e in ev if e["action"] == "BUY"]


def test_replay_daily_bars_are_blind():
    clock = SimClock(datetime(2026, 1, 6, 10, tzinfo=ET))
    bar = DailyBar("2026-01-06", 10, 11, 9, 10.5)
    past = [DailyBar("2026-01-05", 9, 10, 8, 9.5)]
    rd = ReplayData(clock, {"X": synth_day_from_daily(bar, 9.5)}, 0, daily={"X": past})
    assert [b.day for b in rd.daily_bars("X", date(2026, 1, 6))] == ["2026-01-05"]
    assert rd.daily_bars("X", date(2026, 1, 9)) and rd.peek_attempts == 1   # asking for later = clipped
    # 10:00 -> still the open price; low comes at 10:30 on an up day
    assert rd.quote("X").last == 10


def _failing_then_cash_crunch(tmp_path, policy):
    """X: long decline (failing), bot already holds it at a loss. Y: healthy, dips below its buy
    level on day 3, but there's no cash -> bot should ASK to sell X."""
    x_hist = [200 - i * 0.35 for i in range(260)]
    lx = x_hist[-1]
    x_days = [(lx * 0.97, lx * 0.97, lx * 0.955, lx * 0.96)] + \
             [(lx * 0.95 - i * 0.3, lx * 0.95 - i * 0.3, lx * 0.94 - i * 0.3, lx * 0.945 - i * 0.3) for i in range(3)]
    y_hist = [100.0] * 260
    y_days = [(100, 100.5, 99.5, 100), (100, 100.5, 99.5, 100), (99, 99.2, 95.0, 96.0), (96, 97, 95.5, 96.5)]
    wl = ("defaults: {dollars: 1000, band: pct, buy_below: 3, sell_above: 2, max_adds: 0, loss_alert_pct: 50, avoid_failing: false}\n"
          "stocks:\n  X: {}\n  Y: {}\n")
    return run_swing(tmp_path, {"X": x_hist, "Y": y_hist}, {"X": x_days, "Y": y_days}, wl,
                     policy=policy, cash=1100)


def test_asks_when_failing_and_cash_needed_and_denial_keeps_holding(tmp_path):
    bot, ev, notes = _failing_then_cash_crunch(tmp_path, "never")
    assert [e for e in ev if e["symbol"] == "X" and e["action"].startswith("ASKED")]
    assert "X" in bot.ledger.holdings                                   # denied -> still held
    assert not [e for e in ev if e["symbol"] == "X" and e["action"] == "SELL"]


def test_approved_loss_sale_frees_cash_for_the_better_stock(tmp_path):
    bot, ev, notes = _failing_then_cash_crunch(tmp_path, "always")
    sells = [e for e in ev if e["symbol"] == "X" and e["action"] == "SELL"]
    assert sells and sells[0]["pnl"] < 0 and "approved" in sells[0]["reason"]
    assert [e for e in ev if e["symbol"] == "Y" and e["action"] == "BUY"]


def test_does_not_buy_a_failing_stock(tmp_path):
    hist = [200 - i * 0.35 for i in range(260)]
    last = hist[-1]
    wl = "defaults: {dollars: 1000, band: pct, buy_below: 3, sell_above: 2}\nstocks:\n  X: {}\n"
    bot, ev, _ = run_swing(tmp_path, hist, [(last * 0.97, last * 0.97, last * 0.95, last * 0.955)], wl)
    assert not [e for e in ev if e["action"] == "BUY"]
    assert [e for e in ev if e["action"] == "skipped (failing)"]
