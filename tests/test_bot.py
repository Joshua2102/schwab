"""Offline tests - no Schwab connection needed.  Run:  .venv\\Scripts\\python -m pytest -q"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot as botmod  # noqa: E402
from daytrader import strategy as strat  # noqa: E402
from daytrader.broker import PaperBroker  # noqa: E402
from daytrader.clock import SimClock  # noqa: E402
from daytrader.history import DayBars  # noqa: E402
from daytrader.replay import ReplayData  # noqa: E402
from daytrader.config import Config  # noqa: E402
from daytrader.journal import Journal  # noqa: E402
from daytrader.models import Quote  # noqa: E402
from daytrader.risk import RiskLimits, RiskManager  # noqa: E402

T0 = datetime(2026, 11, 12, 14, 30, tzinfo=timezone.utc)   # 9:30 ET
CLOSE = T0 + timedelta(hours=6, minutes=30)                # 16:00 ET


def q(price, t=T0, spread=0.02, prev=100.0):
    return Quote("SPY", price - spread / 2, price + spread / 2, price, prev, t)


# ------------------------------------------------------------------ risk
def make_risk(tmp_path, **kw):
    r = RiskManager(RiskLimits(**kw), tmp_path / "state", tmp_path)
    r.start_day(date(2026, 11, 12), 10_000)
    return r


def test_sizing_uses_tightest_cap(tmp_path):
    r = make_risk(tmp_path, risk_per_trade_pct=0.5, stop_loss_pct=0.75,
                  max_position_dollars=2000, max_position_pct_of_equity=50)
    # by risk: 50 / 0.75 = 66 sh; by $cap: 2000/100 = 20 sh -> 20
    assert r.size_entry(100, 10_000, 10_000) == 20
    # buying power is the tightest
    assert r.size_entry(100, 10_000, 500) == 4


def test_daily_loss_locks_for_the_day(tmp_path):
    r = make_risk(tmp_path, daily_loss_limit_pct=2.0)
    assert r.update_equity(9_850) is None
    assert "daily loss" in r.update_equity(9_790)
    # bounce back does NOT unlock
    assert "daily loss" in r.update_equity(10_000)
    d = r.approve_entry(now=T0, quote_time=T0, price=100, equity=10_000, buying_power=10_000,
                        has_position=False, has_open_order=False)
    assert not d.ok


def test_lock_survives_restart(tmp_path):
    r = make_risk(tmp_path, daily_loss_limit_pct=2.0)
    r.update_equity(9_700)
    r2 = RiskManager(RiskLimits(daily_loss_limit_pct=2.0), tmp_path / "state", tmp_path)
    r2.start_day(date(2026, 11, 12), 9_700)
    assert r2.update_equity(9_700)          # still locked
    r3 = RiskManager(RiskLimits(daily_loss_limit_pct=2.0), tmp_path / "state", tmp_path)
    r3.start_day(date(2026, 11, 13), 9_700)  # new day -> fresh
    assert r3.update_equity(9_700) is None


def test_kill_switch_stale_quote_dupes_and_rate(tmp_path):
    r = make_risk(tmp_path, max_orders_per_minute=2, max_quote_age_seconds=15)
    base = dict(now=T0, price=100, equity=10_000, buying_power=10_000)
    assert not r.approve_entry(quote_time=T0 - timedelta(seconds=30), has_position=False,
                               has_open_order=False, **base).ok
    assert not r.approve_entry(quote_time=T0, has_position=True, has_open_order=False, **base).ok
    assert not r.approve_entry(quote_time=T0, has_position=False, has_open_order=True, **base).ok
    r.record_order(T0)
    r.record_order(T0)
    assert "rate" in r.approve_entry(quote_time=T0, has_position=False, has_open_order=False, **base).reason
    (tmp_path / "STOP_TRADING").write_text("")
    assert "kill switch" in r.update_equity(10_000)


def test_max_drawdown(tmp_path):
    r = make_risk(tmp_path, max_drawdown_pct=10, daily_loss_limit_pct=50)
    r.update_equity(12_000)
    assert r.update_equity(10_900) is None
    assert "drawdown" in r.update_equity(10_700)


# -------------------------------------------------------------- strategy
def test_signal():
    s = strat.compute_signal(100, 100.5, long_only=True, min_signal_pct=0)
    assert s.direction == 1
    assert strat.compute_signal(100, 99.5, long_only=True, min_signal_pct=0).direction == 0
    assert strat.compute_signal(100, 99.5, long_only=False, min_signal_pct=0).direction == -1
    assert strat.compute_signal(100, 100.1, long_only=True, min_signal_pct=0.2).direction == 0
    assert strat.compute_signal(0, 100, long_only=True, min_signal_pct=0).direction == 0


def test_price_at_1000_picks_959_bar():
    ms = lambda dt: int(dt.timestamp() * 1000)  # noqa: E731
    candles = [{"datetime": ms(T0 + timedelta(minutes=m)), "close": 100 + m / 100} for m in range(0, 40)]
    assert strat.price_at_1000(candles, T0) == pytest.approx(100.29)


def test_schedule_early_close():
    early = T0 + timedelta(hours=3, minutes=30)   # 1:00 pm close
    s = strat.build_schedule(T0, early, 30, 2)
    assert s.entry_start == early - timedelta(minutes=30)
    assert s.exit_at == early - timedelta(minutes=2)
    assert s.entry_end <= s.exit_at - timedelta(minutes=5)


# ---------------------------------------------------------- paper broker
def test_paper_round_trip_costs_money_when_flat(tmp_path):
    pb = PaperBroker(tmp_path / "p.json", 10_000, 2, lambda s: q(100))
    pb.submit("SPY", "BUY", 10, q(100))
    assert pb.position("SPY").qty == 10
    pb.submit("SPY", "SELL", 10, q(100))
    assert pb.position("SPY") is None
    assert pb.cash < 10_000             # spread + slippage cost something
    assert pb.cash > 9_990
    # state persists
    assert PaperBroker(tmp_path / "p.json", 0, 2, lambda s: q(100)).cash == pb.cash


# ----------------------------------------------------- full simulated day
class FakeData:
    def __init__(self, clock, path):
        self.clock = clock
        self.path = path      # function: time -> price

    def quote(self, symbol):
        return q(self.path(self.clock[0]), self.clock[0])

    def minute_candles(self, symbol, start, end):
        ms = lambda dt: int(dt.timestamp() * 1000)  # noqa: E731
        c = [{"datetime": ms(T0 + timedelta(minutes=m)), "close": self.path(T0 + timedelta(minutes=m))}
             for m in range(0, 31)]
        return c, 100.0

    def regular_session(self, day):
        return T0, CLOSE


class _ClockList(list):
    """Adapter so FakeData can read clock[0]."""
    def __init__(self, sim):
        super().__init__()
        self.sim = sim

    def __getitem__(self, i):
        return self.sim.now()


def run_sim_day(tmp_path, monkeypatch, path, **risk_kw):
    sim = SimClock(CLOSE - timedelta(minutes=31))
    clock = _ClockList(sim)
    data = FakeData(clock, path)
    broker = PaperBroker(tmp_path / "paper.json", 25_000, 2, data.quote, now_fn=sim.now)
    limits = dict(max_quote_age_seconds=15, max_position_dollars=5000)
    limits.update(risk_kw)
    risk = RiskManager(RiskLimits(**limits), tmp_path / "state", tmp_path)
    cfg = Config({"strategy": {"symbol": "SPY", "long_only": True},
                  "risk": {"stop_loss_pct": 0.75}, "loop": {"poll_seconds": 5}})
    journal = Journal(tmp_path / "trades.csv", "dry_run")
    b = botmod.Bot(cfg, data, broker, risk, journal, clock=sim)
    b.run_day(strat.build_schedule(T0, CLOSE, 30, 2))
    return broker, (tmp_path / "trades.csv").read_text().splitlines()


def test_sim_up_morning_buys_and_flattens(tmp_path, monkeypatch):
    # +0.5% morning, then drifts up into the close
    def path(t):
        mins = (t - T0).total_seconds() / 60
        return 100.5 + max(0, mins - 360) * 0.01
    broker, rows = run_sim_day(tmp_path, monkeypatch, path)
    assert broker.position("SPY") is None              # flat at the close
    assert len(rows) == 3                              # header + entry + exit
    assert ",BUY," in rows[1] and ",SELL," in rows[2] and "end of day" in rows[2]
    assert broker.cash > 25_000                        # price rose -> profit


def test_sim_stop_loss_fires(tmp_path, monkeypatch):
    def path(t):
        mins = (t - T0).total_seconds() / 60
        return 100.5 if mins < 365 else 99.0           # crash 5 min after entry
    broker, rows = run_sim_day(tmp_path, monkeypatch, path)
    assert broker.position("SPY") is None
    assert "stop" in rows[2]


def test_sim_down_morning_long_only_does_nothing(tmp_path, monkeypatch):
    broker, rows = run_sim_day(tmp_path, monkeypatch, lambda t: 99.5)
    assert len(rows) == 1 and broker.cash == 25_000


def test_sim_kill_switch_blocks_entry(tmp_path, monkeypatch):
    (tmp_path / "STOP_TRADING").write_text("")
    monkeypatch.setattr(botmod, "ROOT", tmp_path)
    broker, rows = run_sim_day(tmp_path, monkeypatch, lambda t: 100.5)
    assert len(rows) == 1


# ------------------------------------------------- blind replay: no peeking
def make_daybars(price_fn):
    ms = lambda dt: int(dt.timestamp() * 1000)  # noqa: E731
    bars = []
    for m in range(390):
        t = T0 + timedelta(minutes=m)
        p = price_fn(m)
        bars.append(dict(t=ms(t), o=p, h=p + 0.5, l=p - 0.5, c=p + 0.1, v=1000))
    return DayBars("2026-11-12", ms(T0), ms(CLOSE), 100.0, bars)


def test_replay_never_reveals_future_bars():
    db = make_daybars(lambda m: 100 + m)        # price = 100 + minute number
    clock = SimClock(T0 + timedelta(minutes=45, seconds=30))   # 10:15:30
    rd = ReplayData(clock, "SPY", {date(2026, 11, 12): db})
    candles, prev = rd.minute_candles("SPY", T0, CLOSE)       # ask for the WHOLE day
    assert prev == 100.0
    assert len(candles) == 45                                   # only bars 9:30..10:14 finished
    assert max(c["datetime"] for c in candles) < int(clock.now().timestamp() * 1000) - 60_000 + 1
    assert rd.peek_attempts == 1
    # quote inside the 10:15 bar walks open->low->high->close, never ahead of time
    bar = db.bars[45]
    assert rd.quote("SPY").last == bar["h"]       # 30s into an up bar: open(0-15s) low(15-30s) HIGH(30-45s)
    clock.sleep(20)                                             # 50s in
    assert rd.quote("SPY").last == bar["c"]


def test_replay_quote_before_open_is_prev_close():
    db = make_daybars(lambda m: 100 + m)
    clock = SimClock(T0 - timedelta(minutes=5))
    rd = ReplayData(clock, "SPY", {date(2026, 11, 12): db})
    assert rd.quote("SPY").last == 100.0
    assert rd.minute_candles("SPY", T0, CLOSE)[0] == []


def test_full_replay_day_through_real_bot(tmp_path):
    # Up morning (+0.5% by 10:00), then flat: bot should buy at 15:30, sell at 15:58.
    db = make_daybars(lambda m: 100.4 if m < 30 else 100.5)
    clock = SimClock(T0 - timedelta(minutes=5))
    rd = ReplayData(clock, "SPY", {date(2026, 11, 12): db})
    broker = PaperBroker(tmp_path / "p.json", 25_000, 2, rd.quote, now_fn=clock.now)
    risk = RiskManager(RiskLimits(max_position_dollars=5000), tmp_path / "s", tmp_path)
    cfg = Config({"strategy": {"symbol": "SPY", "long_only": True},
                  "risk": {"stop_loss_pct": 0.75}, "loop": {"poll_seconds": 5}})
    b = botmod.Bot(cfg, rd, broker, risk, Journal(tmp_path / "t.csv", "backtest"), clock=clock)
    res = b.run_day(strat.build_schedule(T0, CLOSE, 30, 2))
    assert [f.side for f in res.fills] == ["BUY", "SELL"]
    assert res.fills[0].time.astimezone(botmod.ET).strftime("%H:%M") == "15:30"
    assert res.fills[1].time.astimezone(botmod.ET).strftime("%H:%M") == "15:58"
    assert broker.position("SPY") is None
    assert rd.peek_attempts == 0      # at 15:30 the 9:30-10:01 window is fully in the past
