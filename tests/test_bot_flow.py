"""Flow tests for bot.py using a fake predicted.gg venue and fake market."""

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

import bot
import strategy as S

COMMIT8 = "deadbeef"


def epoch(y, m, d, hh, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc).timestamp()


def flat_series(price=100.0, n=300):
    return [price] * n


def momentum_series(mom, n=300, base=100.0):
    """A series whose last close is base*(1+mom) and whose -97 close is base."""
    assert n >= 300
    return [base] * (n - 96) + [base * (1.0 + mom)] * 96


def strong_market(zec=0.05, hype=0.08, others=0.001):
    series = {}
    for coin in S.COINS:
        if coin == "ZEC":
            series[coin] = momentum_series(zec)
        elif coin == "HYPE":
            series[coin] = momentum_series(hype)
        else:
            series[coin] = momentum_series(others)
    return series


class FakeMarket:
    def __init__(self, series, marks):
        self._series = series
        self._marks = marks

    def series(self):
        return {k: list(v) for k, v in self._series.items()}

    def marks(self):
        return dict(self._marks)


class FakeVenue:
    def __init__(self, equity=100000.0, prices=None, now=0.0, volume_cap=None):
        self.equity = float(equity)
        self.prices = dict(prices or {})
        self.now = now
        self.pos = {}       # symbol -> {"symbol","qty","avg_cost","mark_price"}
        self.oo = {}     # id -> order
        self.orders = []          # every order ever placed
        self.volume_cap = dict(volume_cap or {})
        self._n = 0
        self.instruments = {}

    # --- helpers used by tests -------------------------------------------
    def set_position(self, symbol, qty, avg_cost, mark=None):
        self.pos[symbol] = {
            "symbol": symbol, "qty": f"{float(qty):.2f}",
            "avg_cost": str(avg_cost), "mark_price": str(mark if mark is not None else avg_cost),
            "asset_class": "crypto",
        }

    def _coin(self, symbol):
        return symbol.split("-")[0]

    def _price(self, symbol):
        return float(self.prices[self._coin(symbol)])

    # --- venue API --------------------------------------------------------
    def clock(self):
        return {"time": datetime.fromtimestamp(self.now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}

    def account(self):
        return {"equity": f"{self.equity:.8f}", "cash": f"{self.equity:.8f}",
                "buying_power": f"{self.equity*5:.2f}",
                "domains": [{"domain": "crypto_perp", "buying_power": f"{self.equity*5:.2f}"}]}

    def positions_list(self):
        return [dict(p) for p in self.pos.values()]

    def positions_api(self):
        return self.positions_list()

    # methods matching bot.Venue
    def positions_call(self):
        return self.positions_list()

    def open_orders_api(self):
        return [dict(o) for o in self.oo.values() if o.get("status") in ("accepted", "partially_filled")]

    def order(self, oid):
        for o in self.orders:
            if o.get("id") == oid:
                return dict(o)
        if oid in self.oo:
            return dict(self.oo[oid])
        return {"id": oid, "status": "unknown"}

    def cancel(self, oid):
        for o in self.orders:
            if o.get("id") == oid and o.get("status") in ("accepted", "partially_filled"):
                o["status"] = "cancelled"
        if oid in self.oo and self.oo[oid].get("status") in ("accepted", "partially_filled"):
            self.oo[oid]["status"] = "cancelled"
        return {"ok": True}

    def instrument(self, symbol):
        return self.instruments.get(symbol, {
            "price_increment": "0.0001", "qty_increment": "0.01", "min_qty": "0.01"})

    def place(self, body):
        self._n += 1
        oid = f"ord_{self._n}"
        o = {"id": oid, "client_order_id": body.get("client_order_id"), "symbol": body.get("symbol"),
             "asset_class": body.get("asset_class"), "side": body.get("side"), "type": body.get("type"),
             "status": "accepted", "filled_qty": "0", "avg_fill_price": None,
             "qty": body.get("qty"), "stop_price": body.get("stop_price"), "reason": None}
        sym = body["symbol"]
        price = self._price(sym)
        if body["type"] == "market" and body["side"] == "buy":
            notional = float(body["notional"])
            cap = self.volume_cap.get(sym)
            fill_notional = min(notional, cap) if cap is not None else notional
            qty = fill_notional / price
            pos = self.pos.get(sym)
            if pos:
                old_qty = float(pos["qty"]); old_cost = float(pos["avg_cost"])
                new_qty = old_qty + qty
                pos["avg_cost"] = str((old_qty * old_cost + qty * price) / new_qty)
                pos["qty"] = f"{new_qty:.2f}"
                pos["mark_price"] = str(price)
            else:
                self.set_position(sym, qty, price, price)
            self.equity -= fill_notional * 0.00045
            o["filled_qty"] = f"{qty:.2f}"
            o["avg_fill_price"] = str(price)
            if fill_notional + 1e-9 < notional:
                o["status"] = "cancelled"
                o["reason"] = "volume_cap"
            else:
                o["status"] = "filled"
        elif body["type"] == "market" and body["side"] == "sell":
            pos = self.pos.get(sym)
            if not pos:
                o["status"] = "rejected"
                o["reason"] = "nothing_to_close"
            else:
                qty = float(body.get("qty") or pos["qty"])
                self.equity -= qty * price * 0.00045
                del self.pos[sym]
                o["filled_qty"] = f"{qty:.2f}"
                o["avg_fill_price"] = str(price)
                o["status"] = "filled"
        elif body["type"] == "stop":
            pos = self.pos.get(sym)
            if not pos:
                o["status"] = "rejected"
            else:
                o["status"] = "accepted"
                self.oo[oid] = o
        self.orders.append(o)
        return {"order": dict(o), "receipt": {"order_id": oid}}

    def fills(self, order_id):
        return []

    def window(self, handle, from_iso=None, to_iso=None):
        return {"gates": {"window_fills": 0}, "summary": {}, "complete": False, "splits": []}

    # bot.Venue-compatible method names
    def positions(self):
        return self.positions_list()

    def open_orders_list(self):
        return [dict(o) for o in self.oo.values() if o.get("status") in ("accepted", "partially_filled")]


class BotFlowBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tidewatch-test-")
        self.cfg = {"commit8": COMMIT8, "handle": "tidewatch-crypto", "_state_dir": self.dir}
        self.sleep = lambda s: None

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write_state(self, st):
        base = bot.default_state()
        base.update(st)
        bot.save_state(self.dir, base)

    def venue(self, **kw):
        v = FakeVenue(**kw)
        # adapt wrappers so that bot's Venue-style calls hit the fake
        v.positions = v.positions_api
        v.open_orders = v.open_orders_api
        return v

    def tick(self, venue, market, now, budget=999.0):
        venue.now = now
        return bot.run_tick(venue, self.dir, self.cfg, market, now_epoch=now,
                            budget_s=budget, sleep=self.sleep)


class TestEntryAndStops(BotFlowBase):
    def test_first_tick_opens_position_with_tagged_slices_and_stop(self):
        now = epoch(2026, 12, 31, 19, 0)
        v = self.venue(equity=100000.0, prices={"ZEC": 1000.0, "HYPE": 100.0, "NEAR": 2.0})
        m = FakeMarket(strong_market(zec=0.05, hype=0.001), {"ZEC": 1000.0, "HYPE": 100.0, "NEAR": 2.0})
        res = self.tick(v, m, now)
        self.assertEqual(res["action"], "open")
        st = bot.load_state(self.dir)
        self.assertIsNotNone(st["position"])
        pos = st["position"]
        self.assertEqual(pos["symbol"], "ZEC-PERP.HYPERLIQUID")
        self.assertAlmostEqual(float(pos["qty"]) * 1000.0, 350000.0, delta=25000.0)
        self.assertEqual(st["day"], "2026-12-31")
        self.assertAlmostEqual(st["day_start_equity"], 100000.0)
        self.assertFalse(st["locked"])
        # all opening orders tagged, monotone seq, none over 24% equity
        buys = [o for o in v.orders if o["type"] == "market" and o["side"] == "buy"]
        self.assertGreaterEqual(len(buys), 14)
        seqs = []
        for o in v.orders:
            self.assertTrue(S.is_valid_tag(COMMIT8, o["client_order_id"]), o["client_order_id"])
            seqs.append(int(o["client_order_id"].rsplit(".", 1)[1]))
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))
        # exactly one resting stop at 4.5% below entry, for the whole position
        stops = [o for o in v.orders if o["type"] == "stop" and o["status"] == "accepted"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["symbol"], "ZEC-PERP.HYPERLIQUID")
        self.assertEqual(stops[0]["side"], "sell")
        self.assertEqual(stops[0]["position_effect"] if "position_effect" in stops[0] else "close", "close")
        self.assertEqual(float(stops[0]["stop_price"]), 955.0)
        self.assertEqual(float(stops[0]["qty"]), round(float(pos["qty"]), 2))
        # no alerts on a clean open
        self.assertEqual(res["alerts"], [])

    def test_volume_cap_partial_fills_are_retried_to_target(self):
        now = epoch(2026, 12, 31, 19, 0)
        v = self.venue(equity=100000.0, prices={"ZEC": 1000.0},
                       volume_cap={"ZEC-PERP.HYPERLIQUID": 20000.0})
        m = FakeMarket(strong_market(zec=0.05, hype=0.0), {"ZEC": 1000.0})
        res = self.tick(v, m, now, budget=99999.0)
        self.assertEqual(res["action"], "open")
        st = bot.load_state(self.dir)
        self.assertAlmostEqual(float(st["position"]["qty"]) * 1000.0, 350000.0, delta=21000.0)
        buys = [o for o in v.orders if o["type"] == "market" and o["side"] == "buy"]
        self.assertGreater(len(buys), 15)  # needed retries beyond the 15 planned slices
        self.assertTrue(any(o.get("reason") == "volume_cap" for o in buys))


class TestLocksAndStops(BotFlowBase):
    def test_daily_target_lock_closes_and_stays_flat(self):
        now = epoch(2026, 12, 31, 20, 0)
        v = self.venue(equity=108200.0, prices={"ZEC": 1080.0})
        v.set_position("ZEC-PERP.HYPERLIQUID", 50, 1000.0, 1080.0)
        v.oo["ord_stop"] = {"id": "ord_stop", "symbol": "ZEC-PERP.HYPERLIQUID", "type": "stop",
                                     "side": "sell", "status": "accepted", "qty": "50.00", "stop_price": "955"}
        self.write_state({"day": "2026-12-31", "day_start_equity": 100000.0, "seq": 5,
                          "position": {"symbol": "ZEC-PERP.HYPERLIQUID", "coin": "ZEC", "qty": "50.00",
                                       "entry_price": 1000.0, "high_price": 1080.0}})
        m = FakeMarket(strong_market(zec=0.05, hype=0.0), {"ZEC": 1080.0})
        res = self.tick(v, m, now)
        self.assertEqual(res["action"], "lock_target")
        st = bot.load_state(self.dir)
        self.assertTrue(st["locked"])
        self.assertEqual(st["lock_reason"], "target")
        self.assertIsNone(st["position"])
        self.assertEqual(v.positions_api(), [])
        self.assertEqual(v.open_orders_api(), [])
        self.assertTrue(res["alerts"])
        # next tick on the same day: locked, nothing happens
        n_orders = len(v.orders)
        res2 = self.tick(v, m, now + 1800)
        self.assertEqual(res2["action"], "locked_flat")
        self.assertEqual(len(v.orders), n_orders)

    def test_daily_stop_lock(self):
        now = epoch(2026, 12, 31, 20, 0)
        v = self.venue(equity=95500.0, prices={"ZEC": 960.0})
        v.set_position("ZEC-PERP.HYPERLIQUID", 50, 1000.0, 960.0)
        self.write_state({"day": "2026-12-31", "day_start_equity": 100000.0, "seq": 5,
                          "position": {"symbol": "ZEC-PERP.HYPERLIQUID", "coin": "ZEC", "qty": "50.00",
                                       "entry_price": 1000.0, "high_price": 1000.0}})
        m = FakeMarket(strong_market(zec=0.01, hype=0.0), {"ZEC": 960.0})
        res = self.tick(v, m, now)
        self.assertEqual(res["action"], "lock_stop")
        st = bot.load_state(self.dir)
        self.assertTrue(st["locked"])
        self.assertEqual(st["lock_reason"], "stop")
        self.assertIsNone(st["position"])
        self.assertEqual(v.positions_api(), [])

    def test_hard_stop_out_sets_cooldown(self):
        now = epoch(2026, 12, 31, 20, 0)
        v = self.venue(equity=97500.0, prices={"ZEC": 950.0})
        v.set_position("ZEC-PERP.HYPERLIQUID", 50, 1000.0, 950.0)
        self.write_state({"day": "2026-12-31", "day_start_equity": 100000.0, "seq": 5,
                          "position": {"symbol": "ZEC-PERP.HYPERLIQUID", "coin": "ZEC", "qty": "50.00",
                                       "entry_price": 1000.0, "high_price": 1000.0}})
        m = FakeMarket(strong_market(zec=0.01, hype=0.0), {"ZEC": 950.0})
        res = self.tick(v, m, now)
        self.assertEqual(res["action"], "stop_out")
        st = bot.load_state(self.dir)
        self.assertIsNone(st["position"])
        self.assertFalse(st["locked"])
        self.assertAlmostEqual(st["cooldown_until"], now + 1800.0)
        self.assertEqual(v.positions_api(), [])

    def test_midnight_green_lock(self):
        now = epoch(2026, 12, 31, 23, 45)
        v = self.venue(equity=102000.0, prices={"ZEC": 1040.0})
        v.set_position("ZEC-PERP.HYPERLIQUID", 50, 1000.0, 1040.0)
        self.write_state({"day": "2026-12-31", "day_start_equity": 100000.0, "seq": 5,
                          "position": {"symbol": "ZEC-PERP.HYPERLIQUID", "coin": "ZEC", "qty": "50.00",
                                       "entry_price": 1000.0, "high_price": 1040.0}})
        m = FakeMarket(strong_market(zec=0.03, hype=0.0), {"ZEC": 1040.0})
        res = self.tick(v, m, now)
        self.assertEqual(res["action"], "midnight_lock")
        st = bot.load_state(self.dir)
        self.assertTrue(st["locked"])
        self.assertEqual(st["lock_reason"], "midnight")
        self.assertIsNone(st["position"])

    def test_no_entry_near_midnight(self):
        now = epoch(2026, 12, 31, 23, 55)
        v = self.venue(equity=100000.0, prices={"ZEC": 1000.0})
        m = FakeMarket(strong_market(zec=0.05, hype=0.0), {"ZEC": 1000.0})
        res = self.tick(v, m, now)
        self.assertEqual(res["action"], "flat")
        self.assertEqual(len(v.orders), 0)
        self.assertIsNone(bot.load_state(self.dir)["position"])

    def test_new_day_resets_lock_and_day_start(self):
        now = epoch(2027, 1, 1, 0, 5)
        v = self.venue(equity=108000.0, prices={"ZEC": 1000.0})
        self.write_state({"day": "2026-12-31", "day_start_equity": 100000.0, "locked": True,
                          "lock_reason": "target", "seq": 10})
        m = FakeMarket(strong_market(zec=0.05, hype=0.0), {"ZEC": 1000.0})
        res = self.tick(v, m, now)
        st = bot.load_state(self.dir)
        self.assertEqual(st["day"], "2027-01-01")
        self.assertFalse(st["locked"])
        self.assertAlmostEqual(st["day_start_equity"], 108000.0)
        self.assertEqual(res["action"], "open")
        self.assertIsNotNone(st["position"])
        # target notional based on 108000 equity -> 378000
        self.assertAlmostEqual(float(st["position"]["qty"]) * 1000.0, 378000.0, delta=27000.0)


class TestRotation(BotFlowBase):
    def test_rotates_into_stronger_challenger(self):
        now = epoch(2026, 12, 31, 20, 0)
        v = self.venue(equity=101000.0, prices={"ZEC": 1020.0, "HYPE": 70.0})
        v.set_position("ZEC-PERP.HYPERLIQUID", 50, 1000.0, 1020.0)
        self.write_state({"day": "2026-12-31", "day_start_equity": 100000.0, "seq": 5,
                          "position": {"symbol": "ZEC-PERP.HYPERLIQUID", "coin": "ZEC", "qty": "50.00",
                                       "entry_price": 1000.0, "high_price": 1020.0}})
        series = strong_market(zec=0.03, hype=0.09)
        m = FakeMarket(series, {"ZEC": 1020.0, "HYPE": 70.0})
        res = self.tick(v, m, now)
        self.assertEqual(res["action"], "open")
        st = bot.load_state(self.dir)
        self.assertEqual(st["position"]["symbol"], "HYPE-PERP.HYPERLIQUID")
        self.assertNotIn("ZEC-PERP.HYPERLIQUID", [p["symbol"] for p in v.positions_api()])
        stops = [o for o in v.orders if o["type"] == "stop" and o["status"] == "accepted"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["symbol"], "HYPE-PERP.HYPERLIQUID")
        self.assertAlmostEqual(float(stops[0]["stop_price"]), 70.0 * (1 - 0.045), delta=0.05)


if __name__ == "__main__":
    unittest.main()
