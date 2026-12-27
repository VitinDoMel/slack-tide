"""The study behind the parameters: python research/study.py {grid|near|vol|hourly|races|prize} (stdlib, under a minute each).

4h bars give 27 months, split in three equal periods. A configuration is judged by its worst period
and by its neighbours, not by its best number.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
import itertools
import math
import os
import random
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backtest import COINS, COST, RF_DAILY, Market, Params, mppm, quantile, run, summary, targets, weekly_scores  # noqa: E402
from bot.strategy import sized  # noqa: E402

HORIZONS = {"fast": (24, 72, 168), "mid": (24, 72, 168, 336), "slow": (72, 168, 336, 504)}
WARMUP_DAYS = 45
_mkt: dict[str, Market] = {}


def mkt(interval: str) -> Market:
    if interval not in _mkt:
        _mkt[interval] = Market(interval)
    return _mkt[interval]


def folds(days, n=3):
    size = len(days) // n
    return [days[i * size:(i + 1) * size if i < n - 1 else None] for i in range(n)]


def evaluate(job):
    label, interval, params, stop, cost = job
    m = mkt(interval)
    start = WARMUP_DAYS * 24 // m.bar_hours
    days, info = run(m, targets(m, params), params.band, stop, cost, start)
    return label, summary(days), info, [summary(f) for f in folds(days)], days


def show(label, s, info, parts):
    periods = " ".join(format(p["sharpe"], "5.2f") for p in parts)
    print(f"{label:34} sharpe {s['sharpe']:5.2f} [{periods}]  >0 {s['pos']:4.0%}  "
          f"q1 {s['q1']:6.2f} med {s['med']:6.2f} q3 {s['q3']:6.2f} p90 {s['p90']:6.2f} worst {s['worst']:7.2f}  "
          f"vol {s['vol']:.2%} day {s['worst_day']:6.1%} gross {info['gross']:.2f} fees/d {info['fees_day']*1e4:4.1f}bp "
          f"fund/d {info['funding_day']*1e4:4.1f}bp trades/w {info['trades_week']:4.1f} stops {info['stops']}", flush=True)


def pool(jobs):
    with ProcessPoolExecutor(max_workers=max(1, (os.cpu_count() or 2) // 2)) as ex:
        return list(ex.map(evaluate, jobs))


def hold_weights(interval, weights):
    m = mkt(interval)
    start = WARMUP_DAYS * 24 // m.bar_hours
    live = [[w if c else 0.0 for w, c in zip(weights, row)] for row in m.closes]
    days, info = run(m, live, 0.05, 0.0, COST, start)
    return summary(days), info, [summary(f) for f in folds(days)]


def baselines(interval):
    show("hold BTC 1x", *hold_weights(interval, [1.0] + [0.0] * 6))
    show("hold all seven, 1x", *hold_weights(interval, [1 / 7] * 7))
    print(f"{'cash':34} score -0.04, never above 0")


def grid():
    jobs = [(f"{h} xs={x} carry={c} conv={v}", "4h", replace(Params(), horizons=HORIZONS[h], xs_weight=x, carry_weight=c, conviction_ref=v), 0.0, COST)
            for h, x, c, v in itertools.product(HORIZONS, (0.0, 0.3, 0.6), (0.0, 1.0), (0.0, 0.75))]
    res = pool(jobs)
    for label, s, info, parts, _ in sorted(res, key=lambda r: -min(p["sharpe"] for p in r[3])):
        show(label, s, info, parts)
    print("\nmean over every configuration sharing a setting (sharpe: worst period, whole span)")
    for pos in range(4):
        keys: dict[str, list] = {}
        for r in res:
            keys.setdefault(r[0].split()[pos], []).append(r)
        for k, rs in keys.items():
            print(f"  {k:10} {sum(min(p['sharpe'] for p in r[3]) for r in rs)/len(rs):5.2f} {sum(r[1]['sharpe'] for r in rs)/len(rs):5.2f}")
    baselines("4h")


TARGETS = (0.01, 0.015, 0.02, 0.025)


def near():
    """Around the region the grid points to: slow horizons, scaled by conviction."""
    slow = {"72-336": (72, 168, 336), "72-504": (72, 168, 336, 504), "120-480": (120, 240, 480), "168-504": (168, 336, 504)}
    base = replace(Params(), target_vol=0.015, conviction_ref=0.75)
    res = pool([(f"{h} xs={x} carry={c} band={b}", "4h", replace(base, horizons=slow[h], xs_weight=x, carry_weight=c, band=b), 0.04, COST)
                for h, x, c, b in itertools.product(slow, (0.15, 0.3, 0.45, 0.6), (0.0, 0.5, 1.0), (0.05, 0.075, 0.1, 0.15))])
    print(f"{len(res)} configurations; mean over all that share a setting: sharpe worst period, sharpe, median week, share of weeks > 0")
    for pos in range(4):
        keys: dict[str, list] = {}
        for r in res:
            keys.setdefault(r[0].split()[pos], []).append(r)
        for k, rs in keys.items():
            n = len(rs)
            print(f"  {k:12} {sum(min(p['sharpe'] for p in r[3]) for r in rs)/n:5.2f} {sum(r[1]['sharpe'] for r in rs)/n:5.2f} "
                  f"{sum(r[1]['med'] for r in rs)/n:6.2f} {sum(r[1]['pos'] for r in rs)/n:4.0%}")
    sh = sorted(r[1]["sharpe"] for r in res)
    print(f"sharpe over the region: min {sh[0]:.2f} median {sh[len(sh)//2]:.2f} max {sh[-1]:.2f}")


def play(job):
    """Every 7-day race that starts at a 00:00 UTC of the span, each from flat."""
    label, interval, params, stop, cost = job
    m = mkt(interval)
    tgt, per_day = targets(m, params), 24 // m.bar_hours
    first = next(k for k in range(WARMUP_DAYS * per_day, len(m.times)) if m.times[k] % (24 * 3_600_000) == 0)
    out = []
    for k in range(first, len(m.times) - 7 * per_day + 1, per_day):
        days, info = run(m, tgt, params.band, stop, cost, k, k + 7 * per_day, params)
        rets = [r for _, r in days]
        out.append((mppm([0.0] + rets, rf_daily=RF_DAILY), info["fills"], math.prod(1 + r for r in rets) - 1, rets))
    return label, out


def races():
    for interval in ("4h", "1h"):
        jobs = [(f"{interval} target {t:.1%} stop {s:.0%}", interval, sized(Params(), t), s, COST)
                for t in TARGETS for s in (0.0, 0.03, 0.04)]
        with ProcessPoolExecutor(max_workers=max(1, (os.cpu_count() or 2) // 2)) as ex:
            for label, out in ex.map(play, jobs):
                s = [o[0] for o in out]
                n = len(s) // 3
                thirds = " ".join(f"{sum(x > 0 for x in s[i * n:(i + 1) * n]) / n:.0%}" for i in range(3))
                print(f"{label:24} >0 {sum(x > 0 for x in s)/len(s):4.0%} [{thirds}] q1 {quantile(s, .25):6.2f} med {quantile(s, .5):6.2f} "
                      f"q3 {quantile(s, .75):6.2f} p90 {quantile(s, .9):5.2f} worst {min(s):6.2f}  over 1/2/3: "
                      + "/".join(f"{sum(x > v for x in s)/len(s):.0%}" for v in (1, 2, 3))
                      + f"  mean week {sum(o[2] for o in out)/len(out):+.2%}  fills min {min(o[1] for o in out)} med {quantile([o[1] for o in out], .5):.0f}"
                      + f"  under 10 fills {sum(o[1] < 10 for o in out)/len(out):.1%}", flush=True)


def vol():
    base = Params()
    jobs = [(f"target {t:.1%} stop {s:.0%}", "4h", sized(base, t), s, COST) for t in TARGETS for s in (0.0, 0.03, 0.04)]
    jobs += [(f"vol_halflife {v}", "4h", replace(base, vol_halflife=float(v)), 0.04, COST) for v in (36, 72, 144)]
    jobs += [(f"conviction_ref {v}", "4h", replace(base, conviction_ref=v), 0.04, COST) for v in (0.5, 0.75, 1.0)]
    jobs += [("costs x2", "4h", base, 0.04, 2 * COST)]
    for label, s, info, parts, days in pool(jobs):
        show(label, s, info, parts)
        if label.startswith("target"):
            w = weekly_scores(days)
            print("    share of weeks over 1 / 2 / 3 / 4 / 5: " + " ".join(f"{sum(x > k for x in w)/len(w):.0%}" for k in (1, 2, 3, 4, 5)),
                  f"| p95 {quantile(w, .95):.2f}")
    baselines("4h")


def hourly():
    jobs = [(f"1h target {t:.1%}", "1h", sized(Params(), t), 0.04, COST) for t in TARGETS]
    for r in pool(jobs):
        show(*r[:4])
    baselines("1h")


PRIZES = [40, 15, 10] + [2] * 7 + [1.4] * 15


def prize():
    """What each target would have won against a made-up field, week by week over the 27 months.

    The field is an assumption: a quarter idle, 45% trend bots (the grid's configurations at random size), 30%
    one-way bets on a coin or the basket (70% long). It ranks targets; it does not forecast dollars.
    """
    rnd = random.Random(7)
    ours = [play((t, "4h", sized(Params(), t), 0.03, COST))[1] for t in TARGETS]
    trend = pool([(None, "4h", replace(Params(), horizons=HORIZONS[h], xs_weight=x, conviction_ref=v, target_vol=0.015, band=0.05), 0.0, COST)
                  for h, x, v in itertools.product(HORIZONS, (0.0, 0.3, 0.6), (0.0, 0.75))])
    m = mkt("4h")
    start = WARMUP_DAYS * 24 // m.bar_hours
    bets = []
    for i in list(range(len(COINS))) + [None]:
        w = [1 / 7] * 7 if i is None else [float(i == j) for j in range(7)]
        bets.append([r for _, r in run(m, [[a if c else 0.0 for a, c in zip(w, row)] for row in m.closes], 0.05, 0.0, COST, start)[0]])
    trends = [[r for _, r in o[4]] for o in trend]
    weeks = range(0, min(len(ours[0]), len(trends[0]) - 6))
    for n in (100, 250):
        won, first, paid = [0.0] * len(TARGETS), [0] * len(TARGETS), [0] * len(TARGETS)
        for w in weeks:
            field = []
            for _ in range(n - 1):
                kind = rnd.random()
                if kind < 0.25:
                    continue
                src, size = (rnd.choice(trends), rnd.lognormvariate(0, 0.6)) if kind < 0.70 else \
                    (rnd.choice(bets), rnd.uniform(0.1, 1.5) * (1 if rnd.random() < 0.7 else -1))
                field.append(mppm([0.0] + [r * size for r in src[w:w + 7]], rf_daily=RF_DAILY))
            for k, races_ in enumerate(ours):
                score = races_[w][0]
                rank = sum(f > score for f in field)
                if score > 0 and rank < 25:
                    won[k] += PRIZES[rank]
                    paid[k] += 1
                    first[k] += rank == 0
        for t, a, b, c in zip(TARGETS, won, paid, first):
            print(f"field {n}  target {t:.1%}  mean prize ${a/len(weeks):5.2f}  paid {b/len(weeks):4.0%}  first {c/len(weeks):5.1%}")


if __name__ == "__main__":
    {"grid": grid, "near": near, "vol": vol, "hourly": hourly, "races": races, "prize": prize}[sys.argv[1]]()
