import asyncio
import json
import unittest
import time
from collections import deque

import health_status
from clob_websocket import PolymarketMonitor
from unittest.mock import patch


class FakeWebSocket:
    def __init__(self):
        self.messages = []

    async def send(self, message):
        self.messages.append(json.loads(message))


class ClobMonitorTests(unittest.TestCase):
    def test_reconnect_backoff_starts_fast_and_resets_after_stable_connection(self):
        from clob_websocket import _next_reconnect_delay

        self.assertEqual(_next_reconnect_delay(1, 0), 2)
        self.assertEqual(_next_reconnect_delay(2, 0), 4)
        self.assertEqual(_next_reconnect_delay(30, 0), 30)
        self.assertEqual(_next_reconnect_delay(16, 45), 1)

    def test_order_book_snapshot_and_quote_refresh(self):
        monitor = PolymarketMonitor([])
        monitor.update_order_book({
            "asset_id": "token-1",
            "bids": [{"price": "0.48", "size": "100"}, {"price": "0.47", "size": "50"}],
            "asks": [{"price": "0.51", "size": "80"}, {"price": "0.52", "size": "40"}],
        })
        book = monitor.order_books["token-1"]
        self.assertAlmostEqual(book["best_bid"], 0.48)
        self.assertAlmostEqual(book["best_ask"], 0.51)
        self.assertAlmostEqual(book["spread"], 0.03)
        self.assertAlmostEqual(book["bid_depth_5"], 150)

        monitor.update_best_quotes({
            "price_changes": [{
                "asset_id": "token-1",
                "best_bid": "0.49",
                "best_ask": "0.50",
            }]
        })
        self.assertAlmostEqual(monitor.order_books["token-1"]["spread"], 0.01)

    def test_score_format_includes_live_or_final_status(self):
        monitor = PolymarketMonitor([])
        self.assertEqual(
            monitor.formatar_placar({"score": "20-14", "period": "Q2", "elapsed": "04:12", "live": True}),
            "AO VIVO | 20-14 | Q2 | 04:12",
        )
        self.assertEqual(
            monitor.formatar_placar({"score": "101-99", "period": "Final", "ended": True}),
            "ENCERRADO | 101-99 | Final",
        )

    def test_event_title_is_shortened_without_market_rules(self):
        monitor = PolymarketMonitor([])
        market = {
            "question": "In the upcoming NFL football game between Packers and Rams, "
            "originally scheduled for Wednesday, November 25, 2026 at 8:00 PM ET.",
        }
        self.assertEqual(monitor.titulo_evento_curto(market), "Packers x Rams")

    def test_subscription_sync_adds_and_removes_tokens(self):
        monitor = PolymarketMonitor([{"clobTokenIds": ["old-token"], "outcomes": ["Yes"]}])
        monitor.connected = True
        monitor._ws = FakeWebSocket()
        monitor._subscribed_assets = {"old-token"}
        monitor.update_markets([{"clobTokenIds": ["new-token"], "outcomes": ["Yes"]}])

        asyncio.run(monitor.sync_subscriptions())

        self.assertEqual(monitor._ws.messages, [
            {"assets_ids": ["new-token"], "operation": "subscribe"},
            {"assets_ids": ["old-token"], "operation": "unsubscribe"},
        ])
        self.assertEqual(monitor._subscribed_assets, {"new-token"})



class ClobMonitorQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_whale_alerts_are_prioritized_without_blocking_trade_reader(self):
        monitor = PolymarketMonitor([])
        enviados = []

        async def fake_send(name, latency_ms=None):
            enviados.append((name, latency_ms))
            return True

        worker = asyncio.create_task(monitor.processar_fila_alertas())
        try:
            monitor.enfileirar_alerta(
                "spike_test", 1, fake_send, ("spike",), received_at=asyncio.get_running_loop().time()
            )
            monitor.enfileirar_alerta(
                "whale_test", 0, fake_send, ("whale",), received_at=asyncio.get_running_loop().time()
            )
            await asyncio.wait_for(monitor.alert_queue.join(), timeout=1)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual([item[0] for item in enviados], ["whale", "spike"])
        self.assertTrue(all(item[1] >= 0 for item in enviados))

    async def test_full_primary_queue_uses_bounded_urgent_overflow(self):
        monitor = PolymarketMonitor([])
        monitor.alert_queue = asyncio.PriorityQueue(maxsize=1)
        monitor.urgent_overflow_maxsize = 1
        enviados = []

        async def fake_send(name, latency_ms=None):
            enviados.append(name)
            return True

        with patch("clob_websocket.release_cooldown"):
            self.assertTrue(monitor.enfileirar_alerta(
                "spike_primary", 1, fake_send, ("spike",)
            ))
            self.assertTrue(monitor.enfileirar_alerta(
                "whale_urgent_1", 0, fake_send, ("whale-1",)
            ))
            # The emergency deque is bounded; excess alerts are rejected cleanly.
            self.assertFalse(monitor.enfileirar_alerta(
                "whale_urgent_2", 0, fake_send, ("whale-2",)
            ))

        self.assertEqual(len(monitor.urgent_overflow), 1)
        self.assertEqual(monitor.whale_overflow_skipped, 1)
        self.assertNotIn("whale_urgent_2", monitor.pending_alerts)

        worker = asyncio.create_task(monitor.processar_fila_alertas())
        try:
            await asyncio.wait_for(monitor.join_alerts(), timeout=1)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertEqual(enviados, ["whale-1", "spike"])
        self.assertEqual(monitor.urgent_overflow, deque())

    def test_latency_metrics_separate_queue_wait_from_end_to_end_delivery(self):
        monitor = PolymarketMonitor([])
        monitor._record_alert_latency(
            pre_queue_ms=5, queue_wait_ms=10, pipeline_ms=40,
            total_ms=55, delivered=True,
        )
        monitor._record_alert_latency(
            pre_queue_ms=20, queue_wait_ms=100, pipeline_ms=200,
            total_ms=320, delivered=False,
        )

        detail = health_status.get_services()["alert_dispatch"]["detail"]
        self.assertIn("total p50/p95 55/320 ms", detail)
        self.assertIn("pré-fila p95 20 ms", detail)
        self.assertIn("fila p95 100 ms", detail)
        self.assertIn("envio-pipeline p95 200 ms", detail)
        self.assertIn("Telegram 1/2 OK", detail)

    async def test_failed_alert_delivery_releases_cooldown_and_pending_key(self):
        monitor = PolymarketMonitor([])
        async def fail_send(name, latency_ms=None):
            return False

        monitor.enfileirar_alerta("whale_failed", 0, fail_send, ("whale",))
        worker = asyncio.create_task(monitor.processar_fila_alertas())
        try:
            await asyncio.wait_for(monitor.alert_queue.join(), timeout=1)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        self.assertNotIn("whale_failed", monitor.pending_alerts)
        self.assertNotIn("whale_failed", monitor.last_alert_time)


class MarketAnomalyConfirmationTests(unittest.TestCase):
    def _seed_monitor(self, side, include_book=True):
        monitor = PolymarketMonitor([{
            "clobTokenIds": ["token-anomaly"],
            "outcomes": ["Yes"],
        }])
        now = time.monotonic()
        monitor.anomaly_started["token-anomaly"] = now - 1800
        monitor.anomaly_trades["token-anomaly"] = deque([
            (now - 1200, 0.50, 100.0, side),
            (now - 900, 0.51, 100.0, side),
            (now - 180, 0.54, 500.0, side),
            (now - 90, 0.55, 500.0, side),
            (now - 10, 0.56, 500.0, side),
        ])
        monitor.tracker.history["token-anomaly"] = deque([
            (now - 30, 0.53),
            (now - 20, 0.54),
            (now - 10, 0.55),
            (now, 0.56),
        ])
        if include_book:
            monitor.order_books["token-anomaly"] = {
                "bid_depth_5": 100.0,
                "ask_depth_5": 20.0,
                "depth_updated_at": now - 2,
            }
        return monitor, now

    def test_price_anomaly_requires_multiple_confirming_signals(self):
        monitor, now = self._seed_monitor("BUY", include_book=True)
        result = monitor.avaliar_anomalia_preco(
            "token-anomaly", 0.50, 0.56, 0.12, now=now
        )
        self.assertIsNotNone(result)
        self.assertTrue(result["confirmed"])
        self.assertGreaterEqual(result["score"], 60)
        self.assertGreaterEqual(result["independent_evidence"], 2)
        self.assertEqual(result["direction"], "COMPRA")
        self.assertIsNotNone(result["robust_z"])

    def test_large_move_with_unaligned_flow_and_no_book_is_not_confirmed(self):
        monitor, now = self._seed_monitor("SELL", include_book=False)
        result = monitor.avaliar_anomalia_preco(
            "token-anomaly", 0.50, 0.56, 0.12, now=now
        )
        self.assertIsNotNone(result)
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["independent_evidence"], 1)

    def test_anomaly_waits_for_minimum_baseline_window(self):
        monitor, now = self._seed_monitor("BUY", include_book=True)
        monitor.anomaly_started["token-anomaly"] = now - 60
        result = monitor.avaliar_anomalia_preco(
            "token-anomaly", 0.50, 0.56, 0.12, now=now
        )
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
