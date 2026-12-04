from datetime import datetime, timezone
from types import SimpleNamespace as NS

from dashboard_data import Fill, fills_from_orders, pair_bets, profit_by_period


def t(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


def order(symbol, side, qty, price, when, type="market", cid="", legs=(), limit=None, stop=None):
    return NS(symbol=symbol, side=side, filled_qty=qty, filled_avg_price=price, filled_at=when,
              type=type, client_order_id=cid, legs=list(legs), limit_price=limit, stop_price=stop)


def test_bracket_entry_and_target_leg_make_a_winning_long_bet():
    legs = [
        order("AAPL", "sell", 11, 349.46, t(3, 17), type="limit", limit=349.46),
        order("AAPL", "sell", 0, None, None, type="stop", stop=344.27),
    ]
    entry = order("AAPL", "buy", 11, 346.0, t(3, 15), cid="macross-AAPL-long-x", legs=legs)
    fills = fills_from_orders([entry])
    assert [f.kind for f in fills] == ["entry", "target"]
    (bet,) = pair_bets(fills)
    assert (bet.direction, bet.target, bet.stop) == ("long", 349.46, 344.27)
    assert not bet.is_open and bet.how_closed == "Hit target"
    assert round(bet.realized, 2) == round(11 * 3.46, 2)


def test_short_bet_stopped_out_loses():
    fills = [
        Fill("GOOGL", "sell", 13, 291.08, t(3, 19), "entry"),
        Fill("GOOGL", "buy", 13, 292.54, t(3, 20), "stop"),
    ]
    (bet,) = pair_bets(fills)
    assert bet.direction == "short" and bet.how_closed == "Hit stop"
    assert round(bet.realized, 2) == -18.98


def test_open_bet_stays_open():
    (bet,) = pair_bets([Fill("MSFT", "buy", 8, 480, t(3, 15), "entry")])
    assert bet.is_open and bet.exit_price is None


def test_profit_by_period():
    fills = [
        Fill("A", "buy", 10, 100, t(1, 15), "entry"),   # Tue 1 Dec: +10
        Fill("A", "sell", 10, 101, t(1, 16), "target"),
        Fill("B", "sell", 10, 100, t(4, 15), "entry"),  # Fri 4 Dec: -5
        Fill("B", "buy", 10, 100.5, t(4, 16), "stop"),
    ]
    p = profit_by_period(pair_bets(fills), unrealized=2.0, now=t(4, 18))
    assert p == {"today": -3.0, "week": 7.0, "month": 7.0}
    # Nov 30 is the Monday of that week; a December 1 view of November's bets:
    p = profit_by_period(pair_bets(fills[:2]), 0.0, now=datetime(2027, 1, 4, 18, tzinfo=timezone.utc))
    assert p == {"today": 0.0, "week": 0.0, "month": 0.0}
