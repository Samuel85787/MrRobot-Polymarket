import unittest

import config


class ConfigPrivacyTests(unittest.TestCase):
    def test_telegram_chat_id_is_required_without_a_private_fallback(self):
        original_token = config.TELEGRAM_BOT_TOKEN
        original_chat_id = config.TELEGRAM_CHAT_ID
        try:
            config.TELEGRAM_BOT_TOKEN = "test-token"
            config.TELEGRAM_CHAT_ID = ""
            with self.assertRaisesRegex(ValueError, "TELEGRAM_CHAT_ID"):
                config.validar_config()
        finally:
            config.TELEGRAM_BOT_TOKEN = original_token
            config.TELEGRAM_CHAT_ID = original_chat_id


if __name__ == "__main__":
    unittest.main()
