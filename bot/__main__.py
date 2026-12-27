"""One pass of the bot: read, decide, trade, check, exit. Nothing is kept on disk.

    python -m bot --once             trade (needs CT_API_KEY and RACE_COMMIT8)
    python -m bot --once --dry-run   the same decision, printed and not sent
    python -m bot --check            can this machine read both price sources? (no key)

Exit code 0: done, or nothing to do. 1: something really failed; the next pass starts afresh.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time

from bot import config as cfg
from bot import market
from bot.plan import Leg, plan
from bot.strategy import Strategy, apply_band, choose_band
from bot.venue import Venue, VenueError, load_key

FINAL = {"filled", "cancelled", "rejected", "expired"}
TAG = re.compile(r"^mf1\.[0-9a-f]{8}\.(\d+)$")
BUSY_SEC = 75  # an order of ours this fresh means another pass is at work


def log(message: str) -> None:
    print(f"[{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}] {message}", flush=True)


def decide(snap: market.Snapshot) -> tuple[list[float], Strategy]:
    strat = Strategy(len(cfg.COINS), cfg.PARAMS)
    for closes, funding in zip(snap.closes, snap.funding):
        strat.update(closes, funding)
    return strat.target(), strat


def next_round(orders: list[dict], hour: int) -> int:
    """The first round number of this hour whose order ids are all unused."""
    used = [int(m[1]) for o in orders if (m := TAG.match(o.get("client_order_id", "")))]
    return max(((n - hour) // 1000 + 1 for n in used if hour <= n < hour + market.HOUR), default=0)


def busy(orders: list[dict], now: float) -> bool:
    for o in orders:
        if TAG.match(o.get("client_order_id", "")):
            at = datetime.fromisoformat(o["accepted_at"][:19] + "+00:00").timestamp()
            if now - at < BUSY_SEC:
                return True
    return False


class Pass:
    """Order numbers are the decision's hour in ms + 1000 x round + place in the round. They only grow, need no
    memory, and two passes that decide the same hour at the same time collide on the id instead of doubling."""

    def __init__(self, venue, commit8: str, hour: int, first_round: int, clock=time.time, sleep=time.sleep) -> None:
        self.venue, self.commit8, self.hour, self.round = venue, commit8, hour, first_round
        self.clock, self.sleep = clock, sleep
        self.place = 0
        self.problems: list[str] = []
        self.capped = False

    def _send(self, leg: Leg) -> str | None:
        coid = f"mf1.{self.commit8}.{self.hour + 1000 * self.round + self.place}"
        self.place += 1
        body = {"client_order_id": coid, "symbol": cfg.symbol(leg.coin), "asset_class": "crypto", "side": leg.side,
                "type": "market", "qty": leg.qty, "time_in_force": "gtc"}
        try:
            self.venue.send(body)
        except VenueError as exc:
            if exc.code == "idempotency_conflict":
                log(f"{coid} was already sent by another pass: left as it is")
                return coid
            if exc.status in (401, 403):
                raise
            if exc.transient:
                # It may stand: only the venue knows. If it cannot say, the pass ends here.
                if self.venue.find(coid):
                    return coid
            self.problems.append(f"{leg.side} {leg.qty} {leg.coin}: {exc.reason}")
            log(f"{coid} {leg.side} {leg.qty} {leg.coin} refused: {exc}")
            return None
        log(f"{coid} {leg.side} {leg.qty} {leg.coin} sent")
        return coid

    def _settle(self, coids: list[str]) -> None:
        for coid in coids:
            order: dict = {}
            for _ in range(15):
                order = self.venue.find(coid) or {}
                if order.get("status") in FINAL:
                    break
                self.sleep(1)
            status, reason = order.get("status", "unknown"), order.get("reason", "")
            log(f"{coid} {status} {reason} filled={order.get('filled_qty')} at {order.get('avg_fill_price')}")
            if reason == "volume_cap":
                self.capped = True
            elif status != "filled":
                self.problems.append(f"{coid}: {status} {reason}".strip())

    def trade(self, want: list[float], prices: list[float], deadline: float) -> bool:
        """Bring the account to `want`. True when it is there."""
        while True:
            self.place, self.capped = 0, False
            legs = plan(self.venue.equity(), self.venue.positions(), want, prices)
            if not legs:
                return True
            if self.clock() >= deadline or self.round > 900:
                log(f"out of time with {len(legs)} orders left for the next pass")
                return False
            self.problems = []
            # Reductions settle first: they free the margin and make a flip two clean orders.
            for part in ([x for x in legs if not x.opens], [x for x in legs if x.opens]):
                self._settle([c for c in map(self._send, part) if c])
            self.round += 1
            if self.capped:  # room under the volume cap comes back after a minute
                if self.clock() + 61 >= deadline:
                    log("volume cap: the rest waits for the next pass")
                    return False
                self.sleep(61)
            elif self.problems:
                self.sleep(5)


def run_once(venue: Venue, commit8: str, dry: bool, now: float, clock=time.time, sleep=time.sleep,
             read_market=market.snapshot) -> int:
    if now >= cfg.RACE_END_TS:
        log("the race is over: nothing to do")
        return 0
    snap = read_market(cfg.COINS, cfg.HISTORY_HOURS, int(now * 1000), log)
    target, strat = decide(snap)
    orders = venue.recent_orders()
    if not dry and busy(orders, now):
        log("another pass is trading: nothing to do")
        return 0

    equity, held = venue.equity(), venue.positions()
    if equity <= 0:
        raise VenueError(0, "no_equity")
    today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    opened, fills = venue.race(cfg.RACE_START, cfg.RACE_END, today)
    day = equity / (opened or equity) - 1
    current = [float(held.get(cfg.symbol(c), "0")) * p / equity for c, p in zip(cfg.COINS, snap.mids)]
    if day <= -cfg.DAY_STOP:
        # Flat equity stays under the line, so the next passes of the day reach the same answer without a memory.
        log(f"day stop: {day:+.2%} since 00:00 UTC, flat until tomorrow")
        want = [0.0] * len(target)
    else:
        band = choose_band(cfg.PARAMS, current, fills, (now - cfg.RACE_START_TS) / 86400)
        want = apply_band(current, target, band)
    log(json.dumps({"source": snap.source, "hour": snap.hour, "equity": round(equity, 2), "day": round(day, 5), "fills": fills,
                    "target_daily_vol": round(strat.sigma, 5),
                    "coins": {c: {"score": round(s, 2), "now": round(a, 3), "target": round(t, 3), "hold": round(w, 3)}
                              for c, s, a, t, w in zip(cfg.COINS, strat.score, current, target, want)}}))
    if sum(map(abs, want)) > max(cfg.MAX_GROSS, sum(map(abs, current)) * 1.001):
        log("the plan is over the gross limit: nothing sent")
        return 1
    if dry:
        for leg in plan(equity, held, want, snap.mids):
            log(f"dry run, not sent: {leg.side} {leg.qty} {leg.coin}{' (reduces)' if not leg.opens else ''}")
        return 0
    work = Pass(venue, commit8, snap.hour, next_round(orders, snap.hour), clock, sleep)
    done = work.trade(want, snap.mids, now + cfg.PASS_SEC)
    if not done and work.problems:
        log("not finished: " + "; ".join(work.problems))
        return 1
    log("done" if done else "partly done")
    return 0


def check() -> int:
    now, good = int(time.time() * 1000), 0
    for name, read in (("hyperliquid", market.from_hyperliquid), ("kraken", market.from_kraken)):
        try:
            snap = read(cfg.COINS, cfg.HISTORY_HOURS, now)
            log(f"{name}: ok, {len(snap.times)} hours, target {[round(w, 2) for w in decide(snap)[0]]}")
            good += 1
        except Exception as exc:
            log(f"{name}: FAILED {exc}")
    return 0 if good else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bot", description="slack-tide: one hourly pass")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="one pass")
    mode.add_argument("--check", action="store_true", help="test the price sources only")
    ap.add_argument("--dry-run", action="store_true", help="decide and print, send nothing")
    args = ap.parse_args(argv)
    if args.check:
        return check()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()[:8]
    try:
        if not args.dry_run and not re.fullmatch(r"[0-9a-f]{8}", commit8):
            raise VenueError(400, "no_commit", "set RACE_COMMIT8 to the submitted commit")
        root = Path(__file__).resolve().parents[1]
        handle = json.loads((root / "PREDICTED.json").read_text(encoding="utf-8"))["handle"]
        return run_once(Venue(load_key(), handle), commit8, args.dry_run, time.time())
    except (VenueError, market.MarketError) as exc:
        log(f"failed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
