"""The strategy: pure functions of past prices and funding, no clock, no network, no disk.

The backtest and the live bot run this same code. Feed `Strategy.on_bar` one closed bar at a
time; it answers target weights (signed notional / equity) known at that bar's close.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math


@dataclass(frozen=True)
class Params:
    horizons: tuple[int, ...] = (72, 168, 336, 504)  # hours
    xs_weight: float = 0.4  # share of the score that is relative strength, the rest is trend
    carry_weight: float = 0.5
    vol_halflife: float = 72.0  # hours, each coin's own volatility
    corr_halflife: float = 240.0  # hours, correlations
    funding_halflife: float = 24.0  # hours
    target_vol: float = 0.015  # portfolio, per day
    gross_cap: float = 2.0
    coin_cap: float = 0.6
    clip: float = 2.0
    conviction_ref: float = 0.75  # below this average |score| the book is scaled down
    band: float = 0.08  # a coin trades only when its weight is off by more than this


def _decay(halflife_hours: float, bar_hours: float) -> float:
    return 0.5 ** (bar_hours / halflife_hours)


class Strategy:
    def __init__(self, n: int, params: Params, bar_hours: int = 1) -> None:
        self.n, self.p, self.bar_hours = n, params, bar_hours
        self.lags = [max(1, round(h / bar_hours)) for h in params.horizons]
        self.keep = max(self.lags) + 1
        self.logs: list[list[float]] = [[] for _ in range(n)]
        self.cov = [[0.0] * n for _ in range(n)]  # slow EWMA, per bar
        self.var = [0.0] * n  # fast EWMA, per bar
        self.count = [0] * n
        self.fund = [0.0] * n  # EWMA of the hourly funding rate
        self.score = [0.0] * n
        self.sigma = 0.0  # ex-ante daily volatility of the last target

    def ready(self, i: int) -> bool:
        return len(self.logs[i]) >= self.keep

    def update(self, closes: list[float | None], funding: list[float]) -> None:
        """Take one closed bar. `funding` is the mean hourly rate paid during it."""
        rets: list[float | None] = []
        for i, close in enumerate(closes):
            if close is None:
                rets.append(None)
                continue
            log = math.log(close)
            hist = self.logs[i]
            rets.append(log - hist[-1] if hist else None)
            hist.append(log)
            if len(hist) > self.keep:
                del hist[0]
        fast, slow = _decay(self.p.vol_halflife, self.bar_hours), _decay(self.p.corr_halflife, self.bar_hours)
        fdec = _decay(self.p.funding_halflife, self.bar_hours)
        for i, ri in enumerate(rets):
            if ri is None:
                continue
            self.count[i] += 1
            a = max(1 - fast, 1 / self.count[i])
            self.var[i] += a * (ri * ri - self.var[i])
            self.fund[i] = fdec * self.fund[i] + (1 - fdec) * funding[i]
            for j in range(i + 1):
                rj = rets[j]
                if rj is not None:
                    b = max(1 - slow, 1 / min(self.count[i], self.count[j]))
                    self.cov[i][j] += b * (ri * rj - self.cov[i][j])

    def _corr(self, i: int, j: int) -> float:
        if i == j:
            return 1.0
        if i < j:
            i, j = j, i
        den = math.sqrt(self.cov[i][i] * self.cov[j][j])
        return 0.0 if den <= 0 else max(-1.0, min(1.0, self.cov[i][j] / den))

    def portfolio_vol(self, w: list[float]) -> float:
        """Ex-ante daily volatility of weights `w`."""
        s = [w[i] * math.sqrt(self.var[i]) for i in range(self.n)]
        total = sum(s[i] * s[j] * self._corr(i, j) for i in range(self.n) for j in range(self.n) if s[i] and s[j])
        return math.sqrt(max(0.0, total) * 24 / self.bar_hours)

    def target(self) -> list[float]:
        p, n = self.p, self.n
        live = [i for i in range(n) if self.ready(i) and self.var[i] > 0]
        out = [0.0] * n
        self.score = [0.0] * n
        self.sigma = 0.0
        if len(live) < 3:
            return out
        trend = dict.fromkeys(live, 0.0)
        strength = dict.fromkeys(live, 0.0)
        for lag in self.lags:
            z = {}
            for i in live:
                raw = (self.logs[i][-1] - self.logs[i][-1 - lag]) / math.sqrt(self.var[i] * lag)
                z[i] = max(-p.clip, min(p.clip, raw))
            mean = sum(z.values()) / len(live)
            for i in live:
                trend[i] += z[i] / len(self.lags)
                strength[i] += (z[i] - mean) / len(self.lags)
        for i in live:
            daily_vol = math.sqrt(self.var[i] * 24 / self.bar_hours)
            # What a long pays in funding a day, in units of 5% of the coin's daily volatility.
            carry = max(-1.0, min(1.0, self.fund[i] * 24 / daily_vol / 0.05))
            self.score[i] = (1 - p.xs_weight) * trend[i] + p.xs_weight * strength[i] - p.carry_weight * carry
            out[i] = self.score[i] / daily_vol
        vol = self.portfolio_vol(out)
        if vol <= 0:
            return [0.0] * n
        conviction = 1.0
        if p.conviction_ref > 0:
            conviction = min(1.0, sum(abs(self.score[i]) for i in live) / len(live) / p.conviction_ref)
        scale = p.target_vol * conviction / vol
        out = [max(-p.coin_cap, min(p.coin_cap, w * scale)) for w in out]
        gross = sum(map(abs, out))
        if gross > p.gross_cap:
            out = [w * p.gross_cap / gross for w in out]
        self.sigma = self.portfolio_vol(out)
        return out


def sized(params: Params, target_vol: float) -> Params:
    """The same strategy at another volatility target: the band scales with the positions."""
    return replace(params, target_vol=target_vol, band=params.band * target_vol / params.target_vol)


ENTRY_BAND = 0.02
FILLS_NEEDED, FILLS_BY_DAY = 10, 5.0  # the race voids an entry with fewer fills; be there with two days to spare


def choose_band(params: Params, current: list[float], fills: int, elapsed_days: float) -> float:
    """Narrow when flat (go straight to the target) or behind the pace of fills the race asks for."""
    behind = fills < FILLS_NEEDED * min(1.0, elapsed_days / FILLS_BY_DAY)
    return ENTRY_BAND if behind or not any(current) else params.band


def apply_band(current: list[float], target: list[float], band: float) -> list[float]:
    """The weights to hold now: a coin moves to its target only when it is off by more than `band`."""
    out = []
    for cur, tgt in zip(current, target):
        flips = cur * tgt < 0 and abs(cur) > band / 2
        out.append(tgt if abs(tgt - cur) > band or flips or (tgt == 0 and cur != 0) else cur)
    return out


def mppm(daily_returns: list[float], gamma: float = 10.0, rf_daily: float = 0.0) -> float:
    """The race score over daily splits; a ruined day scores the floor."""
    total = 0.0
    for r in daily_returns:
        if 1 + r <= 0:
            return -100.0
        total += ((1 + r) / (1 + rf_daily)) ** (1 - gamma)
    return max(-100.0, 365 / (1 - gamma) * math.log(total / len(daily_returns)))
