import unittest

from golazo_odds_checker import _available_size, calcular_ev_liquido_golazo


class GolazoOddsValueTests(unittest.TestCase):
    def test_ev_includes_taker_commission_on_win_and_loss(self):
        result = calcular_ev_liquido_golazo(
            fair_probability=0.50,
            american_odds=150,
            stake=10,
            commission_rate=0.01,
        )
        self.assertAlmostEqual(result["decimal_odds"], 2.5)
        self.assertAlmostEqual(result["to_win_usd"], 15.0)
        self.assertAlmostEqual(result["fee_if_win_usd"], 0.15)
        self.assertAlmostEqual(result["fee_if_lose_usd"], 0.10)
        self.assertAlmostEqual(result["expected_profit_usd"], 2.375)
        self.assertAlmostEqual(result["net_ev_pct"], 23.75)

    def test_available_size_respects_zero_remaining_amount(self):
        self.assertEqual(_available_size({"bet": 100, "sumUntaken": 40}), 40)
        self.assertEqual(_available_size({"bet": 100, "sumUntaken": 0}), 0)
        self.assertEqual(_available_size({"bet": 100, "sumUntaken": 70}), 70)
        self.assertEqual(_available_size({"bet": 100}), 100)

    def test_invalid_commission_and_probability_are_rejected(self):
        with self.assertRaises(ValueError):
            calcular_ev_liquido_golazo(0.5, 150, 10, 1.1)
        with self.assertRaises(ValueError):
            calcular_ev_liquido_golazo(1.0, 150, 10, 0.01)
        with self.assertRaises(ValueError):
            calcular_ev_liquido_golazo(0.5, 0, 10, 0.01)


if __name__ == "__main__":
    unittest.main()
