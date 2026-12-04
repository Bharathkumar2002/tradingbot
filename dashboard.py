"""Live summary dashboard for the trading bot's Alpaca account.

    pip install -r requirements-dashboard.txt
    streamlit run dashboard.py

Reads the same ALPACA_API_KEY / ALPACA_SECRET_KEY / ALPACA_PAPER as the bot
(from .env, the environment, or Streamlit secrets) and refreshes itself
every 30 seconds. It only reads from Alpaca; it never places orders.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import QueryOrderStatus
from alpaca.trading.requests import GetOrdersRequest, GetPortfolioHistoryRequest
from dotenv import load_dotenv

from dashboard_data import MARKET_TZ, fills_from_orders, pair_bets, period_starts, profit_by_period

REFRESH_SECONDS = 30
MAX_BETS_PER_DAY = 3  # keep in step with max_trades_per_day in config.yaml
TIMEZONES = {"India (IST)": ZoneInfo("Asia/Kolkata"), "New York (ET)": MARKET_TZ}

st.set_page_config(page_title="Trading bot", page_icon="📈", layout="wide")


# --------------------------------------------------------------------------
# Alpaca
# --------------------------------------------------------------------------
@st.cache_resource
def client() -> tuple[TradingClient, bool]:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    try:  # Streamlit secrets, if any were set up
        for name in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "ALPACA_PAPER"):
            if name in st.secrets and not os.getenv(name):
                os.environ[name] = str(st.secrets[name])
    except FileNotFoundError:
        pass
    key, secret = os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY")
    if not key or not secret:
        st.error("Missing Alpaca keys. Put ALPACA_API_KEY and ALPACA_SECRET_KEY in .env.")
        st.stop()
    paper = os.getenv("ALPACA_PAPER", "true").strip().lower() != "false"
    return TradingClient(key, secret, paper=paper), paper


def load(tc: TradingClient) -> dict:
    now = datetime.now(timezone.utc)
    starts = period_starts(now)
    since = min(starts["month"], starts["week"], now.astimezone(MARKET_TZ).date() - timedelta(days=7))
    orders = tc.get_orders(
        GetOrdersRequest(
            status=QueryOrderStatus.ALL, nested=True, limit=500,
            after=datetime.combine(since, datetime.min.time(), MARKET_TZ),
        )
    )
    try:
        history = tc.get_portfolio_history(GetPortfolioHistoryRequest(period="1M", timeframe="1D"))
    except Exception:
        history = None
    return dict(
        now=now, account=tc.get_account(), clock=tc.get_clock(),
        positions=tc.get_all_positions(), orders=orders, history=history,
    )


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------
def money(x: float | None, signed: bool = False) -> str:
    if x is None or pd.isna(x):
        return "—"
    return f"{'+' if signed and x > 0 else ''}{'-' if x < 0 else ''}${abs(x):,.2f}"


def color_pl(v: str) -> str:
    if v.startswith("+"):
        return "color: #1a7f37"
    return "color: #cf222e" if v.startswith("-") else ""


def bet_label(direction: str) -> str:
    return "▲ UP (long)" if direction == "long" else "▼ DOWN (short)"


def show(df: pd.DataFrame, money_cols=(), pl_cols=()) -> None:
    """Table with $ amounts, signed and colored profit, and dashes for missing values."""
    df = df.copy()
    for c in money_cols:
        df[c] = df[c].map(money)
    for c in pl_cols:
        df[c] = df[c].map(lambda v: money(v, signed=True))
    if "Shares" in df:
        df["Shares"] = df["Shares"].map("{:g}".format)
    st.dataframe(df.style.map(color_pl, subset=list(pl_cols)), hide_index=True, use_container_width=True)


# --------------------------------------------------------------------------
# Page
# --------------------------------------------------------------------------
st.title("📈 Trading bot dashboard")
tz_name = st.sidebar.radio("Show times in", list(TIMEZONES), index=0)
TZ = TIMEZONES[tz_name]
st.sidebar.caption(f"Refreshes every {REFRESH_SECONDS} seconds. Read-only: it never places orders.")


def when(dt: datetime | None) -> str:
    return dt.astimezone(TZ).strftime("%a %d %b %H:%M") if dt else "—"


@st.fragment(run_every=REFRESH_SECONDS)
def live() -> None:
    tc, paper = client()
    try:
        d = load(tc)
    except Exception as e:
        st.error(f"Couldn't reach Alpaca: {e}")
        return
    acct, clock, now = d["account"], d["clock"], d["now"]

    status = "🟢 Market open" if clock.is_open else "🔴 Market closed"
    nxt = f"closes {when(clock.next_close)}" if clock.is_open else f"opens {when(clock.next_open)}"
    st.caption(
        f"{'Paper' if paper else '⚠️ LIVE'} account · {status} ({nxt}) · "
        f"updated {now.astimezone(TZ):%H:%M:%S} {tz_name.split()[-1].strip('()')}"
    )

    # Bets and profit -------------------------------------------------------
    bets = pair_bets(fills_from_orders(d["orders"]))
    positions = {p.symbol: p for p in d["positions"]}
    unrealized = sum(float(p.unrealized_pl or 0) for p in positions.values())
    profit = profit_by_period(bets, unrealized, now)
    starts = period_starts(now)
    month_closed = [
        b for b in bets
        if not b.is_open and b.closed_at.astimezone(MARKET_TZ).date() >= starts["month"]
    ]
    wins = sum(b.realized > 0 for b in month_closed)
    bets_today = sum(
        1 for o in d["orders"]
        if (o.client_order_id or "").startswith("macross-")
        and o.created_at.astimezone(MARKET_TZ).date() == starts["today"]
        and getattr(o.status, "value", o.status) not in ("canceled", "rejected", "expired")
    )

    equity, last_equity = float(acct.equity), float(acct.last_equity)
    c = st.columns(3)
    c[0].metric("Balance (account value)", money(equity), money(equity - last_equity, signed=True) + " today")
    c[1].metric("Cash", money(float(acct.cash)))
    c[2].metric("Buying power", money(float(acct.buying_power)))

    c = st.columns(5)
    c[0].metric("Profit today", money(profit["today"], signed=True))
    c[1].metric("Profit this week", money(profit["week"], signed=True))
    c[2].metric("Profit this month", money(profit["month"], signed=True))
    c[3].metric("Wins this month", f"{wins} of {len(month_closed)}" if month_closed else "—")
    c[4].metric("Bets used today", f"{bets_today} of {MAX_BETS_PER_DAY}")
    st.caption("Profit = closed bets in that period + open bets' profit right now. Weeks start Monday, New York time.")

    # Open bets -------------------------------------------------------------
    st.subheader("Open bets")
    open_bets = {b.symbol: b for b in bets if b.is_open}
    rows = []
    for sym, p in positions.items():
        b = open_bets.get(sym)
        now_px = float(p.current_price)
        direction = "short" if getattr(p.side, "value", p.side) == "short" else "long"
        target, stop = (b.target, b.stop) if b else (None, None)
        rows.append({
            "Stock": sym,
            "Bet": bet_label(direction),
            "Shares": abs(float(p.qty)),
            "Opened": when(b.opened_at) if b else "—",
            "Entry": float(p.avg_entry_price),
            "Now": now_px,
            "Target": target,
            "Stop loss": stop,
            "Profit now": float(p.unrealized_pl),
            "If target hit": abs(target - float(p.avg_entry_price)) * abs(float(p.qty)) if target else None,
            "If stop hit": -abs(float(p.avg_entry_price) - stop) * abs(float(p.qty)) if stop else None,
        })
    if rows:
        show(pd.DataFrame(rows), ("Entry", "Now", "Target", "Stop loss"),
             ("Profit now", "If target hit", "If stop hit"))
    else:
        st.info("No open bets right now.")

    # Bets this month -------------------------------------------------------
    st.subheader("Bets this month")
    month_bets = [b for b in bets if b.opened_at.astimezone(MARKET_TZ).date() >= starts["month"] or b.is_open]
    if month_bets:
        df = pd.DataFrame([{
            "Opened": when(b.opened_at),
            "Stock": b.symbol,
            "Bet": bet_label(b.direction),
            "Shares": b.qty,
            "Entry": b.entry_price,
            "Target": b.target,
            "Stop loss": b.stop,
            "Exit": b.exit_price,
            "Closed": when(b.closed_at) if not b.is_open else "open",
            "How it ended": b.how_closed or "Still open",
            "Profit": float(positions[b.symbol].unrealized_pl) if b.is_open and b.symbol in positions else b.realized,
        } for b in sorted(month_bets, key=lambda b: b.opened_at, reverse=True)])
        show(df, ("Entry", "Target", "Stop loss", "Exit"), ("Profit",))
    else:
        st.info("No bets yet this month.")

    # Orders ----------------------------------------------------------------
    st.subheader("Orders (last 7 days)")
    week_ago = now - timedelta(days=7)
    rows = []
    for parent in d["orders"]:
        is_bot = (parent.client_order_id or "").startswith("macross-")
        for o, role in [(parent, "Bet entry" if is_bot else "Close / other"),
                        *((l, "Target" if getattr(l.type, "value", l.type) == "limit" else "Stop loss")
                          for l in (parent.legs or []))]:
            if o.created_at < week_ago:
                continue
            rows.append({
                "Placed": when(o.created_at),
                "Stock": o.symbol,
                "Side": getattr(o.side, "value", o.side).upper(),
                "Shares": float(o.qty or 0),
                "Role": role,
                "Order price": float(o.limit_price or o.stop_price or 0) or None,
                "Filled at": float(o.filled_avg_price) if o.filled_avg_price else None,
                "Status": getattr(o.status, "value", o.status).replace("_", " "),
                "_t": o.created_at,
            })
    if rows:
        df = pd.DataFrame(rows).sort_values("_t", ascending=False).drop(columns="_t")
        show(df, ("Order price", "Filled at"))
    else:
        st.info("No orders in the last 7 days.")

    # Balance chart ---------------------------------------------------------
    h = d["history"]
    if h is not None and h.timestamp:
        st.subheader("Balance, last 30 days")
        df = pd.DataFrame({
            "Day": pd.to_datetime(h.timestamp, unit="s", utc=True).tz_convert(MARKET_TZ).tz_localize(None),
            "Balance": h.equity,
        }).dropna()
        df = df[df["Balance"] > 0]
        if len(df):
            chart = alt.Chart(df).mark_line(point=True).encode(
                x=alt.X("Day:T", title=None, axis=alt.Axis(format="%d %b")),
                y=alt.Y("Balance:Q", title="Account value ($)", scale=alt.Scale(zero=False)),
                tooltip=[alt.Tooltip("Day:T", format="%a %d %b"), alt.Tooltip("Balance:Q", format="$,.2f")],
            )
            st.altair_chart(chart, use_container_width=True)


live()
