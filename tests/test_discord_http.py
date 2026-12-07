"""Offline regression tests for Discord OAuth rate limits and permission caching."""

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from api import discord_http


class DiscordLookupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        discord_http.oauth_cache.clear()
        self.addCleanup(discord_http.oauth_cache.clear)
        self.client = AsyncMock()
        self.factory = self.enterContext(patch.object(discord_http.httpx, "AsyncClient"))
        self.factory.return_value.__aenter__.return_value = self.client
        self.clock = self.enterContext(patch.object(discord_http, "monotonic", return_value=100.0))

    async def lookup(self, token="fake-user-token", path="/users/@me/guilds"):
        return await discord_http.discord_oauth_get(
            token,
            path,
            forbidden_detail="Missing guilds scope; sign in again",
        )

    async def test_save_then_list_reuses_successful_checks(self):
        self.client.get.return_value = httpx.Response(200, json=[{"id": "123", "permissions": "8"}])
        first = await self.lookup()
        first[0]["permissions"] = "0"  # Caller mutations cannot corrupt cached permissions.
        second = await self.lookup()
        self.assertEqual(second[0]["permissions"], "8")
        self.client.get.assert_awaited_once()
        self.assertNotIn("fake-user-token", repr(discord_http.oauth_cache))

    async def test_concurrent_lookups_share_one_discord_request(self):
        release = asyncio.Event()

        async def slow_get(*args, **kwargs):
            await release.wait()
            return httpx.Response(200, json=[{"id": "123", "permissions": "8"}])

        self.client.get.side_effect = slow_get
        tasks = [asyncio.create_task(self.lookup()) for _ in range(3)]
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*tasks)
        self.client.get.assert_awaited_once()
        self.assertEqual(results[0], results[2])
        results[1][0]["permissions"] = "0"
        self.assertEqual(results[2][0]["permissions"], "8")
        self.assertEqual(discord_http.inflight, {})

    async def test_concurrent_lookups_share_a_rate_limit_failure(self):
        release = asyncio.Event()

        async def limited_get(*args, **kwargs):
            await release.wait()
            return httpx.Response(429, headers={"Retry-After": "1"})

        self.client.get.side_effect = limited_get
        tasks = [asyncio.create_task(self.lookup()) for _ in range(2)]
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        self.client.get.assert_awaited_once()
        self.assertTrue(all(isinstance(r, HTTPException) and r.status_code == 429 for r in results))
        self.assertEqual(discord_http.inflight, {})

    async def test_cache_expiry_rechecks_permissions(self):
        self.client.get.return_value = httpx.Response(200, json=[{"id": "123", "permissions": "8"}])
        await self.lookup()
        self.clock.return_value = 131.0
        self.client.get.return_value = httpx.Response(200, json=[{"id": "123", "permissions": "0"}])
        self.assertEqual((await self.lookup())[0]["permissions"], "0")
        self.assertEqual(self.client.get.await_count, 2)

    async def test_tokens_and_endpoints_have_separate_cache_entries(self):
        self.client.get.return_value = httpx.Response(200, json={"id": "123"})
        await self.lookup("token-a")
        await self.lookup("token-b")
        await self.lookup("token-a", "/users/@me")
        self.assertEqual(self.client.get.await_count, 3)

    async def test_cache_size_is_bounded(self):
        self.enterContext(patch.object(discord_http, "CACHE_MAX_ENTRIES", 2))
        self.client.get.return_value = httpx.Response(200, json=[])
        for token in ("token-a", "token-b", "token-c"):
            await self.lookup(token)
        self.assertEqual(len(discord_http.oauth_cache), 2)

    async def test_rate_limit_is_not_a_permission_denial_and_failures_are_not_cached(self):
        self.client.get.return_value = httpx.Response(429, json={"retry_after": 2.5})
        with self.assertRaises(HTTPException) as raised:
            await self.lookup()
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.headers, {"Retry-After": "3"})
        self.assertIn("Wait 3 seconds", raised.exception.detail)
        self.assertFalse(discord_http.oauth_cache)
        self.client.get.return_value = httpx.Response(200, json=[])
        self.assertEqual(await self.lookup(), [])
        self.assertEqual(self.client.get.await_count, 2)

    async def test_retry_after_header_and_invalid_values(self):
        for value, expected in (("12", "12"), ("bad", "5"), ("nan", "5"), ("-1", "1")):
            self.client.get.return_value = httpx.Response(429, headers={"Retry-After": value})
            with self.assertRaises(HTTPException) as raised:
                await self.lookup()
            self.assertEqual(raised.exception.headers["Retry-After"], expected)

    async def test_expired_session_scope_denial_and_outage_are_distinct(self):
        for upstream, expected, message in (
            (401, 401, "session expired"),
            (403, 403, "Missing guilds scope"),
            (500, 502, "try again shortly"),
        ):
            self.client.get.return_value = httpx.Response(upstream, text="private upstream body")
            with self.assertRaises(HTTPException) as raised:
                await self.lookup()
            self.assertEqual(raised.exception.status_code, expected)
            self.assertIn(message, raised.exception.detail)
            self.assertNotIn("private", raised.exception.detail)
            self.assertFalse(discord_http.oauth_cache)

    async def test_transport_failure_returns_502(self):
        self.client.get.side_effect = httpx.ConnectError("internal connection details")
        with self.assertRaises(HTTPException) as raised:
            await self.lookup()
        self.assertEqual(raised.exception.status_code, 502)
        self.assertNotIn("internal", raised.exception.detail)

    async def test_invalid_json_is_not_cached(self):
        self.client.get.return_value = httpx.Response(200, text="not json")
        with self.assertRaises(HTTPException) as raised:
            await self.lookup()
        self.assertEqual(raised.exception.status_code, 502)
        self.assertFalse(discord_http.oauth_cache)
