# Schwab swing-trading bot

You give it a list of stocks and your rules. It:
- **buys** a stock when it dips below its average
- **sells** it above the average, **only at a profit**
- holds overnight or for weeks if needed
- remembers the exact price of every share it buys
- **never sells below what you paid unless you approve it.** It asks on your phone, as a popup on this computer, and by email.

It starts in **dry-run mode**: real Schwab prices, pretend orders.

Background research: `C:\Users\Alchemy\reports\Day trading and Schwab bot.md`

## Your stock list: `watchlist.yaml`

Edit it in Notepad or on the bot's page at http://127.0.0.1:8765. The bot re-reads it every minute.

```yaml
defaults:            # applies to every stock unless overridden
  dollars: 1000      # spend this much per buy
  average: sma       # sma = simple average | ema = recent days count more
  average_days: 20   # 20 trading days = about a month
  band: stdev        # how "below/above the average" is measured:
                     #   pct   -> percent (buy_below: 3 = 3% under)
                     #   stdev -> standard deviations (Bollinger Bands; adapts to each stock)
                     #   atr   -> multiples of the stock's average daily range
  buy_below: 2.0
  sell_above: 1.0
  min_profit_pct: 0.5   # never sell for less than cost + 0.5%
  min_profit_move: 0    # also never sell for less than cost + this many "daily moves" (0 = off)
                        #   daily move = average high-to-low range of the last move_days days
  move_days: 5
  max_adds: 2           # extra buys while falling, only with rebound evidence
  add_step_pct: 3.0
  loss_alert_pct: 8.0   # heads-up when down 8%, 16%, 24%... (information only)
  drop_stop_pct: 0      # SAFETY NET: if a stock it holds falls this % below its highest close
  drop_stop_days: 5     #   of the last drop_stop_days days, no more buys until it's all sold (0 = off)
stocks:
  AAPL: {}
  NVDA: {dollars: 500, band: pct, buy_below: 3, sell_above: 2}
```

## The rules it follows

1. **Buy** when the price is at or under `average - buy_below`, but not if the stock is **failing**. Failing means a sustained downtrend: below its 200-day average, 50-day average under the 200-day and falling, and stuck at its lows.
2. **Sell** when the price is at or over `average + sell_above` **and** at or over what you paid + `min_profit_pct`.
3. **Take a small profit early** if a stock it holds starts failing while it's still above cost.
4. **Buy more** (up to `max_adds`) only if the price is `add_step_pct` under the last buy **and** the data shows a likely rebound:
   - still above its 200-day average (long-term uptrend)
   - oversold (RSI under 35)
   - up on the day
   - no recent one-day crash
   - and the **safety net** hasn't tripped: if `drop_stop_pct` is set and a stock it holds falls that much within `drop_stop_days`, the bot stops buying that stock (and tells you) until it has sold every share it holds. Nothing is sold by the safety net itself; the sell rules are unchanged.
5. **Never sells at a loss by itself.** It only *asks* when **both** are true:
   - the stock is failing with no sign of an upswing
   - the cash is needed: another stock on your list is a buy and there isn't enough money, or cash is below your reserve

   No answer or "Keep holding" means it keeps the shares. If you approve but the price has dropped another 2% before it can sell, it doesn't sell and will ask again later if still needed.
6. It **only ever touches shares it bought**. Anything else in the account is left alone.

## Notifications

- **Phone:** install the free **ntfy** app and subscribe to the topic the bot prints on first start (also in `state\notify.json`).
  - Loss-sale requests arrive with **Approve sale / Keep holding** buttons.
  - The topic name is like a password; don't share it.
- **This computer:** a Windows popup. Clicking it opens the approval page.
- **Email (optional):** add to `.env` (Gmail needs an "app password"):
  ```
  SMTP_HOST=smtp.gmail.com
  SMTP_PORT=587
  SMTP_USER=you@gmail.com
  SMTP_PASSWORD=your-app-password
  NOTIFY_EMAIL_TO=you@gmail.com
  ```

You'll also get messages for every buy and sell, loss heads-ups, and a daily summary.

## Blind backtesting

```
.venv\Scripts\python backtest.py --from 2023-01-03 --to 2026-11-12
.venv\Scripts\python backtest.py --from 2022-01-03 --weeks 26 --symbols AAPL NVDA KO
.venv\Scripts\python backtest.py --from 2022-01-03 --to 2022-12-30 --approve-losses always
```

**How it stays blind:**
- The real bot runs day by day on a pretend clock.
- Each day it gets only *finished* past days for its averages, plus that day's price as of the pretend "now".
- Future days aren't even loaded.
- Holdings carry over from night to night.

**Data sources:**
- Yahoo daily data is free and goes back years.
- `--resolution minute` needs Alpaca keys, or covers just the last ~30 days on Yahoo.

**Your loss-sale answers:** `--approve-losses never|always` stands in for how you'd answer.

**Output:** each run gets its own new folder in `backtests\` with:
- `summary.md`: result vs. buy-and-hold, and what's still held at the end (money waiting to recover)
- `events.csv`: every action with its reason
- `equity.csv`: daily account value
- `bot.log`

## One-time setup

1. Sign up at https://developer.schwab.com with the **same email** as your Schwab login.
2. Create an app with:
   - **Accounts and Trading Production** + **Market Data Production**
   - callback `https://127.0.0.1:8182`
   - order limit 120

   Then wait for **Ready For Use**. This approves your access to Schwab's trading connection; Schwab doesn't review the bot itself.
3. Copy `.env.example` to `.env` and add the App Key + Secret.
4. Install, then log in (repeat the login **every Sunday**; Schwab's login lasts 7 days):
   ```
   .venv\Scripts\python -m pip install -r requirements.txt
   .venv\Scripts\python login.py
   ```
5. Run it: `.venv\Scripts\python bot.py`

## Safety limits (`config.yaml`)

- Max stocks held at once.
- Max $ per stock (including extra buys).
- Max % of the account invested.
- Cash reserve.
- Max buys per day.
- **Pauses on buying only** (it never forces a sale):
  - account down 5% today → no new buys today
  - down 20% from its peak → no new buys until you reset
- 5 orders/minute runaway guard.
- Stale-price check.
- `STOP_TRADING` file = no orders at all.

## Going live

Dry run for a few weeks. Then set `trading.mode: live` and add `SCHWAB_LIVE_CONFIRM=I_UNDERSTAND` to `.env`. Start with small `dollars`.

## Taxes (not advice)

- Sells within a year are short-term gains, taxed as ordinary income.
- Selling at a loss and re-buying the same stock within 30 days is a **wash sale**: that loss is deferred.
- Positions held when the year ends are not taxed until sold.
