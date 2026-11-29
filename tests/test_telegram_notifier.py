import asyncio
import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import telegram_notifier


class FakeResponse:
    status = 200

    async def json(self, content_type=None):
        return {"ok": True}


class FakePost:
    async def __aenter__(self):
        return FakeResponse()

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeSession:
    def __init__(self):
        self.calls = []

    def post(self, url, json):
        self.calls.append({"url": url, "json": json})
        return FakePost()


class TelegramNotifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_safe_html_and_inline_market_button(self):
        fake = FakeSession()
        with ExitStack() as stack:
            stack.enter_context(patch.object(telegram_notifier, "_session", fake))
            stack.enter_context(patch.object(telegram_notifier, "_lock", asyncio.Lock()))
            stack.enter_context(patch.object(telegram_notifier, "_last_send_time", 0.0))
            stack.enter_context(patch.object(telegram_notifier, "iniciar_notificador", new=AsyncMock()))
            stack.enter_context(patch.object(telegram_notifier.config, "TELEGRAM_BOT_TOKEN", "test-token"))
            stack.enter_context(patch.object(telegram_notifier.config, "TELEGRAM_CHAT_ID", "123"))
            sent = await telegram_notifier.send_alert(
                "🚨 ALERTA DE TESTE\nSeleção: A < B & C",
                button_url="https://polymarket.com/event/test",
            )

        self.assertTrue(sent)
        self.assertEqual(len(fake.calls), 1)
        payload = fake.calls[0]["json"]
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertIn("<b>🚨 ALERTA DE TESTE</b>", payload["text"])
        self.assertIn("A &lt; B &amp; C", payload["text"])
        self.assertEqual(
            payload["reply_markup"]["inline_keyboard"][0][0]["url"],
            "https://polymarket.com/event/test",
        )

    async def test_retries_telegram_429_using_retry_after(self):
        class SequenceResponse:
            def __init__(self, status, payload):
                self.status = status
                self.payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self, content_type=None):
                return self.payload

        class SequenceSession:
            def __init__(self):
                self.calls = 0

            def post(self, url, json):
                self.calls += 1
                if self.calls == 1:
                    return SequenceResponse(
                        429, {"ok": False, "parameters": {"retry_after": 7}}
                    )
                return SequenceResponse(200, {"ok": True})

        fake = SequenceSession()
        with ExitStack() as stack:
            stack.enter_context(patch.object(telegram_notifier, "_session", fake))
            stack.enter_context(patch.object(telegram_notifier, "_lock", asyncio.Lock()))
            stack.enter_context(patch.object(telegram_notifier, "_last_send_time", 0.0))
            stack.enter_context(patch.object(telegram_notifier, "iniciar_notificador", new=AsyncMock()))
            stack.enter_context(patch.object(telegram_notifier.config, "TELEGRAM_BOT_TOKEN", "test-token"))
            stack.enter_context(patch.object(telegram_notifier.config, "TELEGRAM_CHAT_ID", "123"))
            sleep = stack.enter_context(patch.object(telegram_notifier.asyncio, "sleep", new=AsyncMock()))
            sent = await telegram_notifier.send_alert("Mensagem após limite")

        self.assertTrue(sent)
        self.assertEqual(fake.calls, 2)
        sleep.assert_awaited_once_with(7)

    async def test_does_not_add_button_for_unsafe_url(self):
        fake = FakeSession()
        with ExitStack() as stack:
            stack.enter_context(patch.object(telegram_notifier, "_session", fake))
            stack.enter_context(patch.object(telegram_notifier, "_lock", asyncio.Lock()))
            stack.enter_context(patch.object(telegram_notifier, "_last_send_time", 0.0))
            stack.enter_context(patch.object(telegram_notifier, "iniciar_notificador", new=AsyncMock()))
            stack.enter_context(patch.object(telegram_notifier.config, "TELEGRAM_BOT_TOKEN", "test-token"))
            stack.enter_context(patch.object(telegram_notifier.config, "TELEGRAM_CHAT_ID", "123"))
            sent = await telegram_notifier.send_alert(
                "Mensagem simples", button_url="javascript:alert(1)"
            )

        self.assertTrue(sent)
        self.assertNotIn("reply_markup", fake.calls[0]["json"])


if __name__ == "__main__":
    unittest.main()
