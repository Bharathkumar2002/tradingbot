"""Intraday moving-average crossover bot for an Alpaca paper account.

Each check downloads recent 5-minute price bars from Alpaca for every stock
on the watchlist and compares the 20-bar and 50-bar moving averages. When
they cross, the bot bets on the new direction: UP (long) on a buy crossover,
DOWN (short) on a sell crossover. Each bet is sized so its stop-loss costs
about a fixed dollar amount, carries a profit target, and is closed shortly
before the market closes. At most a few new bets are made per day in total.

Usage:
    python bot.py --dry-run              # show the current signal, never trade
    python bot.py --market-hours-only    # one check; skip if market is closed
    python bot.py --loop                 # keep checking every bar while open
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time as time_mod
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml
from alpaca.common.exceptions import APIError
from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import (
    OrderClass, OrderSide, OrderStatus, PositionSide, QueryOrderStatus, TimeInForce,
)
from alpaca.trading.requests import (
    GetOrdersRequest, MarketOrderRequest, StopLossRequest, TakeProfitRequest,
)
from dotenv import load_dotenv

from strategy import (
    Direction, Signal, bracket_prices, find_recent_crossover, plan_trade, shares_for_risk,
)

ROOT = Path(__file__).resolve().parent
MARKET_TZ = ZoneInfo("America/New_York")
MARKET_OPEN, MARKET_CLOSE = time(9, 30), time(16, 0)
# Every new bet the bot opens gets an order ID with this prefix, so the day's
# bets can be counted. Orders that close a bet don't count.
ORDER_PREFIX = "macross-"
# Orders that never executed don't count toward the daily limit.
NOT_A_TRADE = {OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}

log = logging.getLogger("tradingbot")


# --------------------------------------------------------------------------
# Config and clients
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Config:
    symbols: tuple[str, ...]
    bar_minutes: int
    short_window: int
    long_window: int
    risk_per_trade: float
    max_trades_per_day: int
    lookback_bars: int
    signal_window_bars: int
    allow_long: bool
    allow_short: bool
    take_profit_pct: float
    stop_loss_pct: float
    exit_before_close_minutes: int


def load_config(path: Path) -> Config:
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    symbols = raw.get("symbols", raw.get("symbol"))
    if isinstance(symbols, str):
        symbols = [symbols]
    try:
        cfg = Config(
            symbols=tuple(dict.fromkeys(str(s).upper().strip() for s in symbols or [])),
            bar_minutes=int(raw.get("bar_minutes", 5)),
            short_window=int(raw["short_window"]),
            long_window=int(raw["long_window"]),
            risk_per_trade=float(raw["risk_per_trade"]),
            max_trades_per_day=int(raw.get("max_trades_per_day", 3)),
            lookback_bars=int(raw.get("lookback_bars", 100)),
            signal_window_bars=int(raw.get("signal_window_bars", 3)),
            allow_long=bool(raw.get("allow_long", True)),
            allow_short=bool(raw.get("allow_short", True)),
            take_profit_pct=float(raw.get("take_profit_pct", 1.0)),
            stop_loss_pct=float(raw.get("stop_loss_pct", 0.5)),
            exit_before_close_minutes=int(raw.get("exit_before_close_minutes", 10)),
        )
    except KeyError as e:
        raise SystemExit(f"config error: missing setting {e} in {path}")

    problems = []
    if not cfg.symbols:
        problems.append("symbols must list at least one stock")
    if not 1 <= cfg.bar_minutes <= 59:
        problems.append("bar_minutes must be between 1 and 59")
    if cfg.short_window < 1:
        problems.append("short_window must be at least 1")
    if cfg.short_window >= cfg.long_window:
        problems.append("short_window must be smaller than long_window")
    if cfg.risk_per_trade <= 0:
        problems.append("risk_per_trade must be more than 0")
    if cfg.max_trades_per_day < 1:
        problems.append("max_trades_per_day must be at least 1")
    if cfg.lookback_bars < cfg.long_window + 1:
        problems.append("lookback_bars must be at least long_window + 1")
    if cfg.signal_window_bars < 1:
        problems.append("signal_window_bars must be at least 1")
    if not (cfg.allow_long or cfg.allow_short):
        problems.append("at least one of allow_long and allow_short must be true")
    if not 0 < cfg.take_profit_pct < 100:
        problems.append("take_profit_pct must be between 0 and 100")
    if not 0 < cfg.stop_loss_pct < 100:
        problems.append("stop_loss_pct must be between 0 and 100")
    if cfg.exit_before_close_minutes < 0:
        problems.append("exit_before_close_minutes can't be negative")
    if problems:
        raise SystemExit("config error: " + "; ".join(problems))
    return cfg


def load_keys(allow_live: bool) -> tuple[str, str, bool]:
    load_dotenv(ROOT / ".env")
    key = os.getenv("ALPACA_API_KEY")
    secret = os.getenv("ALPACA_SECRET_KEY")
    if not key or not secret:
        raise SystemExit(
            "Missing Alpaca keys. Copy .env.example to .env and fill in "
            "ALPACA_API_KEY and ALPACA_SECRET_KEY."
        )
    paper = os.getenv("ALPACA_PAPER", "true").strip().lower() != "false"
    if not paper and not allow_live:
        raise SystemExit(
            "ALPACA_PAPER=false means LIVE trading with real money. "
            "Re-run with --allow-live if you really mean it."
        )
    return key, secret, paper


# --------------------------------------------------------------------------
# Market data
# --------------------------------------------------------------------------
def fetch_closes(cfg: Config, data: StockHistoricalDataClient, symbol: str) -> pd.Series:
    """Closing prices of the latest completed bars during regular hours (ET)."""
    now = datetime.now(timezone.utc)
    request = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame(cfg.bar_minutes, TimeFrameUnit.Minute),
        start=now - timedelta(days=7),  # covers weekends and holidays
        end=now,
        feed=DataFeed.IEX,  # free, real-time feed
    )
    df = data.get_stock_bars(request).df
    if df.empty:
        raise RuntimeError(f"Alpaca returned no price bars for {symbol}")
    if isinstance(df.index, pd.MultiIndex):
        df = df.xs(symbol, level="symbol")

    closes = pd.Series(df["close"].to_numpy(), index=df.index.tz_convert(MARKET_TZ))

    # Regular trading hours only, and only bars that have finished.
    bar_times = closes.index.time
    closes = closes[(bar_times >= MARKET_OPEN) & (bar_times < MARKET_CLOSE)]
    closes = closes[closes.index + timedelta(minutes=cfg.bar_minutes) <= now]

    closes.index = closes.index.tz_localize(None)  # ET wall-clock times
    return closes.tail(cfg.lookback_bars)


def latest_price(data: StockHistoricalDataClient, symbol: str) -> float:
    trades = data.get_stock_latest_trade(
        StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX)
    )
    return float(trades[symbol].price)


# --------------------------------------------------------------------------
# Trading
# --------------------------------------------------------------------------
def current_position(client: TradingClient, symbol: str) -> tuple[Direction | None, int]:
    """("long" or "short" or None, number of shares)."""
    try:
        pos = client.get_open_position(symbol)
    except APIError as e:
        if getattr(e, "status_code", None) == 404:
            return None, 0
        raise
    qty = abs(int(float(pos.qty)))
    if qty == 0:
        return None, 0
    return ("short" if pos.side == PositionSide.SHORT else "long"), qty


def trades_today(client: TradingClient) -> int:
    """Bets this bot opened today (ET), in any stock, that weren't canceled or rejected."""
    midnight = datetime.now(MARKET_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    orders = client.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.ALL, after=midnight, limit=500)
    )
    return sum(
        1
        for o in orders
        if (o.client_order_id or "").startswith(ORDER_PREFIX) and o.status not in NOT_A_TRADE
    )


def close_trade(client: TradingClient, symbol: str, why: str) -> bool:
    """Cancel the open bet's target/stop orders and close it at market.

    Returns True once no position is left.
    """
    direction, qty = current_position(client, symbol)
    if direction is None:
        return True
    # The target and stop orders reserve the shares, so they must go first.
    open_orders = client.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol], nested=True)
    )
    for order in open_orders:
        for o in [order, *(order.legs or [])]:
            try:
                client.cancel_order_by_id(o.id)
            except APIError:
                pass  # already filled or canceled
    for _ in range(10):  # cancels take a moment
        try:
            client.close_position(symbol)
            break
        except APIError as e:
            log.info("Waiting for target/stop orders to cancel (%s)", e)
            time_mod.sleep(1)
    else:
        log.error("Could not close the %s %s trade; will try again next check.", direction, symbol)
        return False
    log.info("Closed %s trade of %d %s: %s", direction.upper(), qty, symbol, why)
    for _ in range(20):  # market orders fill within seconds
        if current_position(client, symbol)[0] is None:
            return True
        time_mod.sleep(1)
    log.warning("Close order for %s sent but not filled yet.", symbol)
    return False


def enter_trade(
    client: TradingClient, data: StockHistoricalDataClient, cfg: Config,
    symbol: str, direction: Direction, signal: Signal, used: int,
) -> bool:
    """Open a bet. Returns True if an order was placed."""
    account = client.get_account()
    if direction == "short" and not account.shorting_enabled:
        log.error("%s: shorting is not enabled on this Alpaca account. Skipping the DOWN bet.", symbol)
        return False

    price = latest_price(data, symbol)
    target, stop = bracket_prices(direction, price, cfg.take_profit_pct, cfg.stop_loss_pct)
    qty = shares_for_risk(price, cfg.stop_loss_pct, cfg.risk_per_trade)
    if qty < 1:
        log.info(
            "%s: one share at %.2f would risk more than $%.0f at a %.2f%% stop. Skipping.",
            symbol, price, cfg.risk_per_trade, cfg.stop_loss_pct,
        )
        return False
    affordable = int(float(account.buying_power) // price)
    if affordable < qty:
        log.warning("%s: only enough buying power for %d of %d shares.", symbol, affordable, qty)
        qty = affordable
        if qty < 1:
            return False

    # One crossover = one bet. The ID is tied to the crossover's bar, so
    # checking the same crossover again can't open a second bet.
    client_order_id = f"{ORDER_PREFIX}{symbol}-{direction}-{signal.bar_time:%Y%m%dT%H%M}"
    request = MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=OrderSide.BUY if direction == "long" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY,
        order_class=OrderClass.BRACKET,
        take_profit=TakeProfitRequest(limit_price=target),
        stop_loss=StopLossRequest(stop_price=stop),
        client_order_id=client_order_id,
    )
    try:
        order = client.submit_order(request)
    except APIError as e:
        if "client_order_id must be unique" in str(e):
            log.info("%s: a bet on this crossover was already made. Skipping.", symbol)
            return False
        raise
    log.info(
        "%s: opened %s bet (%s): %s %d shares at about %.2f (~$%s) | "
        "target %.2f (about +$%.0f), stop %.2f (about -$%.0f) | bet %d of %d today | id=%s status=%s",
        symbol, "UP" if direction == "long" else "DOWN", direction.upper(),
        "bought" if direction == "long" else "sold short", qty, price, f"{qty * price:,.0f}",
        target, abs(target - price) * qty, stop, abs(price - stop) * qty,
        used + 1, cfg.max_trades_per_day, order.id, order.status.value,
    )
    return True


def act_on_signal(
    client: TradingClient, data: StockHistoricalDataClient, cfg: Config,
    symbol: str, signal: Signal, used: int,
) -> bool:
    """Act on one stock's signal. Returns True if a new bet was opened."""
    action = signal.action
    if action is not None and signal.bar_time.date() != datetime.now(MARKET_TZ).date():
        log.info("%s: that crossover was on an earlier day. Ignoring it.", symbol)
        action = None

    position, qty = current_position(client, symbol)
    if position:
        log.info("%s: open trade: %s %d shares", symbol, position.upper(), qty)
    plan = plan_trade(action, position, cfg.allow_long, cfg.allow_short)
    if action is not None or position:
        log.info("%s: %s", symbol, plan.reason)

    if plan.close_current and not close_trade(client, symbol, "signal reversed"):
        return False
    if plan.enter is None:
        return False
    if used >= cfg.max_trades_per_day:
        log.info("%s: daily limit reached (%d of %d bets). Skipping.", symbol, used, cfg.max_trades_per_day)
        return False
    return enter_trade(client, data, cfg, symbol, plan.enter, signal, used)


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------
def run_once(
    cfg: Config, data: StockHistoricalDataClient, client: TradingClient | None,
    closing_at: datetime | None = None,
) -> dict[str, Signal]:
    """Check every stock on the watchlist once."""
    if client is not None and closing_at is not None and datetime.now(timezone.utc) >= (
        closing_at - timedelta(minutes=cfg.exit_before_close_minutes)
    ):
        log.info("Market closes at %s. Closing any open bets; no new ones today.",
                 f"{closing_at.astimezone(MARKET_TZ):%H:%M}")
        for symbol in cfg.symbols:
            try:
                close_trade(client, symbol, "market is about to close")
            except Exception:
                log.exception("%s: could not close the trade.", symbol)
        return {}

    log.info(
        "Checking %d stocks (%d-min bars, %d-bar vs %d-bar average): %s",
        len(cfg.symbols), cfg.bar_minutes, cfg.short_window, cfg.long_window,
        ", ".join(cfg.symbols),
    )
    used = trades_today(client) if client is not None else 0
    signals: dict[str, Signal] = {}
    for symbol in cfg.symbols:
        try:
            closes = fetch_closes(cfg, data, symbol)
            signal = find_recent_crossover(
                closes, cfg.short_window, cfg.long_window, cfg.signal_window_bars
            )
            signals[symbol] = signal
            log.info("%s: %s", symbol, signal.describe())
            if client is not None and act_on_signal(client, data, cfg, symbol, signal, used):
                used += 1
        except Exception:
            log.exception("%s: check failed; will try again next check.", symbol)

    if client is None:
        log.info("Dry run: no orders placed.")
    return signals


def sleep_until(when: datetime) -> None:
    while (remaining := (when - datetime.now(when.tzinfo)).total_seconds()) > 0:
        time_mod.sleep(min(remaining, 600))


def run_forever(cfg: Config, data: StockHistoricalDataClient, client: TradingClient) -> None:
    """Check after every completed bar while the market is open."""
    step = timedelta(minutes=cfg.bar_minutes)
    while True:
        clock = client.get_clock()
        if not clock.is_open:
            # The first bar of the day finishes one bar after the open.
            wake = clock.next_open + step + timedelta(seconds=30)
            log.info("Market closed. Next check at %s", f"{wake.astimezone(MARKET_TZ):%a %Y-%m-%d %H:%M %Z}")
            sleep_until(wake)
            continue
        try:
            run_once(cfg, data, client, clock.next_close)
        except Exception:
            log.exception("Check failed; will try again next bar.")
        # Wake 30 s after the next bar finishes.
        now = datetime.now(timezone.utc)
        seconds_into_bar = (now.minute % cfg.bar_minutes) * 60 + now.second
        sleep_until(now + step - timedelta(seconds=seconds_into_bar) + timedelta(seconds=30))


class EasternFormatter(logging.Formatter):
    """Timestamps log lines in New York time, e.g. 2026-11-16 09:35:30 EST."""

    def formatTime(self, record, datefmt=None):
        return f"{datetime.fromtimestamp(record.created, MARKET_TZ):%Y-%m-%d %H:%M:%S %Z}"


def setup_logging() -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    formatter = EasternFormatter("%(asctime)s %(levelname)s %(message)s")
    handlers = [logging.StreamHandler(sys.stdout), logging.FileHandler(ROOT / "logs" / "bot.log")]
    for h in handlers:
        h.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=handlers)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Intraday moving-average crossover bot for Alpaca.")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="show the signal without trading")
    parser.add_argument("--loop", action="store_true", help="keep running, checking after every bar")
    parser.add_argument(
        "--market-hours-only", action="store_true",
        help="do nothing unless the market is open right now",
    )
    parser.add_argument("--allow-live", action="store_true", help="permit ALPACA_PAPER=false (real money)")
    args = parser.parse_args(argv)
    if args.dry_run and args.loop:
        parser.error("--dry-run and --loop can't be combined")

    setup_logging()
    cfg = load_config(args.config)
    key, secret, paper = load_keys(args.allow_live)
    data = StockHistoricalDataClient(key, secret)

    if args.dry_run:
        run_once(cfg, data, client=None)
        return

    log.info("Connecting to Alpaca (%s account)", "paper" if paper else "LIVE")
    client = TradingClient(key, secret, paper=paper)

    if args.loop:
        run_forever(cfg, data, client)
        return
    clock = client.get_clock()
    if not clock.is_open:
        if args.market_hours_only:
            log.info("Market is closed right now. Nothing to do.")
            return
        run_once(cfg, data, client)
        return
    run_once(cfg, data, client, clock.next_close)


if __name__ == "__main__":
    main()
