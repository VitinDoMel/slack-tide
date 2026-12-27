"""Public prices, no key: Hyperliquid first, Kraken spot if it does not answer.

Both give closed 1h candles for the same coins. Kraken has no Hyperliquid funding, so a pass on
the reserve source decides without the funding part of the signal.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import time
from urllib.request import Request, urlopen

HOUR = 3_600_000
HYPERLIQUID = "https://api.hyperliquid.xyz/info"
KRAKEN = "https://api.kraken.com/0/public/OHLC?interval=60&pair="


class MarketError(RuntimeError):
    pass


@dataclass
class Snapshot:
    source: str
    times: list[int]  # open time of each closed hour, ms
    closes: list[list[float]]  # [hour][coin]
    funding: list[list[float]]  # [hour][coin], hourly rate
    mids: list[float]  # the latest price

    @property
    def hour(self) -> int:
        """When the last closed candle closed, ms: the hour this decision belongs to."""
        return self.times[-1] + HOUR


def fetch(url: str, payload: dict | None = None, tries: int = 3, sleep=time.sleep):
    last: Exception | None = None
    for attempt in range(tries):
        try:
            data = None if payload is None else json.dumps(payload).encode()
            headers = {"Content-Type": "application/json", "User-Agent": "slack-tide-bot"}
            with urlopen(Request(url, data=data, headers=headers), timeout=10) as resp:
                return json.loads(resp.read())
        except (OSError, ValueError) as exc:  # HTTPError is an OSError
            last = exc
            if attempt + 1 < tries:
                sleep(1.5 * (attempt + 1))
    raise MarketError(f"{url.split('/')[2]}: {last}")


def _align(source: str, closes: list[dict[int, float]], funding: list[dict[int, float]], mids: list[float],
           hours: int, now_ms: int) -> Snapshot:
    times = sorted(set.intersection(*(set(c) for c in closes)))[-hours:]
    if len(times) < hours * 0.95:
        raise MarketError(f"{source}: only {len(times)} common hours of {hours}")
    if times[-1] + HOUR != now_ms // HOUR * HOUR:
        raise MarketError(f"{source}: the last closed hour is missing")
    if min(mids) <= 0:
        raise MarketError(f"{source}: a price is missing")
    return Snapshot(source, times, [[c[t] for c in closes] for t in times],
                    [[f.get(t, 0.0) for f in funding] for t in times], mids)


def from_hyperliquid(coins: list[str], hours: int, now_ms: int, get=fetch) -> Snapshot:
    start = (now_ms // HOUR - hours) * HOUR
    closes, funding = [], []
    for coin in coins:
        rows = get(HYPERLIQUID, {"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": start, "endTime": now_ms}})
        closes.append({r["t"]: float(r["c"]) for r in rows if r["t"] + HOUR <= now_ms})
        # Funding fades out of the signal in days: one page is enough. A rate stamped hh:00 paid the hour before.
        rates = get(HYPERLIQUID, {"type": "fundingHistory", "coin": coin, "startTime": now_ms - 240 * HOUR})
        funding.append({round(r["time"] / HOUR) * HOUR - HOUR: float(r["fundingRate"]) for r in rates})
    raw = get(HYPERLIQUID, {"type": "allMids"})
    return _align("hyperliquid", closes, funding, [float(raw.get(c, 0)) for c in coins], hours, now_ms)


def from_kraken(coins: list[str], hours: int, now_ms: int, get=fetch) -> Snapshot:
    closes, mids = [], []
    for coin in coins:
        doc = get(KRAKEN + ("XBT" if coin == "BTC" else coin) + "USD")
        if doc.get("error"):
            raise MarketError(f"kraken: {doc['error']}")
        rows = next(v for k, v in doc["result"].items() if k != "last")
        closes.append({r[0] * 1000: float(r[4]) for r in rows if r[0] * 1000 + HOUR <= now_ms})
        mids.append(float(rows[-1][4]))
    return _align("kraken", closes, [{} for _ in coins], mids, hours, now_ms)


def snapshot(coins: list[str], hours: int, now_ms: int, log=print) -> Snapshot:
    try:
        return from_hyperliquid(coins, hours, now_ms)
    except (MarketError, KeyError, TypeError, ValueError) as exc:
        log(f"hyperliquid failed, using kraken: {exc}")
    try:
        return from_kraken(coins, hours, now_ms)
    except (KeyError, TypeError, ValueError, StopIteration) as exc:
        raise MarketError(f"kraken: {exc!r}") from None
