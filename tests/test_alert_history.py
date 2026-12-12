import asyncio
import os
import tempfile
import unittest
from unittest.mock import patch

import alert_history


class AlertHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "alerts.db")
        self.path_patch = patch.object(alert_history, "DB_PATH", self.db_path)
        self.path_patch.start()
        alert_history.initialize()

    def tearDown(self):
        self.path_patch.stop()
        self.temp_dir.cleanup()

    def test_bot_state_round_trip(self):
        self.assertEqual(alert_history.get_state("telegram_update_offset", "0"), "0")
        self.assertTrue(alert_history.set_state("telegram_update_offset", 12345))
        self.assertEqual(alert_history.get_state("telegram_update_offset"), "12345")

    def test_alert_cooldown_is_atomic_and_expires(self):
        self.assertTrue(alert_history.claim_cooldown("spike:test", 60, now=1000))
        self.assertFalse(alert_history.claim_cooldown("spike:test", 60, now=1030))
        self.assertTrue(alert_history.claim_cooldown("spike:test", 60, now=1060))

    def test_api_credit_budget_protects_monthly_reserve(self):
        allowed = alert_history.reserve_api_credits(
            "acesapi", 13, 500, reserve=100, now=1000
        )
        blocked = alert_history.reserve_api_credits(
            "acesapi", 388, 500, reserve=100, now=1001
        )
        usage = alert_history.get_api_usage(
            "acesapi", 500, reserve=100, now=1001
        )
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["used"], 13)
        self.assertFalse(blocked["allowed"])
        self.assertEqual(usage["used"], 13)
        self.assertEqual(usage["available"], 387)

    def test_api_credit_reservation_can_be_refunded(self):
        reserved = alert_history.reserve_api_credits(
            "acesapi", 5, 500, reserve=100, now=1000
        )
        self.assertTrue(alert_history.refund_api_credits(reserved["reservation_id"]))
        usage = alert_history.get_api_usage("acesapi", 500, reserve=100, now=1001)
        self.assertEqual(usage["used"], 0)

    def test_upstash_quota_reservation_uses_atomic_remote_counter(self):
        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"result": [1, 15, 1]}

        with patch.object(alert_history.config, "UPSTASH_REDIS_CONFIGURED", True), \
             patch.object(alert_history.config, "UPSTASH_REDIS_PARTIAL_CONFIG", False), \
             patch.object(alert_history.requests, "post", return_value=FakeResponse()) as post:
            result = alert_history.reserve_api_credits(
                "acesapi", 15, 500, reserve=100, now=1000
            )

        self.assertTrue(result["allowed"])
        self.assertEqual(result["used"], 15)
        self.assertTrue(result["reservation_id"].startswith("redis:"))
        command = post.call_args.kwargs["json"]
        self.assertEqual(command[0], "EVAL")
        self.assertEqual(command[2], 2)

    def test_upstash_failure_blocks_acesapi_request(self):
        with patch.object(alert_history.config, "UPSTASH_REDIS_CONFIGURED", True), \
             patch.object(alert_history.config, "UPSTASH_REDIS_PARTIAL_CONFIG", False), \
             patch.object(alert_history.requests, "post", side_effect=TimeoutError("offline")):
            result = alert_history.reserve_api_credits(
                "acesapi", 5, 500, reserve=100
            )

        self.assertFalse(result["allowed"])
        self.assertIsNone(result["used"])
        self.assertIsNone(result["reservation_id"])

    def test_upstash_cache_reads_and_writes_json_with_ttl(self):
        class FakeResponse:
            def __init__(self, value):
                self.value = value

            def raise_for_status(self):
                return None

            def json(self):
                return {"result": self.value}

        with patch.object(alert_history.config, "UPSTASH_REDIS_CONFIGURED", True), \
             patch.object(alert_history.config, "UPSTASH_REDIS_PARTIAL_CONFIG", False), \
             patch.object(alert_history.requests, "post", side_effect=[
                 FakeResponse('{"player":{"player_id":"123"}}'),
                 FakeResponse("OK"),
             ]) as post:
            cached = alert_history.get_api_cache("test-cache-key")
            saved = alert_history.set_api_cache(
                "test-cache-key", {"player": {"player_id": "123"}}, 3600
            )

        self.assertEqual(cached["player"]["player_id"], "123")
        self.assertTrue(saved)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[1].kwargs["json"][-2:], ["EX", 3600])

    def test_failed_alert_delivery_can_release_cooldown(self):
        self.assertTrue(alert_history.claim_cooldown("clob:spike:test", 60, now=1000))
        self.assertTrue(alert_history.release_cooldown("clob:spike:test"))
        self.assertTrue(alert_history.claim_cooldown("clob:spike:test", 60, now=1001))

    def test_records_alert_and_counts_pending_outcome(self):
        market = {"id": "market-1", "conditionId": "condition-1"}
        self.assertTrue(alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="token-yes",
            outcome="Team A", entry_price=0.45, reference_prob=0.60,
            ev_pct=12.5, stake_usd=100,
        ))
        metrics = alert_history.get_metrics()
        self.assertEqual(metrics["total"], 1)
        self.assertEqual(metrics["pending"], 1)
        self.assertEqual(metrics["settled"], 0)
        self.assertAlmostEqual(metrics["avg_ev"], 12.5)

    def test_counts_resolved_wins_and_losses(self):
        market = {"id": "market-2"}
        alert_history.record_alert("price_spike", "SPIKE_UP", market, token_id="token-a")
        alert_history.record_alert("whale", "BUY", market, token_id="token-b")
        with alert_history._connection() as db:
            db.execute("UPDATE alerts SET won = 1, resolved_at = 100 WHERE token_id = 'token-a'")
            db.execute("UPDATE alerts SET won = 0, resolved_at = 100 WHERE token_id = 'token-b'")
        metrics = alert_history.get_metrics()
        self.assertEqual(metrics["settled"], 2)
        self.assertEqual(metrics["wins"], 1)
        self.assertEqual(metrics["losses"], 1)
        self.assertEqual(metrics["win_rate"], 50.0)


    def test_initialize_migrates_existing_database(self):
        legacy_path = os.path.join(self.temp_dir.name, "legacy.db")
        import sqlite3
        db = sqlite3.connect(legacy_path)
        db.execute("""
            CREATE TABLE alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                source TEXT NOT NULL,
                alert_type TEXT NOT NULL,
                market_id TEXT,
                condition_id TEXT,
                token_id TEXT,
                outcome TEXT,
                entry_price REAL,
                reference_prob REAL,
                ev_pct REAL,
                stake_usd REAL,
                details TEXT,
                resolved_at REAL,
                won INTEGER
            )
        """)
        db.commit()
        db.close()
        with patch.object(alert_history, "DB_PATH", legacy_path):
            alert_history.initialize()
            with alert_history._connection() as migrated:
                columns = {row["name"] for row in migrated.execute("PRAGMA table_info(alerts)")}
        self.assertIn("settlement_value", columns)
        self.assertIn("pnl_usd", columns)
        self.assertIn("roi_pct", columns)
        self.assertIn("next_check_at", columns)
        self.assertIn("resolution_attempts", columns)

    def test_simulated_result_accounts_for_fees_and_binary_outcome(self):
        details = {"gross_shares": 200, "net_shares": 198, "fee_usd": 0.9}
        pnl_win, roi_win = alert_history.simulated_result(
            "EV líquido", 0.5, 100, details, True
        )
        pnl_loss, roi_loss = alert_history.simulated_result(
            "EV líquido", 0.5, 100, details, False
        )
        self.assertAlmostEqual(pnl_win, 98.0)
        self.assertAlmostEqual(roi_win, 98.0)
        self.assertAlmostEqual(pnl_loss, -100.0)
        self.assertAlmostEqual(roi_loss, -100.0)

    def test_simulated_result_supports_half_settlement(self):
        details = {"gross_shares": 200, "net_shares": 198}
        pnl, roi = alert_history.simulated_result(
            "EV líquido", 0.5, 100, details, 0.5
        )
        self.assertAlmostEqual(pnl, -1.0)
        self.assertAlmostEqual(roi, -1.0)

    def test_draw_is_resolved_but_not_counted_as_win_or_loss(self):
        market = {"id": "market-draw", "_sport": "NFL"}
        alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="token-draw",
            entry_price=0.37, reference_prob=0.55, stake_usd=100,
            details={"gross_shares": 270.27, "net_shares": 270.27},
        )
        with alert_history._connection() as db:
            db.execute(
                "UPDATE alerts SET resolved_at = 100, settlement_value = 0.5, "
                "pnl_usd = 35.135, roi_pct = 35.135 WHERE token_id = 'token-draw'"
            )
        metrics = alert_history.get_metrics()
        self.assertEqual(metrics["settled"], 1)
        self.assertEqual(metrics["draws"], 1)
        self.assertEqual(metrics["odds_settled"], 0)
        self.assertEqual(metrics["odds_draws"], 1)
        self.assertIsNone(metrics["win_rate"])
        self.assertIsNone(metrics["odds_win_rate"])
        self.assertEqual(metrics["pnl_samples"], 1)
        resumo = alert_history.get_period_metrics(24)
        self.assertEqual(resumo["odds_draws"], 1)
        ranking = alert_history.get_sport_ranking(30, min_samples=1)
        self.assertEqual(ranking[0]["draws"], 1)
        self.assertIsNone(ranking[0]["win_rate"])

    def test_update_resolutions_persists_confirmed_50_50_draw(self):
        market = {"id": "market-draw-api", "_sport": "NFL"}
        alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="draw-token",
            entry_price=0.37, reference_prob=0.55, stake_usd=100,
            details={"gross_shares": 270.27, "net_shares": 270.27},
        )
        payload = {
            "closed": True,
            "clobTokenIds": ["draw-token", "other-token"],
            "outcomes": ["Yes", "No"],
            "outcomePrices": ["0.5", "0.5"],
        }
        class FakeResponse:
            status = 200
            async def __aenter__(self):
                return self
            async def __aexit__(self, exc_type, exc, tb):
                return False
            async def json(self):
                return payload
        class FakeSession:
            async def __aenter__(self):
                return self
            async def __aexit__(self, exc_type, exc, tb):
                return False
            def get(self, url):
                return FakeResponse()
        with patch.object(alert_history.aiohttp, "ClientSession", return_value=FakeSession()):
            atualizados = asyncio.run(alert_history.update_resolutions())
        self.assertEqual(atualizados, 1)
        with alert_history._connection() as db:
            row = db.execute(
                "SELECT won, settlement_value, pnl_usd, roi_pct, resolved_at "
                "FROM alerts WHERE token_id = 'draw-token'"
            ).fetchone()
        self.assertIsNone(row["won"])
        self.assertAlmostEqual(row["settlement_value"], 0.5)
        self.assertAlmostEqual(row["pnl_usd"], 35.135)
        self.assertAlmostEqual(row["roi_pct"], 35.135)
        self.assertIsNotNone(row["resolved_at"])

    def test_resolution_retry_schedule_uses_progressive_backoff(self):
        self.assertEqual(alert_history._resolution_retry_delay(1), 300)
        self.assertEqual(alert_history._resolution_retry_delay(2), 900)
        self.assertEqual(alert_history._resolution_retry_delay(3), 1800)
        self.assertEqual(alert_history._resolution_retry_delay(99), 21600)

    def test_resolution_fetches_each_market_once_for_multiple_alerts(self):
        market = {"id": "market-batched", "_sport": "NBA"}
        alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="batch-yes",
            entry_price=0.4, stake_usd=10,
        )
        alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="batch-no",
            entry_price=0.6, stake_usd=10,
        )
        payload = {
            "closed": True,
            "clobTokenIds": ["batch-yes", "batch-no"],
            "outcomes": ["Yes", "No"],
            "outcomePrices": ["1", "0"],
        }

        class FakeResponse:
            status = 200
            headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self):
                return payload

        class FakeSession:
            calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def get(self, url):
                self.calls += 1
                return FakeResponse()

        session = FakeSession()
        with patch.object(alert_history.aiohttp, "ClientSession", return_value=session):
            updated = asyncio.run(alert_history.update_resolutions())

        self.assertEqual(session.calls, 1)
        self.assertEqual(updated, 2)
        with alert_history._connection() as db:
            rows = db.execute(
                "SELECT won, resolved_at, next_check_at FROM alerts "
                "WHERE market_id = 'market-batched' ORDER BY token_id"
            ).fetchall()
        self.assertEqual([row["won"] for row in rows], [0, 1])
        self.assertTrue(all(row["resolved_at"] is not None for row in rows))
        self.assertTrue(all(row["next_check_at"] is None for row in rows))

    def test_open_markets_are_rescheduled_and_not_polled_before_due(self):
        market = {"id": "market-open"}
        alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="open-token",
            entry_price=0.5, stake_usd=10,
        )
        payload = {"closed": False}

        class FakeResponse:
            status = 200
            headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self):
                return payload

        class FakeSession:
            def __init__(self):
                self.calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def get(self, url):
                self.calls += 1
                return FakeResponse()

        first = FakeSession()
        with patch.object(alert_history.time, "time", return_value=1000),              patch.object(alert_history.aiohttp, "ClientSession", return_value=first):
            self.assertEqual(asyncio.run(alert_history.update_resolutions()), 0)
        self.assertEqual(first.calls, 1)

        with alert_history._connection() as db:
            row = db.execute(
                "SELECT next_check_at, resolution_attempts FROM alerts "
                "WHERE token_id = 'open-token'"
            ).fetchone()
        self.assertEqual(row["next_check_at"], 1300)
        self.assertEqual(row["resolution_attempts"], 1)

        not_due = FakeSession()
        with patch.object(alert_history.time, "time", return_value=1299),              patch.object(alert_history.aiohttp, "ClientSession", return_value=not_due):
            self.assertEqual(asyncio.run(alert_history.update_resolutions()), 0)
        self.assertEqual(not_due.calls, 0)

        due = FakeSession()
        with patch.object(alert_history.time, "time", return_value=1300),              patch.object(alert_history.aiohttp, "ClientSession", return_value=due):
            self.assertEqual(asyncio.run(alert_history.update_resolutions()), 0)
        self.assertEqual(due.calls, 1)
        with alert_history._connection() as db:
            row = db.execute(
                "SELECT next_check_at, resolution_attempts FROM alerts "
                "WHERE token_id = 'open-token'"
            ).fetchone()
        self.assertEqual(row["next_check_at"], 2200)
        self.assertEqual(row["resolution_attempts"], 2)

    def test_backtest_includes_partial_settlement_without_calling_it_a_win(self):
        market = {"id": "market-half", "_sport": "NFL"}
        alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="half-win",
            entry_price=0.5, reference_prob=0.6, stake_usd=100, ev_pct=10,
            details={"gross_shares": 200, "net_shares": 198},
        )
        with alert_history._connection() as db:
            db.execute(
                "UPDATE alerts SET resolved_at = 100, settlement_value = 0.5, "
                "pnl_usd = -1, roi_pct = -1 WHERE token_id = 'half-win'"
            )
        result = alert_history.replay_backtest(50, sport="NFL")
        self.assertEqual(result["samples"], 1)
        self.assertEqual(result["wins"], 0)
        self.assertEqual(result["losses"], 0)
        self.assertEqual(result["draws"], 1)
        self.assertIsNone(result["win_rate"])
        self.assertAlmostEqual(result["total_pnl_usd"], -0.5)

    def test_replay_backtest_scales_historical_alert_returns(self):
        market = {"id": "market-replay", "_sport": "NBA"}
        alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="replay-win",
            entry_price=0.5, reference_prob=0.6, stake_usd=100,
            ev_pct=10, details={"gross_shares": 200, "net_shares": 198},
        )
        alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="replay-loss",
            entry_price=0.5, reference_prob=0.6, stake_usd=100,
            ev_pct=10, details={"gross_shares": 200, "net_shares": 198},
        )
        with alert_history._connection() as db:
            db.execute("UPDATE alerts SET won = 1, resolved_at = 100 WHERE token_id = 'replay-win'")
            db.execute("UPDATE alerts SET won = 0, resolved_at = 100 WHERE token_id = 'replay-loss'")
        result = alert_history.replay_backtest(50, min_ev_pct=5, sport="NBA")
        self.assertEqual(result["samples"], 2)
        self.assertEqual(result["wins"], 1)
        self.assertAlmostEqual(result["total_pnl_usd"], -1.0)
        self.assertEqual(result["by_sport"]["NBA"]["samples"], 2)

    def test_non_odds_alerts_do_not_receive_profitability(self):
        pnl, roi = alert_history.simulated_result(
            "BUY", 0.5, 100, {}, True
        )
        self.assertIsNone(pnl)
        self.assertIsNone(roi)

    def test_metrics_separate_simulated_profit_from_win_rate(self):
        market = {"id": "market-3"}
        alert_history.record_alert(
            "odds_value", "EV líquido", market, token_id="token-c",
            entry_price=0.5, reference_prob=0.60, stake_usd=100,
            details={"gross_shares": 200, "net_shares": 198},
        )
        with alert_history._connection() as db:
            db.execute(
                "UPDATE alerts SET won = 1, resolved_at = 100, pnl_usd = 98, roi_pct = 98 "
                "WHERE token_id = 'token-c'"
            )
        metrics = alert_history.get_metrics()
        self.assertEqual(metrics["pnl_samples"], 1)
        self.assertEqual(metrics["odds_settled"], 1)
        self.assertEqual(metrics["odds_wins"], 1)
        self.assertAlmostEqual(metrics["odds_win_rate"], 100.0)
        self.assertAlmostEqual(metrics["simulated_pnl_usd"], 98)
        self.assertAlmostEqual(metrics["avg_roi_pct"], 98)
        self.assertEqual(metrics["calibration"]["samples"], 1)
        self.assertAlmostEqual(metrics["calibration"]["brier_score"], 0.16)
        self.assertEqual(metrics["by_sport"][0]["sport"], "Não identificado")


    def test_recent_summary_and_sport_ranking_use_resolved_simulated_results(self):
        market = {"id": "period-nba", "_sport": "NBA"}
        for index, won, pnl, roi in [
            (1, 1, 98.0, 98.0),
            (2, 1, 48.0, 48.0),
            (3, 0, -100.0, -100.0),
        ]:
            token = f"nba-{index}"
            alert_history.record_alert(
                "odds_value", "EV líquido", market, token_id=token,
                entry_price=0.5, reference_prob=0.6, ev_pct=8,
                stake_usd=100,
            )
            with alert_history._connection() as db:
                db.execute(
                    "UPDATE alerts SET won = ?, resolved_at = ?, pnl_usd = ?, roi_pct = ? "
                    "WHERE token_id = ?",
                    (won, 200, pnl, roi, token),
                )

        alert_history.record_alert("whale", "BUY", market)
        alert_history.record_alert("price_spike", "SPIKE_UP", market)
        alert_history.record_alert("golazo_large_order", "resting_order", market)
        alert_history.record_alert("golazo_price_move", "SHORTENED", market)
        alert_history.record_alert(
            "golazo_odds_value", "Golazo EV líquido", market,
            entry_price=0.40, reference_prob=0.50, ev_pct=20, stake_usd=100,
            details={"provider": "golazo44", "american_odds": 150},
        )

        summary = alert_history.get_period_metrics(24)
        self.assertEqual(summary["total"], 8)
        self.assertEqual(summary["whale_alerts"], 2)
        self.assertEqual(summary["spike_alerts"], 2)
        self.assertEqual(summary["odds_alerts"], 4)
        self.assertEqual(summary["golazo_odds_pending"], 1)
        self.assertEqual(summary["odds_wins"], 2)
        self.assertEqual(summary["odds_losses"], 1)
        self.assertEqual(summary["pnl_samples"], 3)
        self.assertAlmostEqual(summary["simulated_pnl_usd"], 46.0)

        ranking = alert_history.get_sport_ranking(30, min_samples=3)
        self.assertEqual(len(ranking), 1)
        self.assertEqual(ranking[0]["sport"], "NBA")
        self.assertEqual(ranking[0]["samples"], 3)
        self.assertAlmostEqual(ranking[0]["win_rate"], 200 / 3)

    def test_sport_ranking_excludes_small_samples(self):
        market = {"id": "few-samples", "_sport": "NFL"}
        for index in range(2):
            token = f"nfl-{index}"
            alert_history.record_alert(
                "odds_value", "EV líquido", market, token_id=token,
                entry_price=0.5, reference_prob=0.6, ev_pct=8, stake_usd=100,
            )
            with alert_history._connection() as db:
                db.execute(
                    "UPDATE alerts SET won = 1, resolved_at = 200, pnl_usd = 10, roi_pct = 10 "
                    "WHERE token_id = ?", (token,)
                )
        self.assertEqual(alert_history.get_sport_ranking(30, min_samples=3), [])


if __name__ == "__main__":
    unittest.main()
