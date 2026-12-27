"""Backtest engine: the live strategy on real Hyperliquid bars, funding and fees.

No look-ahead: a decision uses bars closed at time t, trades at the next bar's open, and pays the
taker fee plus a spread allowance on every dollar traded. Funding is the rate each hour really had.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.strategy import Params, Strategy, apply_band, choose_band, mppm  # noqa: E402

COINS = ["BTC", "ETH", "SOL", "XRP", "HYPE", "NEAR", "ZEC"]
DATA = Path(__file__).resolve().parent / "data"
HOUR = 3_600_000
DAY = 24 * HOUR
COST = 0.00045 + 0.00015  # taker fee + spread and depth allowance
RF_DAILY = 0.0355 / 365  # what the venue charges in its own splits


class Market:
    def __init__(self, interval: str) -> None:
        self.bar_hours = {"1h": 1, "4h": 4}[interval]
        step = self.bar_hours * HOUR
        bars, fund = [], []
        for coin in COINS:
            bars.append({r[0]: r for r in json.loads((DATA / f"{coin}_{interval}.json").read_text())})
            acc: dict[int, float] = {}
            # A rate stamped hh:00 pays for the hour that just ended.
            for t, rate in json.loads((DATA / f"{coin}_funding.json").read_text()):
                bar = (round(t / HOUR) * HOUR - 1) // step * step
                acc[bar] = acc.get(bar, 0.0) + rate
            fund.append(acc)
        self.times = sorted(set().union(*bars))
        self.opens = [[b[t][1] if t in b else None for b in bars] for t in self.times]
        self.closes = [[b[t][4] if t in b else None for b in bars] for t in self.times]
        self.funding = [[f.get(t, 0.0) for f in fund] for t in self.times]  # summed over the bar


def targets(mkt: Market, params: Params) -> list[list[float]]:
    """Target weights known at each bar's close."""
    strat = Strategy(len(COINS), params, mkt.bar_hours)
    out = []
    for closes, funding in zip(mkt.closes, mkt.funding):
        strat.update(closes, [f / mkt.bar_hours for f in funding])
        out.append(strat.target())
    return out


def run(mkt: Market, tgt: list[list[float]], band: float, day_stop: float = 0.0, cost: float = COST,
        start: int = 0, end: int | None = None, race: Params | None = None) -> tuple[list[tuple[int, float]], dict]:
    """Daily returns (UTC day, return) and totals. Weights drift with prices between trades.

    `race` plays bars start..end as the live bot would: from flat, with its entry and minimum-fills rules."""
    n = len(COINS)
    equity, day_open = 1.0, 1.0
    hold = [0.0] * n  # signed dollars per unit of starting equity
    days: list[tuple[int, float]] = []
    turnover = fees = paid = gross_sum = 0.0
    stops = trades = 0
    stopped = False
    first = max(start, 1)
    end = len(mkt.times) if end is None else end
    fills = 0
    for k in range(first, end):
        t = mkt.times[k]
        if t % DAY == 0 or k == first:
            if k > first:
                days.append((mkt.times[k - 1] // DAY, equity / day_open - 1))
            day_open, stopped = equity, False
        # Trade at this bar's open on what was known at the previous close.
        opens, prev = mkt.opens[k], mkt.closes[k - 1]
        for i in range(n):
            if hold[i] and opens[i] and prev[i]:
                move = hold[i] * (opens[i] / prev[i] - 1)
                hold[i] += move
                equity += move
        want = [0.0] * n if stopped else tgt[k - 1]
        cur = [h / equity for h in hold]
        if race:
            band = choose_band(race, cur, fills, (k - first) * mkt.bar_hours / 24)
        new = apply_band(cur, want, band)
        for i in range(n):
            if new[i] != cur[i] and opens[i]:
                size = abs(new[i] - cur[i]) * equity
                turnover += size / equity
                fees += size * cost / equity
                trades += 1
                fills += math.ceil(abs(new[i] - cur[i]) / 0.2)
                hold[i] = new[i] * equity
                equity -= size * cost
        for i in range(n):
            if hold[i] and opens[i]:
                move = hold[i] * (mkt.closes[k][i] / opens[i] - 1)
                fund = hold[i] * mkt.funding[k][i]
                hold[i] += move
                equity += move - fund
                paid += fund / equity
        gross_sum += sum(map(abs, hold)) / equity
        if day_stop and equity / day_open - 1 <= -day_stop and not stopped:
            stopped, stops = True, stops + 1
    days.append((mkt.times[end - 1] // DAY, equity / day_open - 1))
    span = max(1, len(days))
    return days, {"turnover_day": turnover / span, "fees_day": fees / span, "funding_day": paid / span,
                  "gross": gross_sum / max(1, end - first), "fills": fills, "stops": stops, "trades_week": trades / span * 7}


def weekly_scores(days: list[tuple[int, float]], step: int = 1) -> list[float]:
    """Race score of every 7-day window starting each `step` days, with the race's eighth, near-empty split."""
    rets = [r for _, r in days]
    return [mppm([0.0] + rets[i:i + 7], rf_daily=RF_DAILY) for i in range(0, len(rets) - 6, step)]


def quantile(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    pos = (len(xs) - 1) * q
    lo = int(pos)
    return xs[lo] + (xs[min(lo + 1, len(xs) - 1)] - xs[lo]) * (pos - lo)


def summary(days: list[tuple[int, float]]) -> dict:
    s = weekly_scores(days)
    rets = [r for _, r in days]
    mean = sum(rets) / len(rets)
    sd = (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5
    return {"pos": sum(x > 0 for x in s) / len(s), "q1": quantile(s, 0.25), "med": quantile(s, 0.5),
            "q3": quantile(s, 0.75), "p90": quantile(s, 0.9), "worst": min(s), "mean": sum(s) / len(s),
            "sharpe": mean / sd * 365 ** 0.5 if sd else 0.0, "vol": sd, "worst_day": min(rets), "n": len(s)}
