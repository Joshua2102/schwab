# Schwab day-trading bot

A small, safety-first Python bot for a Charles Schwab account. It starts in
**dry-run mode**: it watches real Schwab prices but only *pretends* to trade.
It can't place a real order until you flip two separate switches.

Background research (evidence, risk rules, the 2026 PDT change, taxes, the Schwab API):
`C:\Users\Alchemy\reports\Day trading and Schwab bot.md`

## What it does (one trade a day, at most)

The strategy is **SPY intraday momentum**. It's the one intraday pattern with
peer-reviewed support (Gao, Han, Li & Zhou, *Journal of Financial Economics*, 2018).

1. At 10:00 ET it checks how SPY moved from yesterday's close.
2. If the morning was **up**, it buys SPY 30 minutes before the close.
3. It sells 2 minutes before the bell, so nothing is ever held overnight.
4. A down morning means no trade. That's the default `long_only: true`, which also works in a cash account.
5. The stop-loss is 0.75% below entry.

The edge is **small**. Trading costs are the real test, which is why dry run comes first.

## Safety limits (see `config.yaml`)

Every order goes through one risk gate (`daytrader/risk.py`):

| Limit | Default |
|---|---|
| Risk per trade (if the stop hits) | 0.5% of account |
| Max position | $2,000 and at most 50% of account |
| Daily loss limit | -2% → closes the position, no more trades today (survives restarts) |
| Max drawdown from peak | -10% → bot locks until you reset `state/` |
| Max entries per day | 3 |
| Max orders per minute | 5 (runaway-loop guard) |
| Stale prices | won't trade on a quote older than 15 s |
| Duplicate orders | blocked while an order is working |
| Kill switch | create a file named `STOP_TRADING` in this folder → closes the position and halts |
| Live orders | always limit orders priced to fill right away; never plain market orders. Anything unfilled after 20 s is cancelled |

## One-time setup

1. **Schwab developer account.** Go to https://developer.schwab.com and register
   with the **same email** as your Schwab brokerage login.
2. **Create an app.** Request "Trader API – Individual" with both
   **Accounts and Trading Production** and **Market Data Production**.
   - Callback URL: `https://127.0.0.1:8182` (exactly; no trailing slash).
   - Order limit: 120.
   - Wait until the status says **Ready For Use**. "Approved – Pending" isn't enough.
     It can take from a couple of days to a few weeks.
3. Log in to **thinkorswim** once with your Schwab account. Some API order features need it.
4. Copy `.env.example` to `.env` and paste in the app's **App Key** and **Secret**.
5. Install:
   ```
   python -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt
   ```
6. Log in: `.venv\Scripts\python login.py`
   - A browser opens. Log in to Schwab and approve.
   - When it redirects to 127.0.0.1, your browser may warn about the certificate. That's expected; continue.

## Every week: re-login (Schwab rule)

Schwab's login token dies **7 days** after you log in, and code isn't allowed
to renew it. Run `login.py` every **Sunday**. The bot log warns you a day ahead.

## Running it

```
.venv\Scripts\python bot.py
```

- Logs: `logs\bot.log`
- Every fill: `logs\trades_dry_run.csv` (or `trades_live.csv`)
- Pretend account: `state\paper_account.json` (delete it to restart at $25,000)

Run the offline tests any time with `.venv\Scripts\python -m pytest -q`.

## Blind backtesting (replay any past day as if it were live)

```
.venv\Scripts\python backtest.py --days 2025-03-10 2025-08-05
.venv\Scripts\python backtest.py --from 2025-01-01 --to 2025-06-30
.venv\Scripts\python backtest.py --random 40 --from 2019-01-01 --to 2026-11-01 --seed 7
```

**How it stays blind:**
- The real bot runs on a pretend clock that only moves forward. Each check (every 5 seconds by default) gets **only the price at that moment**.
- If the bot asks for earlier prices from today (it needs the 10:00 am price at 3:30 pm), it only gets minute bars that have already finished. It can never see later in the day.
- Each day is replayed on its own. Future days aren't even loaded while a day runs.
- Within a minute, the price steps through open → low/high → close in 15-second steps, so stop-losses trigger realistically.
- Fills pay the bid/ask spread plus slippage.
- The tests prove it (`test_replay_never_reveals_future_bars`). The summary also counts any request for data that didn't exist yet ("look-ahead requests clipped").

**Where the old prices come from (`--source`):**

| Source | How far back | Needs |
|---|---|---|
| `alpaca` (default) | years (2016+) | `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` in `.env` (a free Alpaca account works) |
| `schwab` | about 48 days | your Schwab login |
| `yahoo` | about 30 days | nothing (quick tests) |

Each day is downloaded once and saved in `data_cache\`.

**Output:** `backtests\<timestamp>\` holds:
- `summary.md`: result, win rate, drawdown, and whether the morning signal beats blindly buying the last half hour
- `days.csv`: one line per day
- `trades.csv`: every fill
- `bot.log`: the full log, stamped with the simulated times

**Tip:** use `--random` to avoid cherry-picking days.

## Going live: the ladder (don't skip rungs)

1. **Dry run for 4–8 weeks.** Compare the results to just holding SPY.
   If it isn't clearly better *after* costs, stop here.
2. **Live with 1 share.** Set `max_position_dollars` to about one SPY share's price.
   Then:
   - set `trading.mode: live`
   - add `SCHWAB_LIVE_CONFIRM=I_UNDERSTAND` to `.env`
3. Run about 100 trades at that size before raising limits, and raise them slowly.

## Rules and taxes (Nov 2026)

- **No more $25k pattern-day-trader rule.** FINRA replaced it (effective June 4, 2026).
  Schwab stopped counting day trades on June 8, 2026.
- **Margin accounts:** need $2,000 for intraday buying power.
- **Cash accounts:** you can only trade with settled cash (T+1). The bot uses
  Schwab's "cash available for trading" in a cash account.
- **Taxes:** every trade is short-term, taxed as ordinary income. Watch out for
  **wash sales** when repeatedly trading SPY at a loss. Talk to a trader-tax CPA
  about the Section 475(f) election before April 15, 2027.

## Files

```
bot.py              main loop (sleeps when the market is closed, handles early-close days)
login.py            weekly Schwab login
config.yaml         every knob and safety limit
daytrader/
  strategy.py       intraday momentum signal + schedule
  risk.py           the risk gate (sizing, loss limits, kill switch, throttles)
  broker.py         SchwabData (prices), SchwabBroker (real orders), PaperBroker (pretend)
  auth.py           token handling
  journal.py        CSV trade log + rotating logs
tests/test_bot.py   offline tests incl. simulated trading days
```
