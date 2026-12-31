"""Unit tests for strategy.py (pure rule engine)."""

import unittest

import strategy as S


class TestSignals(unittest.TestCase):
    def test_symbol_helpers(self):
        self.assertEqual(S.symbol_for("ZEC"), "ZEC-PERP.HYPERLIQUID")
        self.assertEqual(S.coin_from_symbol("ZEC-PERP.HYPERLIQUID"), "ZEC")
        self.assertIsNone(S.coin_from_symbol("BTC-USD"))
        self.assertIsNone(S.coin_from_symbol("FOO-PERP.HYPERLIQUID"))
        self.assertEqual(len(S.PERP_SYMBOLS), 11)
        self.assertIn("ZEC-PERP.HYPERLIQUID", S.PERP_SYMBOLS)

    def test_momentum(self):
        closes = [100.0] * 95 + [100.0, 110.0]
        self.assertAlmostEqual(S.momentum(closes, 96), 0.10)
        self.assertIsNone(S.momentum([100.0] * 50, 96))
        self.assertIsNone(S.momentum([], 96))

    def test_trend_ok(self):
        self.assertTrue(S.trend_ok([100.0] * 191 + [101.0], 192))
        self.assertFalse(S.trend_ok([100.0] * 191 + [99.0], 192))
        self.assertFalse(S.trend_ok([100.0] * 10, 192))

    def test_select_candidate_requires_momentum_and_trend(self):
        up = [100.0] * 204 + [105.0] * 96  # +5% over 24h, above 48h SMA
        weak = [100.0] * 300  # 0% over 24h
        downtrend = [120.0] * 204 + [90.0] * 96  # -25% 24h, below 48h SMA
        series = {"ZEC": up, "HYPE": weak, "BTC": downtrend}
        cand = S.select_candidate(series)
        self.assertIsNotNone(cand)
        self.assertEqual(cand["coin"], "ZEC")
        self.assertEqual(cand["symbol"], "ZEC-PERP.HYPERLIQUID")
        self.assertAlmostEqual(cand["momentum"], 0.05)
        self.assertTrue(cand["trend_ok"])

    def test_select_candidate_none_when_nothing_passes(self):
        flat = [100.0] * 200
        self.assertIsNone(S.select_candidate({"BTC": flat, "ETH": flat}))

    def test_rank_coins_sorted_by_momentum(self):
        series = {
            "BTC": [100.0] * 204 + [101.0] * 96,   # +1%
            "ETH": [100.0] * 204 + [103.0] * 96,   # +3%
            "SOL": [100.0] * 204 + [102.0] * 96,   # +2%
        }
        ranked = S.rank_coins(series)
        self.assertEqual([r["coin"] for r in ranked], ["ETH", "SOL", "BTC"])

    def test_rotation_target(self):
        def series_with_moms(m):
            out = {}
            for coin, mom in m.items():
                # price sits at 100 through -97, then at 100*(1+mom) for the last 96 bars
                out[coin] = [100.0] * 204 + [100.0 * (1 + mom)] * 96
            return out
        # held ZEC +5%, challenger HYPE +8% -> rotate (edge 3pp >= 1pp)
        t = S.rotation_target("ZEC", series_with_moms({"ZEC": 0.05, "HYPE": 0.08}))
        self.assertEqual(t["coin"], "HYPE")
        # held ZEC +8%, challenger HYPE +8.5% -> stay (edge 0.5pp < 1pp)
        self.assertIsNone(S.rotation_target("ZEC", series_with_moms({"ZEC": 0.08, "HYPE": 0.085})))
        # held ZEC loses momentum floor -> rotate to any passing candidate
        t = S.rotation_target("ZEC", series_with_moms({"ZEC": 0.005, "HYPE": 0.04}))
        self.assertEqual(t["coin"], "HYPE")
        # held is the best candidate -> no rotation
        self.assertIsNone(S.rotation_target("ZEC", series_with_moms({"ZEC": 0.09, "HYPE": 0.04})))


class TestSizing(unittest.TestCase):
    def test_target_notional_and_leverage_cap(self):
        self.assertAlmostEqual(S.target_notional(100000.0), 350000.0)
        self.assertAlmostEqual(S.target_notional(100000.0, {"leverage": 9.0}), 400000.0)
        self.assertEqual(S.target_notional(-5.0), 0.0)

    def test_plan_slices(self):
        slices = S.plan_slices(350000.0, 100000.0)
        self.assertEqual(len(slices), 15)
        self.assertTrue(all(s <= 24000.0 + 1e-6 for s in slices))
        self.assertAlmostEqual(sum(slices), 350000.0)
        self.assertEqual(slices[-1], 14000.0)
        # capped by max_slices
        many = S.plan_slices(1_000_000.0, 100000.0)
        self.assertEqual(len(many), S.PARAMS["max_slices"])
        self.assertEqual(S.plan_slices(0.0, 100000.0), [])
        self.assertEqual(S.plan_slices(1000.0, 0.0), [])

    def test_floor_qty(self):
        self.assertEqual(S.floor_qty(24000.0, 1000.0, "0.01", "0.01"), "24.00")
        self.assertEqual(S.floor_qty(24000.0, 1016.5, "0.01", "0.01"), "23.61")
        self.assertEqual(S.floor_qty(0.001, 1000.0, "0.01", "0.01"), "0")
        self.assertEqual(S.floor_qty(0.5, 1000.0, "0.1", "0.1"), "0")
        self.assertEqual(S.floor_qty(24000.0, 49000.0, "0.00001", "0.00001"), "0.48979")
        self.assertEqual(S.floor_qty(-1.0, 1000.0, "0.01", "0.01"), "0")

    def test_hl_price_five_significant_figures(self):
        # ZEC ~1018: integer part has 4 digits -> 1 decimal allowed
        self.assertEqual(S.hl_price(1018.37, "0.0001"), "1018.3")
        # 3-digit price -> 2 decimals allowed
        self.assertEqual(S.hl_price(993.4567, "0.0001"), "993.45")
        # whole numbers always pass
        self.assertEqual(S.hl_price(49023.0, "0.1"), "49023")
        # rounding is downward to the increment
        self.assertEqual(S.hl_price(0.734459, "0.000001"), "0.73445")

    def test_hard_stop_price(self):
        self.assertEqual(S.hard_stop_price(1000.0, "0.0001"), "955")
        self.assertLess(float(S.hard_stop_price(1016.5, "0.0001")), 1016.5 * 0.96)


class TestDayLocks(unittest.TestCase):
    def test_day_return_and_thresholds(self):
        self.assertAlmostEqual(S.day_return(108000.0, 100000.0), 0.08)
        self.assertTrue(S.should_lock_target(108000.0, 100000.0))
        self.assertFalse(S.should_lock_target(107999.0, 100000.0))
        self.assertTrue(S.should_stop_day(96000.0, 100000.0))
        self.assertFalse(S.should_stop_day(96001.0, 100000.0))
        self.assertAlmostEqual(S.daily_target_equity(100000.0), 108000.0)
        self.assertAlmostEqual(S.daily_stop_equity(100000.0), 96000.0)

    def test_midnight_lock_and_guard(self):
        # in the last 30 minutes with a green day and a position -> bank it
        self.assertTrue(S.midnight_lock_due(1500.0, 102000.0, 100000.0, True))
        # too early -> not yet
        self.assertFalse(S.midnight_lock_due(2400.0, 102000.0, 100000.0, True))
        # flat -> nothing to lock
        self.assertFalse(S.midnight_lock_due(1500.0, 102000.0, 100000.0, False))
        # day not green enough -> do not bank
        self.assertFalse(S.midnight_lock_due(1500.0, 100500.0, 100000.0, True))
        # entry guard
        self.assertFalse(S.entry_allowed(300.0))
        self.assertTrue(S.entry_allowed(3600.0))
        self.assertFalse(S.entry_allowed(None))


class TestTagsAndScore(unittest.TestCase):
    def test_order_tag_validation(self):
        self.assertEqual(S.order_tag("a8ff0a85", 1), "mf1.a8ff0a85.1")
        self.assertEqual(S.order_tag("A8FF0A85", 42), "mf1.a8ff0a85.42")
        with self.assertRaises(ValueError):
            S.order_tag("xyz", 1)
        with self.assertRaises(ValueError):
            S.order_tag("a8ff0a85", 0)
        self.assertTrue(S.is_valid_tag("a8ff0a85", "mf1.a8ff0a85.17"))
        self.assertFalse(S.is_valid_tag("a8ff0a85", "mf1.deadbeef.17"))

    def test_mppm(self):
        # eight flat splits -> exactly zero
        self.assertAlmostEqual(S.mppm_gamma10([0.0] * 8), 0.0, places=9)
        # one +10% day in 8 is positive
        self.assertGreater(S.mppm_gamma10([0.10] + [0.0] * 7), 0.0)
        # a -10% day hurts more than a +10% day helps (gamma=10 asymmetry)
        pos = S.mppm_gamma10([0.10] + [0.0] * 7)
        neg = S.mppm_gamma10([-0.10] + [0.0] * 7)
        self.assertLess(neg, -pos)
        # ruin floor
        self.assertEqual(S.mppm_gamma10([-1.0] + [0.0] * 7), -100.0)
        self.assertAlmostEqual(S.compound_return([0.1, -0.1]), -0.01)


if __name__ == "__main__":
    unittest.main()
