import json
import unittest
from unittest.mock import patch

from golazo_monitor import GolazoMonitor


class GolazoMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_order_update_replaces_runner_offer_snapshot(self):
        snapshot = {
            "leagues": ["NBA"],
            "games": [{
                "id": "game-1",
                "league": "NBA",
                "sport": "Basketball",
                "eventName": "Home vs Away",
                "participants": [
                    {"id": "home-1", "homeAway": "home", "longName": "Home Team"},
                    {"id": "away-1", "homeAway": "away", "longName": "Away Team"},
                ],
            }],
            "markets": [],
        }
        monitor = GolazoMonitor(snapshot)
        with patch.object(monitor, "_process_runner") as process:
            await monitor.handle_message(json.dumps(["orderUpdate", {
                "gameID": "game-1",
                "league": "NBA",
                "sport": "Basketball",
                "type": "moneyline",
                "participantID": "home-1",
                "market": "moneyline",
                "side": "back",
                "sideOrders": [{"id": "order-1", "odds": -110, "bet": 100, "sumUntaken": 100}],
            }]))

        self.assertEqual(len(monitor.markets), 1)
        market = monitor.markets[0]
        self.assertEqual(market["_selection"], "Home Team")
        self.assertEqual(len(market["_orders"]), 1)
        process.assert_called_once_with(market, from_stream=True)

    async def test_game_update_refreshes_game_state_for_existing_markets(self):
        monitor = GolazoMonitor({
            "leagues": [],
            "games": [{"id": "game-2", "league": "NBA", "eventName": "Game", "live": False}],
            "markets": [{
                "id": "market-2",
                "game_id": "game-2",
                "_runner_key": "runner-2",
                "_sport": "NBA",
                "_orders": [],
                "_game": {"id": "game-2", "live": False},
            }],
        })
        await monitor.handle_message(json.dumps(["gameUpdate", {
            "id": "game-2", "live": True, "periodName": "Q2",
        }]))
        self.assertTrue(monitor.games["game-2"]["live"])
        self.assertTrue(monitor.markets[0]["_game"]["live"])

    async def test_market_closed_event_stops_price_processing(self):
        monitor = GolazoMonitor({
            "leagues": ["NBA"],
            "games": [{"id": "game-4", "league": "NBA", "ended": False}],
            "markets": [{
                "id": "market-4",
                "game_id": "game-4",
                "_runner_key": "runner-4",
                "_sport": "NBA",
                "_orders": [],
                "_game": {"id": "game-4", "ended": False},
            }],
        })
        await monitor.handle_message(json.dumps(["gameUpdate", {
            "id": "game-4",
            "ended": False,
            "messageType": "marketClosed",
        }]))
        self.assertTrue(monitor.markets[0]["_market_closed"])
        self.assertFalse(monitor.markets[0]["active"])

    async def test_matched_volume_update_does_not_fake_a_trade(self):
        monitor = GolazoMonitor({
            "leagues": [],
            "games": [{"id": "game-3", "matchedVolume": 10}],
            "markets": [{
                "id": "market-3",
                "game_id": "game-3",
                "_runner_key": "runner-3",
                "_sport": "NBA",
                "_orders": [],
                "_game": {"id": "game-3"},
            }],
        })
        await monitor.handle_message(json.dumps(["matchedVolumeUpdate", {
            "gameID": "game-3", "matchedVolume": 20,
        }]))
        self.assertEqual(monitor.games["game-3"]["matchedVolume"], 20)
        self.assertEqual(monitor.markets[0]["matchedVolume"], 20)
        self.assertEqual(monitor.markets[0]["_orders"], [])


if __name__ == "__main__":
    unittest.main()
