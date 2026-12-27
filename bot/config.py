"""Everything the bot can be told, in one place."""
from __future__ import annotations

from bot.strategy import Params, sized

COINS = ["BTC", "ETH", "SOL", "XRP", "HYPE", "NEAR", "ZEC"]
QTY_DECIMALS = {"BTC": 5, "ETH": 4, "SOL": 2, "XRP": 0, "HYPE": 2, "NEAR": 1, "ZEC": 2}
TARGET_VOL = 0.025  # portfolio volatility a day at full conviction: the one dial (see README)
PARAMS = sized(Params(), TARGET_VOL)

RACE_START, RACE_END = "2026-12-26T23:48:00Z", "2027-01-02T23:48:00Z"
RACE_START_TS, RACE_END_TS = 1798328880, 1798933680
ORDER_FRAC = 0.20  # one opening order, as a share of equity (the venue refuses over 0.25)
MIN_NOTIONAL = 500.0  # smaller corrections are not worth an order (closing out is always worth one)
DAY_STOP = 0.03  # flat until the next UTC day once down this much since 00:00 UTC
MAX_GROSS = 2.2  # a plan above this is a bug: nothing is sent
HISTORY_HOURS = 700  # Kraken, the reserve source, serves 720: both sources see the same span
PASS_SEC = 100  # a pass stops starting new rounds after this long


def symbol(coin: str) -> str:
    return f"{coin}-PERP.HYPERLIQUID"
