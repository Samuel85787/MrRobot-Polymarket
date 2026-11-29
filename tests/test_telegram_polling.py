import unittest

from bot_telegram import _telegram_get_updates_retry_policy


class TelegramPollingRetryPolicyTests(unittest.TestCase):
    def test_conflict_409_uses_progressive_backoff(self):
        delay, next_delay, is_conflict = _telegram_get_updates_retry_policy(409, 15)
        self.assertEqual((delay, next_delay, is_conflict), (15, 30, True))

        delay, next_delay, is_conflict = _telegram_get_updates_retry_policy(409, 30)
        self.assertEqual((delay, next_delay, is_conflict), (30, 60, True))

        delay, next_delay, is_conflict = _telegram_get_updates_retry_policy(409, 60)
        self.assertEqual((delay, next_delay, is_conflict), (60, 60, True))

    def test_offset_never_moves_backwards(self):
        from bot_telegram import _advance_telegram_offset

        self.assertEqual(_advance_telegram_offset(100, 102), 103)
        self.assertEqual(_advance_telegram_offset(103, 102), 103)

    def test_other_http_errors_keep_short_retry(self):
        self.assertEqual(
            _telegram_get_updates_retry_policy(429, 30),
            (5, 15, False),
        )


if __name__ == "__main__":
    unittest.main()
