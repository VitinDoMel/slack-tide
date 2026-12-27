"""Download public Hyperliquid history into research/data (stdlib only, no key).

    python research/fetch.py candles     # 1h (about 208 days) and 4h (about 833 days)
    python research/fetch.py funding     # hourly funding over the 4h span, resumable

The public endpoint allows a fixed weight per minute and address, so funding is paced and
saved page by page: run it again and it carries on where it stopped.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

COINS = ["BTC", "ETH", "SOL", "XRP", "HYPE", "NEAR", "ZEC"]
DATA = Path(__file__).resolve().parent / "data"
HOUR = 3_600_000


def info(payload: dict) -> list:
    body = json.dumps(payload).encode()
    for attempt in range(8):
        try:
            req = Request("https://api.hyperliquid.xyz/info", data=body, headers={"Content-Type": "application/json"})
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except HTTPError as exc:
            if exc.code != 429:
                raise
        except OSError:
            pass
        time.sleep(3 * (attempt + 1))
    raise RuntimeError("Hyperliquid did not answer")


def candles() -> None:
    now = int(time.time() * 1000)
    for interval, hours in (("1h", 1), ("4h", 4)):
        for coin in COINS:
            start = now - 5000 * hours * HOUR
            rows = info({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval, "startTime": start, "endTime": now}})
            rows = [[r["t"], float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]), float(r["v"])] for r in rows if r["T"] < now]
            (DATA / f"{coin}_{interval}.json").write_text(json.dumps(rows))
            print(interval, coin, len(rows), time.strftime("%Y-%m-%d", time.gmtime(rows[0][0] / 1000)), flush=True)


def funding() -> None:
    now = int(time.time() * 1000)
    for coin in COINS:
        path = DATA / f"{coin}_funding.json"
        rows = json.loads(path.read_text()) if path.exists() else []
        first = json.loads((DATA / f"{coin}_4h.json").read_text())[0][0]
        start = rows[-1][0] + 1 if rows else first
        while start < now:
            page = info({"type": "fundingHistory", "coin": coin, "startTime": start})
            if not page:
                break
            rows += [[r["time"], float(r["fundingRate"])] for r in page]
            path.write_text(json.dumps(rows))
            start = rows[-1][0] + 1
            time.sleep(1.5)
            if len(page) < 500:
                break
        print("funding", coin, len(rows), flush=True)


if __name__ == "__main__":
    DATA.mkdir(exist_ok=True)
    {"candles": candles, "funding": funding}[sys.argv[1]]()
