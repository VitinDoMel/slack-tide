"""No network, no waiting: python -m unittest discover -s tests -t ."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import io
import math
import random
import unittest
from unittest import mock
from urllib.error import HTTPError

from bot import __main__ as app
from bot import config as cfg
from bot import market
from bot.plan import plan
from bot.strategy import ENTRY_BAND, Params, Strategy, apply_band, choose_band, mppm
from bot.venue import Venue, VenueError

HOUR = market.HOUR
NOW = 1798340000.0  # 2026-12-27T02:53:20Z
PRICES = [50000.0, 1600.0, 60.0, 0.8, 70.0, 2.25, 800.0]
SYM = [cfg.symbol(c) for c in cfg.COINS]


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakeVenue:
    """The parts of predicted.gg the bot relies on: idempotent ids, the 25% cap, fills, reasons."""

    def __init__(self, equity=100_000.0, held=None, day_open=100_000.0, clock=None):
        self.cash, self.held, self.opened = equity, dict(held or {}), day_open
        self.orders: dict[str, dict] = {}
        self.bodies: list[dict] = []
        self.fail: list = []  # errors to raise, or "volume_cap"/"stale_quote", one per send
        self.clock = clock or (lambda: NOW)

    def equity(self):
        return self.cash

    def positions(self):
        return dict(self.held)

    def race(self, start, end, day):
        return self.opened, len(self.bodies)

    def recent_orders(self):
        return list(reversed(self.orders.values()))

    def find(self, coid):
        return self.orders.get(coid)

    def send(self, body):
        event = self.fail.pop(0) if self.fail else None
        if isinstance(event, Exception):
            raise event
        coid = body["client_order_id"]
        if coid in self.orders:
            if self.orders[coid]["body"] != body:
                raise VenueError(409, "idempotency_conflict")
            return self.orders[coid]
        sym, qty = body["symbol"], Decimal(body["qty"]) * (1 if body["side"] == "buy" else -1)
        have = Decimal(self.held.get(sym, "0"))
        if have * qty < 0:
            assert abs(qty) <= abs(have), "a reducing order went past flat"
        else:
            assert abs(float(qty)) * PRICES[SYM.index(sym)] <= 0.25 * self.cash, "size_cap"
        status, reason = "filled", ""
        if event == "volume_cap":
            qty, status, reason = qty / 2, "cancelled", "volume_cap"
        elif event == "stale_quote":
            qty, status, reason = Decimal(0), "rejected", "stale_quote"
        self.held[sym] = str(have + qty)
        if have + qty == 0:
            del self.held[sym]
        self.bodies.append(body)
        self.orders[coid] = {"client_order_id": coid, "status": status, "reason": reason, "body": body,
                             "accepted_at": iso(self.clock()), "filled_qty": str(abs(qty))}
        return self.orders[coid]


def snap(now=NOW, seed=1, drift=0.0):
    rnd = random.Random(seed)
    end = int(now * 1000) // HOUR * HOUR
    price, closes = list(PRICES), []
    for _ in range(cfg.HISTORY_HOURS):
        common = rnd.gauss(0, 0.004)
        price = [p * math.exp(common + rnd.gauss(drift * (1 if i % 2 else -1), 0.004)) for i, p in enumerate(price)]
        closes.append(price)
    closes = [[c * p / last for c, p, last in zip(row, PRICES, closes[-1])] for row in closes]
    times = [end - (cfg.HISTORY_HOURS - k) * HOUR for k in range(cfg.HISTORY_HOURS)]
    return market.Snapshot("fake", times, closes, [[0.0] * 7 for _ in times], list(PRICES))


class Clock:
    def __init__(self, at=NOW):
        self.at = at

    def __call__(self):
        return self.at

    def sleep(self, seconds):
        self.at += seconds


def go(venue, now=NOW, snapshot=None, dry=False, clock=None):
    clock = clock or Clock(now)
    with mock.patch.object(app, "log"):
        return app.run_once(venue, "abcdef12", dry, now, clock, clock.sleep, lambda *_: snapshot or snap(now, drift=0.001))


def weights(venue):
    return [float(venue.held.get(s, "0")) * p / venue.cash for s, p in zip(SYM, PRICES)]


class Sizing(unittest.TestCase):
    def strat(self, params=Params(), bars=600, drift=0.001):
        s = Strategy(7, params)
        for row in snap(drift=drift).closes[-bars:]:
            s.update(row, [0.0] * 7)
        return s

    def test_vol_target_and_caps(self):
        for target in (0.01, 0.025):
            s = self.strat(Params(target_vol=target))
            w = s.target()
            self.assertGreater(sum(map(abs, w)), 0)
            self.assertLessEqual(s.sigma, target * 1.0001)
        w = self.strat(Params(target_vol=0.5)).target()
        self.assertLessEqual(max(map(abs, w)), Params().coin_cap + 1e-9)
        self.assertLessEqual(sum(map(abs, w)), Params().gross_cap + 1e-9)

    def test_follows_trend_both_ways(self):
        w = self.strat(drift=0.002).target()
        self.assertTrue(all(w[i] > 0 for i in (1, 3, 5)))
        self.assertTrue(all(w[i] < 0 for i in (0, 2, 4, 6)))

    def test_funding_leans_against_the_payer(self):
        a, b = Strategy(7, Params()), Strategy(7, Params())
        for row in snap().closes:
            a.update(row, [0.0] * 7)
            b.update(row, [0.0002] + [0.0] * 6)
        a.target(), b.target()
        self.assertLess(b.score[0], a.score[0])

    def test_no_history_no_position(self):
        self.assertEqual(self.strat(bars=50).target(), [0.0] * 7)

    def test_band(self):
        self.assertEqual(apply_band([0.10, 0.10, 0.10, -0.04, 0.0], [0.12, 0.20, 0.0, 0.02, 0.01], 0.05),
                         [0.10, 0.20, 0.0, 0.02, 0.0])

    def test_band_narrows_when_flat_or_short_of_fills(self):
        p, held = Params(), [0.1] * 7
        self.assertEqual(choose_band(p, [0.0] * 7, 50, 3), ENTRY_BAND)
        self.assertEqual(choose_band(p, held, 5, 4), ENTRY_BAND)
        self.assertEqual(choose_band(p, held, 9, 7), ENTRY_BAND)
        self.assertEqual(choose_band(p, held, 10, 7), p.band)

    def test_mppm(self):
        self.assertAlmostEqual(mppm([0.0] * 8), 0.0)
        self.assertEqual(mppm([-1.0, 0.1]), -100.0)
        self.assertAlmostEqual(mppm([0.001] * 7), 365 * math.log(1.001), places=9)


class Orders(unittest.TestCase):
    def test_split_under_the_cap(self):
        legs = plan(100_000, {}, [0.6] + [0.0] * 6, PRICES)
        self.assertEqual(len(legs), 3)
        self.assertTrue(all(float(x.qty) * 50000 <= 20_000 for x in legs))
        self.assertEqual(sum(Decimal(x.qty) for x in legs), Decimal("1.2"))

    def test_flip_closes_exactly_then_opens(self):
        legs = plan(100_000, {SYM[1]: "12.3456"}, [0, -0.1, 0, 0, 0, 0, 0], PRICES)
        self.assertEqual((legs[0].side, legs[0].qty, legs[0].opens), ("sell", "12.3456", False))
        self.assertEqual((legs[1].side, legs[1].qty, legs[1].opens), ("sell", "6.25", True))

    def test_reductions_come_first(self):
        legs = plan(100_000, {SYM[6]: "50"}, [0.1, 0, 0, 0, 0, 0, 0.1], PRICES)
        self.assertEqual([x.opens for x in legs], [False, True])
        self.assertEqual(legs[0].qty, "37.5")

    def test_dust(self):
        self.assertEqual(plan(100_000, {SYM[0]: "0.2"}, [0.101] + [0.0] * 6, PRICES), [])
        self.assertEqual(plan(100_000, {SYM[0]: "0.0001"}, [0.0] * 7, PRICES)[0].qty, "0.0001")
        self.assertEqual(plan(100_000, {SYM[3]: "-1000000"}, [0.0] * 7, PRICES)[0].qty, "1000000")


class OnePass(unittest.TestCase):
    def test_reaches_the_target_with_growing_unique_ids(self):
        v = FakeVenue()
        self.assertEqual(go(v), 0)
        self.assertGreater(len(v.bodies), 3)
        ns = [int(app.TAG.match(b["client_order_id"])[1]) for b in v.bodies]
        self.assertEqual(ns, sorted(set(ns)))
        self.assertEqual(plan(v.cash, v.held, weights(v), PRICES), [])
        later = go(v, NOW + 3600, snap(NOW + 3600, drift=-0.002))
        more = [int(app.TAG.match(b["client_order_id"])[1]) for b in v.bodies]
        self.assertEqual(later, 0)
        self.assertGreater(len(more), len(ns))
        self.assertEqual(more, sorted(set(more)))

    def test_repeating_the_hour_sends_nothing_new(self):
        v = FakeVenue()
        go(v)
        sent = len(v.bodies)
        self.assertEqual(go(v, NOW + 30), 0)  # fresh orders: another pass is at work
        self.assertEqual(go(v, NOW + 300, snap(NOW, drift=0.001)), 0)  # on target already
        self.assertEqual(len(v.bodies), sent)

    def test_two_passes_at_once_collide_instead_of_doubling(self):
        a = FakeVenue()
        go(a)
        b = FakeVenue()
        b.orders = dict(a.orders)  # the other pass won every id; this one had read an empty order list
        b.recent_orders = lambda: []
        first = next(iter(b.orders))
        b.orders[first] = dict(b.orders[first], body={"different": "size"})
        b.held = dict(a.held)
        b.positions = mock.Mock(side_effect=[{}, {}] + [dict(a.held)] * 50)
        self.assertEqual(go(b), 0)
        self.assertEqual(b.bodies, [])

    def test_interrupted_pass_is_finished_by_the_next(self):
        whole, cut = FakeVenue(), FakeVenue()
        go(whole)
        cut.fail = [None, None, VenueError(401, "unauthorized")]
        with self.assertRaises(VenueError):
            go(cut)
        self.assertEqual(go(cut, NOW + 300, snap(NOW, drift=0.001)), 0)
        self.assertEqual(cut.held, whole.held)

    def test_dry_run_sends_nothing(self):
        v = FakeVenue()
        self.assertEqual(go(v, dry=True), 0)
        self.assertEqual(v.bodies, [])

    def test_race_over(self):
        self.assertEqual(go(FakeVenue(), cfg.RACE_END_TS + 1), 0)

    def test_day_stop_flattens_and_stays_flat(self):
        held = {SYM[0]: "0.8", SYM[5]: "-10000"}
        v = FakeVenue(equity=95_900, held=held)
        self.assertEqual(go(v), 0)
        self.assertEqual(v.held, {})
        self.assertEqual(go(v, NOW + 3600), 0)
        self.assertEqual(v.held, {})
        v.opened = v.cash  # the next UTC day
        self.assertEqual(go(v, NOW + 86400), 0)
        self.assertNotEqual(v.held, {})

    def test_small_loss_does_not_stop(self):
        v = FakeVenue(equity=97_500)
        go(v)
        self.assertNotEqual(v.held, {})


class Trouble(unittest.TestCase):
    def test_volume_cap_waits_and_finishes(self):
        whole, v, clock = FakeVenue(), FakeVenue(), Clock()
        go(whole)
        v.fail = ["volume_cap"]
        self.assertEqual(go(v, clock=clock), 0)
        self.assertGreaterEqual(clock.at, NOW + 61)
        for a, b in zip(weights(v), weights(whole)):
            self.assertAlmostEqual(a, b, delta=0.006)

    def test_rejection_is_tried_again(self):
        v = FakeVenue()
        v.fail = ["stale_quote"]
        self.assertEqual(go(v), 0)

    def test_lasting_refusal_is_a_failure(self):
        v = FakeVenue()
        v.fail = [VenueError(422, "order_refused", details={"reason": "buying_power"})] * 1000
        self.assertEqual(go(v), 1)
        self.assertEqual(v.held, {})

    def test_lost_answer_is_looked_up_not_sent_again(self):
        v = FakeVenue()
        real, calls = v.send, []

        def send(body):
            calls.append(body["client_order_id"])
            real(body)
            if len(calls) == 1:
                raise VenueError(0, "no_answer")

        v.send = send
        self.assertEqual(go(v), 0)
        self.assertEqual(len(calls), len(set(calls)))

    def test_client_retries_the_same_body_and_reads_errors(self):
        waits, seen = [], []
        answers = [HTTPError("u", 503, "x", {"Retry-After": "7"}, io.BytesIO(b"not json")),
                   HTTPError("u", 422, "x", {}, io.BytesIO(b'{"code":"order_refused","message":"m","details":{"reason":"size_cap"}}'))]

        def opener(req, timeout):
            seen.append(req.data)
            raise answers.pop(0)

        with mock.patch("bot.venue.urlopen", opener), self.assertRaises(VenueError) as caught:
            Venue("secret-key", "h", sleep=waits.append).send({"a": "1"})
        self.assertEqual((caught.exception.status, caught.exception.reason), (422, "size_cap"))
        self.assertEqual(waits, [7.0])
        self.assertEqual(seen[0], seen[1])
        self.assertNotIn("secret", str(caught.exception))

    def test_main_needs_a_commit_to_trade(self):
        with mock.patch.dict("os.environ", {"RACE_COMMIT8": ""}), mock.patch.object(app, "log"):
            self.assertEqual(app.main(["--once"]), 1)


class Prices(unittest.TestCase):
    def test_open_hour_is_left_out_and_kraken_steps_in(self):
        now = int(NOW * 1000)
        start = now // HOUR * HOUR - 700 * HOUR

        def get(url, payload=None):
            if url == market.HYPERLIQUID:
                raise market.MarketError("blocked")
            rows = [[(start + k * HOUR) // 1000, "1", "1", "1", str(100 + k), "1", "1", 1] for k in range(701)]
            return {"error": [], "result": {"PAIR": rows, "last": 0}}

        with mock.patch.object(market, "from_hyperliquid", side_effect=market.MarketError("blocked")), \
                mock.patch.object(market, "from_kraken", lambda c, h, n, real=market.from_kraken: real(c, h, n, get)):
            s = market.snapshot(cfg.COINS, 700, now, lambda _: None)
        self.assertEqual((s.source, s.hour, s.closes[-1][0], s.mids[0]), ("kraken", now // HOUR * HOUR, 799.0, 800.0))

    def test_stale_candles_are_refused(self):
        closes = [{k * HOUR: 1.0 for k in range(100)}] * 7
        with self.assertRaises(market.MarketError):
            market._align("x", closes, [{}] * 7, [1.0] * 7, 100, 105 * HOUR)


if __name__ == "__main__":
    unittest.main()
