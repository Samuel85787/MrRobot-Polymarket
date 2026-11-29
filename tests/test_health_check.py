import json
import unittest
from unittest.mock import patch

import bot_telegram


class FakeReader:
    def __init__(self, request_line):
        self.request_line = request_line

    async def readline(self):
        return self.request_line


class FakeWriter:
    def __init__(self):
        self.response = b""
        self.closed = False

    def write(self, data):
        self.response += data

    async def drain(self):
        return None

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


class HealthEndpointTests(unittest.IsolatedAsyncioTestCase):
    def test_liveness_is_independent_from_external_services(self):
        with patch.object(bot_telegram, "get_services", return_value={}):
            status, payload = bot_telegram._health_response_for_path("/livez")

        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "alive"})

    def test_readiness_requires_telegram_listener_and_sender(self):
        services = {
            "telegram_listener": {"state": "ok"},
            "telegram_sender": {"state": "ok"},
            "alert_history": {"state": "ok"},
        }
        with patch.object(bot_telegram, "get_services", return_value=services):
            status, payload = bot_telegram._health_response_for_path("/healthz")

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ready")

        services["telegram_listener"]["state"] = "warning"
        with patch.object(bot_telegram, "get_services", return_value=services):
            status, payload = bot_telegram._health_response_for_path("/healthz")

        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "not_ready")

    async def test_handler_parses_path_and_returns_real_http_status(self):
        writer = FakeWriter()
        services = {
            "telegram_listener": {"state": "ok"},
            "telegram_sender": {"state": "ok"},
            "alert_history": {"state": "ok"},
        }
        with patch.object(bot_telegram, "get_services", return_value=services):
            await bot_telegram.health_check_handler(
                FakeReader(b"GET /healthz?probe=1 HTTP/1.1\r\n"), writer
            )

        self.assertIn(b"HTTP/1.1 200 OK", writer.response)
        self.assertIn(b"Content-Type: application/json", writer.response)
        body = writer.response.split(b"\r\n\r\n", 1)[1]
        self.assertEqual(json.loads(body)["status"], "ready")
        self.assertTrue(writer.closed)

    async def test_unknown_route_returns_404(self):
        writer = FakeWriter()
        await bot_telegram.health_check_handler(
            FakeReader(b"GET /unknown HTTP/1.1\r\n"), writer
        )
        self.assertIn(b"HTTP/1.1 404 Not Found", writer.response)


if __name__ == "__main__":
    unittest.main()
