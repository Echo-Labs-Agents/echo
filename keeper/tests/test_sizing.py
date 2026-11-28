import unittest

from keeper.sizing import (
    Book,
    Caps,
    daily_stop_hit,
    plan_orders,
    round_size,
    settle_args_from_hype,
    settleable_profit,
    target_positions,
    withdraw_for_profit,
)

BALANCED = Caps(max_leverage=5, max_position_bps=1_000, daily_stop_bps=600)
DEGEN = Caps(max_leverage=10, max_position_bps=2_000, daily_stop_bps=1_200)


class TargetTests(unittest.TestCase):
    def test_mirrors_leader_exposure_under_cap(self):
        # leader: $100k equity, 0.2 ETH-equivalent... use $3k ETH, 10 ETH long = $30k = 0.3x
        leader = Book(100_000, {"ETH": 10})
        t = target_positions(1_000, [leader], {"ETH": 3_000}, BALANCED)
        # 0.3x of $1,000 = $300 notional = 0.1 ETH; per-coin cap is $500
        self.assertAlmostEqual(t["ETH"], 0.1)

    def test_per_coin_cap_binds(self):
        leader = Book(10_000, {"BTC": 0.5})  # $50k on $10k = 5x
        t = target_positions(1_000, [leader], {"BTC": 100_000}, BALANCED)
        # cap: 1000 * 10% * 5 = $500 -> 0.005 BTC
        self.assertAlmostEqual(t["BTC"], 0.005)

    def test_shorts_keep_sign(self):
        leader = Book(10_000, {"SOL": -10})
        t = target_positions(1_000, [leader], {"SOL": 100}, DEGEN)
        self.assertLess(t["SOL"], 0)

    def test_two_leaders_split_sleeves(self):
        a = Book(10_000, {"ETH": 1})  # $3k = 0.3x
        b = Book(10_000, {"ETH": -1})  # -0.3x
        t = target_positions(1_000, [a, b], {"ETH": 3_000}, BALANCED)
        self.assertNotIn("ETH", t)  # they cancel

    def test_gross_cap_scales_down(self):
        caps = Caps(max_leverage=2, max_position_bps=10_000, daily_stop_bps=300)
        leader = Book(1_000, {"A": 2, "B": 2})  # 2x + 2x = 4x gross
        t = target_positions(1_000, [leader], {"A": 1_000, "B": 1_000}, caps)
        gross = abs(t["A"]) * 1_000 + abs(t["B"]) * 1_000
        self.assertAlmostEqual(gross, 2_000)

    def test_coin_max_leverage(self):
        caps = Caps(max_leverage=10, max_position_bps=10_000, daily_stop_bps=300)
        leader = Book(1_000, {"MEME": 10})  # 10x
        t = target_positions(1_000, [leader], {"MEME": 1_000}, caps, {"MEME": 3})
        self.assertAlmostEqual(t["MEME"] * 1_000, 3_000)

    def test_no_equity_no_targets(self):
        self.assertEqual(target_positions(0, [Book(1, {"ETH": 1})], {"ETH": 1}, BALANCED), {})


class PlanTests(unittest.TestCase):
    def test_skips_dust_and_small_drift(self):
        plans = plan_orders({"ETH": 1.0}, {"ETH": 1.02}, {"ETH": 3_000})
        self.assertEqual(plans, [])  # 2% drift < 5%

    def test_skips_under_min_order(self):
        plans = plan_orders({}, {"DOGE": 10}, {"DOGE": 0.5})  # $5
        self.assertEqual(plans, [])

    def test_close_always_goes_through(self):
        plans = plan_orders({"DOGE": 1}, {}, {"DOGE": 0.5})  # $0.50 position
        self.assertEqual(len(plans), 1)
        self.assertTrue(plans[0].closing)
        self.assertEqual(plans[0].delta, -1)

    def test_open_new(self):
        plans = plan_orders({}, {"BTC": 0.01}, {"BTC": 100_000})
        self.assertEqual(plans[0].delta, 0.01)
        self.assertFalse(plans[0].closing)


class MiscTests(unittest.TestCase):
    def test_round_size_toward_zero(self):
        self.assertEqual(round_size(0.123456, 3), 0.123)
        self.assertEqual(round_size(-0.123456, 3), -0.123)

    def test_daily_stop(self):
        self.assertFalse(daily_stop_hit(1_000, 950, BALANCED))  # -5% < 6%
        self.assertTrue(daily_stop_hit(1_000, 940, BALANCED))

    def test_profit_settlement(self):
        self.assertEqual(settleable_profit(1_050, 1_000, 25), 50)
        self.assertEqual(settleable_profit(1_010, 1_000, 25), 0)
        self.assertEqual(settleable_profit(900, 1_000, 25), 0)
        self.assertAlmostEqual(withdraw_for_profit(50), 30)

    def test_settle_args_match_contract_math(self):
        for out in [1, 7, 6_000, 10**18, 123_456_789_123_456_789]:
            profit, value = settle_args_from_hype(out)
            self.assertEqual(profit * 6_000 // 10_000, value)
            self.assertLessEqual(value, out)
            self.assertLess(out - value, 2)


if __name__ == "__main__":
    unittest.main()
