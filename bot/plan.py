"""From target weights to orders: pure arithmetic."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from bot.config import COINS, MIN_NOTIONAL, ORDER_FRAC, QTY_DECIMALS, symbol


@dataclass(frozen=True)
class Leg:
    coin: str
    side: str
    qty: str
    opens: bool


def _text(qty: Decimal) -> str:
    return format(qty.normalize(), "f")


def plan(equity: float, held: dict[str, str], want: list[float], prices: list[float]) -> list[Leg]:
    """Orders that take `held` (symbol -> signed qty) to `want` (signed notional / equity).

    Everything that reduces comes first and frees margin. A flip is a full close, then an opening.
    No opening order is over ORDER_FRAC of equity.
    """
    reduce, opening = [], []
    for coin, weight, price in zip(COINS, want, prices):
        have = Decimal(held.get(symbol(coin), "0"))
        step = Decimal(1).scaleb(-QTY_DECIMALS[coin])
        goal = (Decimal(repr(weight * equity / price)) / step).to_integral_value(ROUND_DOWN) * step
        if weight == 0 and have:
            reduce.append(Leg(coin, "sell" if have > 0 else "buy", _text(abs(have)), False))
            continue
        if abs(goal - have) * Decimal(repr(price)) < Decimal(repr(MIN_NOTIONAL)):
            continue
        if have and have * goal <= 0:  # flip: close exactly what is held
            reduce.append(Leg(coin, "sell" if have > 0 else "buy", _text(abs(have)), False))
            have = Decimal(0)
            if not goal:
                continue
        diff = goal - have
        side = "buy" if diff > 0 else "sell"
        if have and have * diff < 0:
            reduce.append(Leg(coin, side, _text(abs(diff)), False))
            continue
        most = (Decimal(repr(ORDER_FRAC * equity / price)) / step).to_integral_value(ROUND_DOWN) * step
        left = abs(diff)
        while left > 0 and most > 0:
            part = min(left, most)
            opening.append(Leg(coin, side, _text(part), True))
            left -= part
    return reduce + opening
