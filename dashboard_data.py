"""Data for the dashboard: turns Alpaca orders into bets and profit figures.

Kept free of Streamlit and network code so it can be tested on its own.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

MARKET_TZ = ZoneInfo("America/New_York")
BOT_PREFIX = "macross-"


@dataclass(frozen=True)
class Fill:
    """One filled (or partly filled) order."""

    symbol: str
    side: str  # "buy" or "sell"
    qty: float
    price: float
    time: datetime
    kind: str  # "entry" (opened by the bot), "target", "stop", or "close"
    target: Optional[float] = None  # entry orders only
    stop: Optional[float] = None


@dataclass
class Bet:
    symbol: str
    direction: str  # "long" (bet UP) or "short" (bet DOWN)
    qty: float
    entry_price: float
    opened_at: datetime
    target: Optional[float] = None
    stop: Optional[float] = None
    remaining: float = 0.0
    exit_value: float = 0.0  # sum of exit price x shares
    closed_at: Optional[datetime] = None
    how_closed: Optional[str] = None
    realized: float = 0.0
    exits: list[str] = field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.remaining > 1e-9

    @property
    def exit_price(self) -> Optional[float]:
        closed = self.qty - self.remaining
        return self.exit_value / closed if closed > 1e-9 else None


def _value(x: Any) -> Any:
    return getattr(x, "value", x)


def fills_from_orders(orders: Iterable[Any]) -> list[Fill]:
    """Flatten Alpaca orders (fetched with nested=True) into fills.

    A bracket entry's target is its limit leg and its stop is its stop leg.
    """
    fills: list[Fill] = []
    for parent in orders:
        legs = list(parent.legs or [])
        target = next((float(l.limit_price) for l in legs if _value(l.type) == "limit" and l.limit_price), None)
        stop = next((float(l.stop_price) for l in legs if _value(l.type) == "stop" and l.stop_price), None)
        is_bot_entry = (parent.client_order_id or "").startswith(BOT_PREFIX)
        for o, is_leg in [(parent, False), *((l, True) for l in legs)]:
            qty = float(o.filled_qty or 0)
            if qty <= 0 or o.filled_avg_price is None or o.filled_at is None:
                continue
            if is_leg:
                kind = "target" if _value(o.type) == "limit" else "stop"
            else:
                kind = "entry" if is_bot_entry else "close"
            fills.append(
                Fill(
                    symbol=o.symbol,
                    side=_value(o.side),
                    qty=qty,
                    price=float(o.filled_avg_price),
                    time=o.filled_at,
                    kind=kind,
                    target=target if kind == "entry" else None,
                    stop=stop if kind == "entry" else None,
                )
            )
    return sorted(fills, key=lambda f: f.time)


HOW_CLOSED = {"target": "Hit target", "stop": "Hit stop", "close": "Closed by bot", "entry": "Reversed"}


def pair_bets(fills: Iterable[Fill]) -> list[Bet]:
    """Match fills into bets, first in first out, per stock.

    A fill in the same direction as the open bets (or with none open) opens
    a bet; an opposite fill closes the oldest open bets, and anything left
    over opens a bet the other way.
    """
    bets: list[Bet] = []
    open_by_symbol: dict[str, list[Bet]] = {}
    for f in sorted(fills, key=lambda f: f.time):
        direction = "long" if f.side == "buy" else "short"
        lots = open_by_symbol.setdefault(f.symbol, [])
        left = f.qty
        if lots and lots[0].direction != direction:
            for bet in list(lots):
                take = min(left, bet.remaining)
                sign = 1 if bet.direction == "long" else -1
                bet.realized += sign * (f.price - bet.entry_price) * take
                bet.exit_value += f.price * take
                bet.remaining -= take
                left -= take
                if not bet.is_open:
                    bet.closed_at = f.time
                    bet.how_closed = HOW_CLOSED[f.kind]
                    lots.remove(bet)
                if left <= 1e-9:
                    break
        if left > 1e-9:
            bet = Bet(
                symbol=f.symbol, direction=direction, qty=left, entry_price=f.price,
                opened_at=f.time, target=f.target, stop=f.stop, remaining=left,
            )
            bets.append(bet)
            lots.append(bet)
    return bets


def period_starts(now: datetime) -> dict[str, date]:
    """First New York trading-calendar day of today, this week (Mon) and this month."""
    today = now.astimezone(MARKET_TZ).date()
    return {
        "today": today,
        "week": today - timedelta(days=today.weekday()),
        "month": today.replace(day=1),
    }


def profit_by_period(bets: Iterable[Bet], unrealized: float, now: datetime) -> dict[str, float]:
    """Closed-bet profit in each period, plus open bets' current profit.

    Open bets count in every period, since they are open now.
    """
    starts = period_starts(now)
    out = {name: unrealized for name in starts}
    for bet in bets:
        if bet.is_open or bet.closed_at is None:
            continue
        closed_day = bet.closed_at.astimezone(MARKET_TZ).date()
        for name, start in starts.items():
            if closed_day >= start:
                out[name] += bet.realized
    return out
