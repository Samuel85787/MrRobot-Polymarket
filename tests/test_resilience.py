import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import gamma_api
import espn_sports
import tennis_api
from clob_websocket import PolymarketMonitor
from sports_score_checker import armazenar_update, obter_placar


class FakeResponse:
    def __init__(self, status, payload=None, headers=None):
        self.status = status
        self.payload = payload
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self.payload


class FakeSession:
    def __init__(self, responses):
        self.responses = iter(responses)

    def get(self, *args, **kwargs):
        return next(self.responses)


class ResilienceTests(unittest.TestCase):
    def test_gamma_retries_rate_limit_and_then_succeeds(self):
        session = FakeSession([
            FakeResponse(429, headers={"Retry-After": "0"}),
            FakeResponse(200, payload=[{"id": "market-1"}]),
        ])
        with patch.object(gamma_api.asyncio, "sleep", new=AsyncMock()):
            result = asyncio.run(
                gamma_api._get_json_with_retry(session, "https://example.test", {}, "NBA")
            )
        self.assertEqual(result, [{"id": "market-1"}])

class CacheAndSessionTests(unittest.IsolatedAsyncioTestCase):
    def test_espn_cache_is_bounded(self):
        with patch.object(espn_sports, "_cache", {}), \
             patch.object(espn_sports, "CACHE_MAX_ENTRIES", 2):
            espn_sports._store_cache("one", {"value": 1}, 60)
            espn_sports._store_cache("two", {"value": 2}, 60)
            espn_sports._store_cache("three", {"value": 3}, 60)
            self.assertEqual(len(espn_sports._cache), 2)
            self.assertNotIn("one", espn_sports._cache)
            self.assertIn("three", espn_sports._cache)

    def test_tennis_cache_is_bounded(self):
        with patch.object(tennis_api, "_cache", {}), \
             patch.object(tennis_api, "CACHE_MAX_ENTRIES", 2):
            tennis_api._store_cache("one", {"value": 1})
            tennis_api._store_cache("two", {"value": 2})
            tennis_api._store_cache("three", {"value": 3})
            self.assertEqual(len(tennis_api._cache), 2)
            self.assertNotIn("one", tennis_api._cache)
            self.assertIn("three", tennis_api._cache)

    async def test_espn_reuses_one_http_session_and_closes_it(self):
        class FakeSession:
            def __init__(self, **kwargs):
                self.closed = False

            async def close(self):
                self.closed = True

        created = []

        def make_session(**kwargs):
            session = FakeSession(**kwargs)
            created.append(session)
            return session

        with patch.object(espn_sports, "_session", None), \
             patch.object(espn_sports.aiohttp, "ClientSession", side_effect=make_session):
            first = await espn_sports._get_session()
            second = await espn_sports._get_session()
            self.assertIs(first, second)
            self.assertEqual(len(created), 1)
            await espn_sports.fechar_sessao()
            self.assertTrue(first.closed)


class GammaParallelFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_gamma_fetches_sports_concurrently_within_limit(self):
        active = 0
        maximum = 0

        async def fake_get_json(session, url, params, sport):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.01)
            active -= 1
            return []

        semaphore = asyncio.Semaphore(2)
        sports = ["NBA", "NFL", "Tênis ATP", "Tênis WTA", "CS2"]
        with patch.object(gamma_api, "_get_json_with_retry", new=fake_get_json):
            results = await asyncio.gather(*(
                gamma_api._fetch_sport_markets(
                    object(), semaphore, sport, str(index)
                )
                for index, sport in enumerate(sports)
            ))

        self.assertEqual(len(results), len(sports))
        self.assertLessEqual(maximum, 2)
        self.assertGreaterEqual(maximum, 2)
        self.assertTrue(all(result[3] for result in results))

    async def test_incomplete_gamma_page_marks_snapshot_as_unsafe(self):
        async def unavailable(*args, **kwargs):
            return None

        with patch.object(gamma_api, "_get_json_with_retry", new=unavailable):
            result = await gamma_api._fetch_sport_markets(
                object(), asyncio.Semaphore(1), "NBA", "745"
            )
        self.assertFalse(result[3])
        self.assertEqual(result[2], 0)


    def test_sports_feed_parses_string_booleans(self):
        armazenar_update({
            "gameId": "test-game-bool",
            "score": "1-0",
            "live": "false",
            "ended": "true",
        })
        result = obter_placar("test-game-bool")
        self.assertIsNotNone(result)
        self.assertFalse(result["live"])
        self.assertTrue(result["ended"])

    def test_market_refresh_prunes_inactive_token_state(self):
        monitor = PolymarketMonitor([
            {"clobTokenIds": ["old-token"], "outcomes": ["Yes"]}
        ])
        monitor.order_books["old-token"] = {"best_bid": 0.4}
        monitor.trade_history["old-token"].append((1.0, 100.0, "BUY"))
        monitor.tracker.add_price("old-token", 0.4)

        monitor.update_markets([
            {"clobTokenIds": ["new-token"], "outcomes": ["No"]}
        ])

        self.assertNotIn("old-token", monitor.order_books)
        self.assertNotIn("old-token", monitor.trade_history)
        self.assertNotIn("old-token", monitor.tracker.last_seen)
        self.assertEqual(set(monitor.token_to_market), {"new-token"})


if __name__ == "__main__":
    unittest.main()
