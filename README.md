# Intraday moving-average crossover trading bot

Watches a **watchlist of 7 big stocks** (AAPL, MSFT, NVDA, AMZN, GOOGL,
META, TSLA) all day on an **Alpaca paper account** and bets on the direction
of each one's price using a moving-average crossover of **5-minute price
bars**:

- **Bet UP (long)** when a stock's 20-bar average (last 100 minutes) crosses
  **above** its 50-bar average (last ~4 hours): buy shares now, sell later.
- **Bet DOWN (short)** when the 20-bar average crosses **below** the 50-bar
  average: sell borrowed shares now, buy them back later.
- **About $20 at risk per bet.** The bot buys as many shares as it takes for
  the stop-loss to cost about $20 (e.g. 11 AAPL shares at $346).
- **Every bet has a target and a stop-loss:** +1% / −0.5% from the entry
  price, i.e. about **+$40 / −$20**. Whichever is hit first closes it.
- **Opposite crossover:** the open bet is closed and a bet the other way is
  opened.
- **Nothing held overnight:** any open bet is closed 10 minutes before the
  market closes.
- **At most 3 new bets a day, across all stocks.** Closing a bet doesn't
  count. Worst case is about −$60 a day.

A bet wins only if the price moves its way. A long bet loses when the price
falls, and a short bet loses when it rises. The stop-loss caps that loss.

A crossover needs two consecutive bars. On one bar the short average is on
one side of the long average, and on the next bar it's on the other side.

Prices come from Alpaca's free real-time IEX feed, using the same keys as
trading.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env      # then put your Alpaca paper keys in .env
```

`.env` is gitignored, so your keys stay on your machine.

## Settings: `config.yaml`

| Setting | Default | Meaning |
|---|---|---|
| `symbols` | 7 big stocks | Stocks to watch |
| `bar_minutes` | `5` | Size of each price bar |
| `short_window` | `20` | Fast moving average, in bars |
| `long_window` | `50` | Slow moving average, in bars |
| `risk_per_trade` | `20` | Dollars lost if a bet hits its stop; sets the number of shares |
| `allow_long` | `true` | Allow bets that the price goes UP |
| `allow_short` | `true` | Allow bets that the price goes DOWN |
| `take_profit_pct` | `1.0` | Close a bet in profit after this % move its way |
| `stop_loss_pct` | `0.5` | Close a bet at a loss after this % move against it |
| `exit_before_close_minutes` | `10` | Close open bets and stop new ones this long before the close |
| `max_trades_per_day` | `3` | Most new bets per day, all stocks together |
| `lookback_bars` | `100` | Bars of history downloaded each check |
| `signal_window_bars` | `3` | Act on a crossover from up to this many bars ago |

## Automatic monitoring (GitHub Actions + cron-job.org)

`.github/workflows/market-monitor.yml` runs one check on GitHub's servers.
Your computer and Claude don't need to be on. Outside market hours and on
holidays each check just stops.

GitHub's built-in schedule is not reliable enough for this. In practice it
ran about once a day, usually hours late and after the close. So a free
outside scheduler, [cron-job.org](https://cron-job.org), starts the workflow
every 5 minutes instead. GitHub's schedule is kept only as a backup.

### One-time setup

**1. Alpaca keys.** GitHub → this repo → **Settings** → **Secrets and
variables** → **Actions** → **New repository secret**: `ALPACA_API_KEY` and
`ALPACA_SECRET_KEY`.

**2. A GitHub token that can start the workflow.** GitHub → your profile
picture → **Settings** → **Developer settings** → **Personal access tokens** →
**Fine-grained tokens** → **Generate new token**:
- **Repository access:** Only select repositories → `tradingbot`
- **Permissions → Repository permissions → Actions:** Read and write
- **Expiration:** up to 1 year (set a reminder to renew it)

Copy the token (starts with `github_pat_`). It can only start and view
workflow runs in this repo; it can't read your code changes or your secrets.

**3. The cron-job.org job.** Sign up at cron-job.org → **Create cronjob**:

| Field | Value |
|---|---|
| URL | `https://api.github.com/repos/bharathkumar2002/tradingbot/actions/workflows/market-monitor.yml/dispatches` |
| Schedule | Custom: minutes `*/5`, hours `9-16`, days of week Mon–Fri |
| Time zone | `America/New_York` |
| **Advanced** → Request method | `POST` |
| Advanced → Headers | `Authorization: Bearer <your token>`<br>`Accept: application/vnd.github+json`<br>`X-GitHub-Api-Version: 2022-11-28` |
| Advanced → Request body | `{"ref": "claude/festive-carson-k6uyki"}` (the repo's default branch) |

Use **Test run** on the job page. A working setup returns HTTP **204**, and a
new "Market monitor" run appears under the Actions tab within seconds.
HTTP 401 means the token is wrong; 403 means it lacks Actions write access;
404 means the URL or token's repository access is wrong; 422 means the
`ref` branch name is wrong.

Hours 9–16 New York time cover 9:30 AM–4:00 PM; checks before the open and
after the close stop right away and aren't saved to the log.

### Checking results

- **`bot-logs` branch → `logs/`:** one file per trading day with every check
  made during market hours, every bet opened or closed, and any errors. A healthy day
  has a check about every 5 minutes from 9:35 to 4:00.
- **Actions tab → Market monitor:** each run's page shows that check's log.
- **cron-job.org → job history:** shows whether each trigger got HTTP 204.
- **Run a check now:** Actions → Market monitor → **Run workflow**.

Each run takes under a minute. The bot acts on any crossover from the last
3 bars (15 minutes), so a slightly late check still catches it, and each
crossover can only ever produce one order.

## Dashboard

A live summary of the account in your browser: balance, cash and buying
power; profit today, this week and this month; open bets with their target
and stop-loss; every bet this month and how it ended (hit target, hit stop,
or closed by the bot); the last 7 days of orders; and a 30-day balance chart.
It reads straight from Alpaca, so it also shows targets and stops that fill
between the bot's checks, and it refreshes itself every 30 seconds. It only
reads; it never places orders.

Run it on your own computer, in this folder, with your keys in `.env`
(see Setup):

```bash
pip install -r requirements-dashboard.txt
streamlit run dashboard.py
```

It opens at http://localhost:8501. Times can be shown in India (IST) or
New York time from the sidebar.

## Running it yourself

```bash
python bot.py --dry-run             # show the current signal; never trades
python bot.py --market-hours-only   # one check; does nothing if market closed
python bot.py --loop                # check after every bar, all day, every day
```

Everything is logged to the screen and to `logs/bot.log`, timestamped in
New York time.

## How it behaves

- **Only finished bars count.** The bar that's still forming is ignored, and
  so is a crossover from an earlier day.
- **Market orders with a target and stop attached** (an Alpaca *bracket
  order*). The entry fills within seconds. The target (a limit order) and the
  stop (a stop order) then wait at Alpaca, so they work between checks too.
- **Sizing.** Shares = `risk_per_trade` ÷ (price × `stop_loss_pct`),
  rounded down. A stop is a market order once triggered, so a fast move can
  cost a little more than $20.
- **One bet per stock at a time** (up to 3 open at once across stocks). A
  signal in the same direction as that stock's open bet is ignored. A signal in the opposite direction closes it (canceling its target
  and stop first) and opens the new one.
- **End of day.** From 10 minutes before the close (3:50 PM New York time on
  normal days, earlier on half days) the bot closes any open bet and opens no
  new ones. Note this closes the bot's whole position in each watchlist
  stock, so don't hold those stocks by hand in this account. If you remove
  a stock from the watchlist while it has an open bet, close it by hand.
- **Daily limit.** The bot counts the bets it opened today in any stock (order IDs
  starting with `macross-`, excluding canceled or rejected ones). Once it
  reaches `max_trades_per_day`, it logs the signal and skips it. Closing a bet
  is always allowed.
- **No duplicate bets.** Each bet's order ID is tied to the bar where the
  crossover happened, so one crossover can open at most one bet, even after a
  stop-loss closes it.
- **Short bets** need shorting enabled on the Alpaca account. Paper accounts
  have it on by default.
- **Paper trading only by default.** `ALPACA_PAPER=false` (real money) is
  refused unless you also pass `--allow-live`.

## Tests

```bash
pytest
```
