import unittest

from golazo_api import (
    _flatten_game,
    _runner_key,
    american_odds_to_decimal,
    american_odds_to_probability,
    best_order,
    classificar_esporte,
    format_american_odds,
    runner_key_for_update,
)


class GolazoApiTests(unittest.TestCase):
    def test_american_odds_conversion(self):
        self.assertAlmostEqual(american_odds_to_decimal(150), 2.5)
        self.assertAlmostEqual(american_odds_to_decimal(-150), 1.0 + 100.0 / 150.0)
        self.assertAlmostEqual(american_odds_to_probability(150), 0.4)
        self.assertEqual(format_american_odds(150), "+150")
        self.assertEqual(format_american_odds(-115), "-115")

    def test_invalid_american_odds_are_rejected(self):
        for value in (0, "not-an-odd"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    american_odds_to_decimal(value)

    def test_sport_classification_is_conservative(self):
        expected = {
            "NBA": "NBA",
            "NFL": "NFL",
            "ATP": "Tênis ATP",
            "WTA": "Tênis WTA",
            "CS2": "CS2",
            "VALORANT": "VALORANT",
        }
        for league, category in expected.items():
            with self.subTest(league=league):
                self.assertEqual(classificar_esporte(league), category)
        self.assertIsNone(classificar_esporte("NCAAB"))
        self.assertIsNone(classificar_esporte("NBA CHAMPIONSHIP WINNER"))

    def test_best_offer_uses_highest_decimal_return(self):
        orders = [
            {"id": "a", "odds": -110},
            {"id": "b", "odds": 150},
            {"id": "c", "odds": 120},
        ]
        self.assertEqual(best_order(orders)["id"], "b")
        self.assertEqual(
            best_order([
                {"id": "mock", "odds": 500, "mockOrder": True},
                {"id": "real", "odds": 120},
            ])["id"],
            "real",
        )

    def test_rest_and_stream_runner_keys_match(self):
        order = {
            "type": "moneyline",
            "participantID": "home-1",
            "market": "moneyline",
            "side": "yes",
            "odds": -110,
        }
        rest_key = _runner_key("game-1", order, "homeMoneylines")
        stream_key = runner_key_for_update({"gameID": "game-1", **order})
        self.assertEqual(rest_key, stream_key)
        no_key = runner_key_for_update({
            "gameID": "game-1",
            **{**order, "side": "no"},
        })
        self.assertNotEqual(rest_key, no_key)

    def test_1x2_runner_key_matches_rest_participant_and_stream_market(self):
        rest_order = {
            "type": "moneyline1x2", "participantID": "home-id",
            "market": "home-id", "side": "yes",
        }
        stream_order = {
            "type": "moneyline1x2", "participantID": "",
            "market": "home-id", "side": "yes",
        }
        self.assertEqual(
            _runner_key("game-3", rest_order),
            runner_key_for_update({"gameID": "game-3", **stream_order}),
        )

    def test_total_runner_key_uses_market_and_side_without_participant(self):
        rest_order = {
            "type": "total", "market": "main", "side": "yes",
            "OU": "under", "total": 210.5,
        }
        stream_order = {
            "type": "total", "market": "main", "side": "under",
            "OU": "under", "total": 210.5,
        }
        rest_key = _runner_key("game-2", rest_order, "under")
        stream_key = runner_key_for_update({"gameID": "game-2", **stream_order})
        self.assertEqual(rest_key, stream_key)

    def test_spread_runner_key_matches_rest_and_stream(self):
        rest_order = {
            "type": "spread", "participantID": "home-1",
            "side": "yes", "spread": -5.5,
        }
        stream_order = {
            "type": "moneyline", "participantID": "home-1",
            "side": "yes", "spread": -5.5,
        }
        self.assertEqual(
            _runner_key("game-4", rest_order),
            runner_key_for_update({"gameID": "game-4", **stream_order}),
        )

    def test_orderbook_is_flattened_to_selection(self):
        game = {
            "id": "game-1",
            "league": "NBA",
            "sport": "Basketball",
            "eventName": "Home vs Away",
            "start": "2026-12-12T01:00:00Z",
            "participants": [
                {"id": "home-1", "homeAway": "home", "longName": "Home Team"},
                {"id": "away-1", "homeAway": "away", "longName": "Away Team"},
            ],
            "homeMoneylines": [{
                "id": "order-1",
                "type": "moneyline",
                "participantID": "home-1",
                "market": "moneyline",
                "side": "yes",
                "odds": -110,
                "bet": 500,
                "sumUntaken": 250,
            }, {
                "id": "order-1-no",
                "type": "moneyline",
                "participantID": "home-1",
                "market": "moneyline",
                "side": "no",
                "odds": 110,
                "bet": 80,
                "sumUntaken": 80,
            }],
            # Some REST schema examples reuse type=moneyline in these arrays.
            "homeSpreads": [{
                "id": "order-2",
                "type": "moneyline",
                "participantID": "home-1",
                "spread": -5.5,
                "odds": -105,
                "bet": 100,
                "sumUntaken": 100,
            }],
            "under": [{
                "id": "order-3",
                "type": "moneyline",
                "market": "main",
                "side": "under",
                "OU": "under",
                "total": 210.5,
                "odds": -110,
                "bet": 100,
                "sumUntaken": 100,
            }],
        }
        markets = _flatten_game(game, "NBA")
        self.assertEqual(len(markets), 4)
        moneyline = next(
            item for item in markets
            if item["_market_type"] == "moneyline" and item["_outcome_side"] == "yes"
        )
        moneyline_no = next(
            item for item in markets
            if item["_market_type"] == "moneyline" and item["_outcome_side"] == "no"
        )
        spread = next(item for item in markets if item["_market_type"] == "spread")
        total = next(item for item in markets if item["_market_type"] == "total")
        self.assertEqual(moneyline["_selection"], "Home Team")
        self.assertEqual(moneyline["_selection_side"], "home")
        self.assertEqual(spread["_selection"], "Home Team")
        self.assertEqual(spread["_line"], -5.5)
        self.assertEqual(total["_selection"], "Under 210.5")
        self.assertEqual(total["_line"], 210.5)
        self.assertEqual(moneyline["_sport"], "NBA")
        self.assertEqual(moneyline_no["_selection"], "Contra Home Team")


if __name__ == "__main__":
    unittest.main()
