import unittest

from signal_quality import classificar_fluxo, classificar_qualidade_odds, score_anomalia_preco


class SignalQualityTests(unittest.TestCase):
    def test_repeated_buy_flow_is_directional_only_with_clear_dominance(self):
        result = classificar_fluxo(
            buy_flow=4200, sell_flow=500, buy_count=4, sell_count=1,
            min_flow_usd=1000,
        )
        self.assertEqual(result["direction"], "COMPRA")
        self.assertEqual(result["label"], "Fluxo comprador recorrente")
        self.assertTrue(result["recurrent"])

    def test_balanced_flow_is_not_mislabeled_as_buy_pressure(self):
        result = classificar_fluxo(
            buy_flow=3000, sell_flow=2800, buy_count=4, sell_count=4,
            min_flow_usd=1000,
        )
        self.assertEqual(result["direction"], "MISTO")
        self.assertEqual(result["label"], "Movimentação dividida")
        self.assertFalse(result["recurrent"])

    def test_single_large_trade_is_not_called_recurrent_flow(self):
        result = classificar_fluxo(
            buy_flow=900, sell_flow=0, buy_count=1, sell_count=0,
            min_flow_usd=1000, single_trade_usd=1500,
        )
        self.assertEqual(result["direction"], "ISOLADA")
        self.assertEqual(result["label"], "Aposta individual de alto valor")

    def test_odds_quality_is_about_execution_conditions(self):
        result = classificar_qualidade_odds(
            {
                "net_ev_pct": 12, "spread_pct": 2, "slippage_pct": 0.5,
                "top_ask_depth_usd": 250, "book_age_seconds": 3,
            },
            minimum_edge_pct=5, max_spread_pct=8, max_slippage_pct=3,
            stake_usd=100, max_book_age_seconds=30,
        )
        self.assertEqual(result["label"], "Muito boa")
        self.assertGreaterEqual(result["score"], 6)

    def test_missing_execution_data_is_not_scored(self):
        result = classificar_qualidade_odds(
            {"net_ev_pct": 10}, 5, 8, 3, 100, 30
        )
        self.assertEqual(result["label"], "Dados insuficientes")
        self.assertEqual(result["score"], 0)


class PriceAnomalyScoringTests(unittest.TestCase):
    def test_confirms_only_when_price_volume_flow_book_and_persistence_align(self):
        result = score_anomalia_preco(
            change_pct=0.12,
            minimum_change_pct=0.05,
            volume_ratio=4.0,
            aligned_flow_ratio=0.75,
            aligned_book_imbalance=0.50,
            persistent_trades=3,
        )
        self.assertTrue(result["confirmed"])
        self.assertGreaterEqual(result["score"], 60)
        self.assertEqual(result["label"], "Anomalia relevante")

    def test_does_not_confirm_a_large_move_without_persistence(self):
        result = score_anomalia_preco(
            change_pct=0.20,
            minimum_change_pct=0.05,
            volume_ratio=8.0,
            aligned_flow_ratio=0.90,
            aligned_book_imbalance=0.80,
            persistent_trades=1,
        )
        self.assertFalse(result["confirmed"])

    def test_requires_two_independent_confirmation_signals(self):
        result = score_anomalia_preco(
            change_pct=0.20,
            minimum_change_pct=0.05,
            volume_ratio=8.0,
            aligned_flow_ratio=0.40,
            aligned_book_imbalance=None,
            persistent_trades=4,
        )
        self.assertFalse(result["confirmed"])

    def test_missing_metrics_are_not_treated_as_confirmation(self):
        result = score_anomalia_preco(
            change_pct=0.10,
            minimum_change_pct=0.05,
            volume_ratio=None,
            aligned_flow_ratio=None,
            aligned_book_imbalance=None,
            persistent_trades=3,
        )
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["independent_evidence"], 0)


    def test_robust_deviation_adds_evidence_when_price_is_far_from_recent_median(self):
        ordinary = score_anomalia_preco(
            0.10, 0.05, volume_ratio=3, aligned_flow_ratio=0.7,
            aligned_book_imbalance=0.4, robust_z=1.5, persistent_trades=3,
        )
        extreme = score_anomalia_preco(
            0.10, 0.05, volume_ratio=3, aligned_flow_ratio=0.7,
            aligned_book_imbalance=0.4, robust_z=6.0, persistent_trades=3,
        )
        self.assertEqual(ordinary["evidence"]["robust"], 0)
        self.assertEqual(extreme["evidence"]["robust"], 10)
        self.assertGreater(extreme["score"], ordinary["score"])


if __name__ == "__main__":
    unittest.main()
