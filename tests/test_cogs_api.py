"""Offline cog administration tests with real authorization and a mocked bot."""

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# Never read local .env secrets or construct the real bot during imports.
with (
    patch.dict(
        "os.environ",
        {
            "DISCORD_TOKEN": "fake-bot-token",
            "DISCORD_ADMIN_GUILD_ID": "123",
            "SERVICE_API_KEY": "fake-service-key",
        },
        clear=True,
    ),
    patch("dotenv.load_dotenv"),
):
    from api import auth, cogs


BASE = "/admin/cogs"
EXTENSION = "cogs.database_commands"


class CogsAPITests(unittest.TestCase):
    def setUp(self):
        self.bot = MagicMock(spec=commands.Bot)
        self.bot.is_closed.return_value = False
        self.bot.is_ready.return_value = True
        self.bot.extensions = {EXTENSION: object()}
        self.bot.reload_extension = AsyncMock()
        self.bot.tree = MagicMock()
        self.bot.tree.sync = AsyncMock(return_value=[object(), object()])
        self.enterContext(patch.object(cogs, "LOCAL_DEBUG", False))
        self.enterContext(patch.object(cogs, "DISCORD_COMMAND_GUILD_ID", "456"))
        self.enterContext(patch.object(cogs, "DISCORD_ADMIN_GUILD_ID", "123"))
        self.enterContext(patch.object(cogs, "reload_lock", asyncio.Lock()))
        self.user = self.enterContext(patch("api.auth.get_discord_user_from_token", new_callable=AsyncMock))
        self.user.return_value = {"id": "user-1", "username": "tester", "global_name": "Tester"}
        self.guilds = self.enterContext(patch("api.auth.get_user_guilds_from_token", new_callable=AsyncMock))
        self.guilds.return_value = [{"id": "123", "owner": False, "permissions": "8"}]
        self.member = self.enterContext(patch("api.auth.get_current_member_in_target_guild", new_callable=AsyncMock))
        self.enterContext(patch.object(auth, "DISCORD_ADMIN_GUILD_ID", "123"))
        self.enterContext(patch.object(auth, "SERVICE_API_KEY", "fake-service-key"))
        self.network = self.enterContext(
            patch("api.auth.httpx.AsyncClient", side_effect=AssertionError("Unexpected network request"))
        )
        self.app = FastAPI()
        self.app.include_router(cogs.router)
        self.app.dependency_overrides[cogs.get_bot] = lambda: self.bot
        self.client = self.enterContext(TestClient(self.app))
        self.client.headers["Authorization"] = "Bearer fake-access-token"

    def tearDown(self):
        self.network.assert_not_called()
        self.member.assert_not_awaited()

    def assert_no_reload(self):
        self.bot.reload_extension.assert_not_awaited()
        self.bot.tree.copy_global_to.assert_not_called()
        self.bot.tree.sync.assert_not_awaited()

    def test_list_loaded_cogs_sorted_with_reload_urls(self):
        self.bot.extensions = {
            "cogs.ping": object(),
            EXTENSION: object(),
            "other.module": object(),
            "cogs.nested.module": object(),
        }
        response = self.client.get(BASE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [
                {
                    "name": name,
                    "extension": f"cogs.{name}",
                    "reload_url": f"{BASE}/{name}/reload",
                }
                for name in ("database_commands", "ping")
            ],
        )
        self.assert_no_reload()
        for cog in response.json():
            self.assertEqual(self.client.post(cog["reload_url"]).status_code, 200)

    def test_list_empty_cogs(self):
        self.bot.extensions = {}
        response = self.client.get(BASE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])
        self.assert_no_reload()

    def test_list_unready_or_closed_bot_returns_503(self):
        for closed, ready in ((False, False), (True, True), (True, False)):
            with self.subTest(closed=closed, ready=ready):
                self.bot.is_closed.return_value = closed
                self.bot.is_ready.return_value = ready
                response = self.client.get(BASE)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"detail": "Discord bot is not ready"})
                self.assert_no_reload()

    def test_short_and_full_names_sync_globally_in_production(self):
        for name in ("database_commands", EXTENSION):
            with self.subTest(name=name):
                self.bot.reload_extension.reset_mock()
                self.bot.tree.sync.reset_mock()
                response = self.client.post(f"{BASE}/{name}/reload")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json(),
                    {
                        "extension": EXTENSION,
                        "reloaded": True,
                        "synced": True,
                        "scope": "global",
                        "guild_id": None,
                        "command_count": 2,
                    },
                )
                self.bot.reload_extension.assert_awaited_once_with(EXTENSION)
                self.bot.tree.sync.assert_awaited_once_with(guild=None)
                self.bot.tree.copy_global_to.assert_not_called()
        self.user.assert_awaited_with("fake-access-token")
        self.guilds.assert_awaited_with("fake-access-token")

    def test_local_sync_copies_to_command_guild_or_falls_back_to_admin_guild(self):
        for command_guild in ("123", None, ""):
            with (
                self.subTest(command_guild=command_guild),
                patch.object(cogs, "LOCAL_DEBUG", True),
                patch.object(cogs, "DISCORD_COMMAND_GUILD_ID", command_guild),
            ):
                self.bot.reload_extension.reset_mock()
                self.bot.tree.reset_mock()
                response = self.client.post(f"{BASE}/database_commands/reload")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json(),
                    {
                        "extension": EXTENSION,
                        "reloaded": True,
                        "synced": True,
                        "scope": "guild",
                        "guild_id": 123,
                        "command_count": 2,
                    },
                )
                self.bot.reload_extension.assert_awaited_once_with(EXTENSION)
                self.bot.tree.copy_global_to.assert_called_once_with(guild=discord.Object(id=123))
                self.bot.tree.sync.assert_awaited_once_with(guild=discord.Object(id=123))

    def test_sync_false_refreshes_local_copies_without_sync_despite_extra_query(self):
        for local in (False, True):
            with (
                self.subTest(local=local),
                patch.object(cogs, "LOCAL_DEBUG", local),
                patch.object(cogs, "DISCORD_COMMAND_GUILD_ID", "123"),
            ):
                self.bot.reload_extension.reset_mock()
                self.bot.tree.reset_mock()
                response = self.client.post(
                    f"{BASE}/database_commands/reload?sync_commands=false&sync=true&guild_id=999"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json(),
                    {
                        "extension": EXTENSION,
                        "reloaded": True,
                        "synced": False,
                        "scope": None,
                        "guild_id": 123 if local else None,
                        "command_count": None,
                    },
                )
                self.bot.reload_extension.assert_awaited_once_with(EXTENSION)
                self.bot.tree.sync.assert_not_awaited()
                if local:
                    self.bot.tree.copy_global_to.assert_called_once_with(guild=discord.Object(id=123))
                else:
                    self.bot.tree.copy_global_to.assert_not_called()

    def test_unready_or_closed_bot_returns_503_without_reloading(self):
        for closed, ready in ((False, False), (True, True), (True, False)):
            with self.subTest(closed=closed, ready=ready):
                self.bot.is_closed.return_value = closed
                self.bot.is_ready.return_value = ready
                response = self.client.post(f"{BASE}/database_commands/reload")
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"detail": "Discord bot is not ready"})
                self.assert_no_reload()

    def test_unloaded_extension_returns_404_without_reloading(self):
        response = self.client.post(f"{BASE}/unloaded/reload")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Cog extension is not loaded"})
        self.assert_no_reload()

    def test_bad_names_return_422_without_reloading(self):
        for name in ("Bad", "bad-name", "bad%20name", "other.module", "cogs.foo.bar", "_private", "x" * 101):
            with self.subTest(name=name):
                response = self.client.post(f"{BASE}/{name}/reload")
                self.assertEqual(response.status_code, 422)
                self.assert_no_reload()

    def test_extension_failure_is_sanitized_500_without_sync(self):
        self.bot.reload_extension.side_effect = commands.ExtensionFailed(EXTENSION, RuntimeError("SECRET traceback"))
        with self.assertLogs(cogs.logger, level="ERROR"):
            response = self.client.post(f"{BASE}/database_commands/reload")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "Cog reload failed; check server logs"})
        self.assertNotIn("SECRET", response.text)
        self.bot.reload_extension.assert_awaited_once_with(EXTENSION)
        self.bot.tree.copy_global_to.assert_not_called()
        self.bot.tree.sync.assert_not_awaited()

    def test_discord_sync_failure_returns_sanitized_502_after_reload(self):
        self.bot.tree.sync.side_effect = discord.DiscordException("SECRET Discord error")
        with self.assertLogs(cogs.logger, level="ERROR"):
            response = self.client.post(f"{BASE}/database_commands/reload")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.json(),
            {"detail": {"message": "Cog reloaded, but Discord command sync failed", "reloaded": True}},
        )
        self.assertNotIn("SECRET", response.text)
        self.bot.reload_extension.assert_awaited_once_with(EXTENSION)
        self.bot.tree.sync.assert_awaited_once_with(guild=None)

    def test_missing_auth_and_service_key_only_are_401_without_reloading(self):
        self.client.headers.pop("Authorization")
        for headers in ({}, {"X-API-Key": "fake-service-key"}, {"Authorization": "Basic fake-access-token"}):
            with self.subTest(headers=headers):
                for method, path in (("GET", BASE), ("POST", f"{BASE}/database_commands/reload")):
                    response = self.client.request(method, path, headers=headers)
                    self.assertEqual(response.status_code, 401)
                self.assert_no_reload()
        self.user.assert_not_awaited()
        self.guilds.assert_not_awaited()

    def test_nonadmin_or_wrong_guild_is_403_without_reloading(self):
        for guilds, detail in (
            ([{"id": "123", "permissions": "0"}], "Authenticated user is not an admin in configured server"),
            ([{"id": "123", "permissions": "invalid"}], "Authenticated user is not an admin in configured server"),
            ([{"id": "999", "owner": True}], "Authenticated user is not in the configured server"),
            ([], "Authenticated user is not in the configured server"),
        ):
            with self.subTest(guilds=guilds):
                self.guilds.return_value = guilds
                for method, path in (("GET", BASE), ("POST", f"{BASE}/database_commands/reload")):
                    response = self.client.request(method, path)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.json(), {"detail": detail})
                self.assert_no_reload()

    def test_overlapping_requests_serialize_reload_and_sync(self):
        async def scenario():
            second_waiting = asyncio.Event()
            sync_started = asyncio.Event()
            release_sync = asyncio.Event()
            events = []

            class ObservedLock(asyncio.Lock):
                async def acquire(lock):
                    if lock.locked():
                        second_waiting.set()
                    return await super().acquire()

            async def reload(extension):
                events.append(("reload", extension))

            async def sync(*, guild):
                events.append(("sync_start", guild))
                sync_started.set()
                await release_sync.wait()
                events.append(("sync_end", guild))
                return []

            self.bot.reload_extension.side_effect = reload
            self.bot.tree.sync.side_effect = sync
            with patch.object(cogs, "reload_lock", ObservedLock()):
                async with AsyncClient(
                    transport=ASGITransport(app=self.app),
                    base_url="http://testserver",
                    headers={"Authorization": "Bearer fake-access-token"},
                ) as client:
                    first = asyncio.create_task(client.post(f"{BASE}/database_commands/reload"))
                    second = None
                    try:
                        await asyncio.wait_for(sync_started.wait(), timeout=5)
                        second = asyncio.create_task(client.post(f"{BASE}/{EXTENSION}/reload"))
                        await asyncio.wait_for(second_waiting.wait(), timeout=5)
                        self.bot.reload_extension.assert_awaited_once_with(EXTENSION)
                        self.bot.tree.sync.assert_awaited_once_with(guild=None)
                        self.assertFalse(second.done())
                        release_sync.set()
                        responses = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
                        for response in responses:
                            self.assertEqual(response.status_code, 200)
                            self.assertTrue(response.json()["reloaded"])
                            self.assertTrue(response.json()["synced"])
                            self.assertEqual(response.json()["command_count"], 0)
                    finally:
                        release_sync.set()
                        tasks = [task for task in (first, second) if task is not None]
                        for task in tasks:
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
            self.assertEqual(events, [("reload", EXTENSION), ("sync_start", None), ("sync_end", None)] * 2)
            self.assertEqual(self.bot.reload_extension.await_count, 2)
            self.assertEqual(self.bot.tree.sync.await_count, 2)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
