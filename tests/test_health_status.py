import unittest

import health_status


class HealthStatusTests(unittest.TestCase):
    def setUp(self):
        health_status._services.clear()
        health_status._latencies.clear()

    def test_formats_known_and_missing_services(self):
        health_status.set_service("clob_ws", "ok", "2 tokens")
        report = health_status.format_status()
        self.assertIn("Polymarket CLOB: OK", report)
        self.assertIn("2 tokens", report)
        self.assertIn("Odds API: aguardando primeira consulta", report)

    def test_paused_monitor_does_not_report_clob_as_missing(self):
        report = health_status.format_status(monitor_active=False)
        self.assertIn("Polymarket CLOB e Gamma: pausados", report)
        self.assertNotIn("Polymarket CLOB: aguardando", report)

    def test_missing_services_are_waiting_not_failed(self):
        report = health_status.format_status(monitor_active=True)
        self.assertIn("Odds API: aguardando primeira consulta", report)
        self.assertNotIn("falha", report.lower())

    def test_latency_metrics_report_recent_percentiles_and_remain_bounded(self):
        for value in range(1, 121):
            health_status.record_latency("gamma_api", value)
        health_status.record_latency("gamma_api", float("inf"))
        health_status.record_latency("gamma_api", -1)

        metrics = health_status.get_latency_metrics()["gamma_api"]
        self.assertEqual(metrics["samples"], 100)
        self.assertEqual(metrics["last_ms"], 120)
        self.assertGreaterEqual(metrics["p95_ms"], metrics["p50_ms"])
        self.assertAlmostEqual(metrics["average_ms"], 70.5)

    def test_age_is_reported(self):
        health_status.set_service("sports_ws", "error", "desconectado")
        item = health_status.get_services()["sports_ws"]
        self.assertGreaterEqual(item["age_seconds"], 0)
        self.assertEqual(item["state"], "error")


if __name__ == "__main__":
    unittest.main()
