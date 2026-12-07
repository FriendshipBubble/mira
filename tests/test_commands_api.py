"""Offline user authorization and audit regression tests for bot actions."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

with (
    patch.dict(
        "os.environ",
        {"DISCORD_TOKEN": "fake-bot-token", "DISCORD_ADMIN_GUILD_ID": "123"},
        clear=True,
    ),
    patch("dotenv.load_dotenv"),
    patch.dict("sys.modules", {"bot_runtime": SimpleNamespace(send_message=AsyncMock())}),
):
    from api import auth, routes
    from api.audit import DiscordAuditMiddleware


class CommandsAPITests(unittest.TestCase):
    def setUp(self):
        self.user = self.enterContext(patch.object(auth, "get_discord_user_from_token", new_callable=AsyncMock))
        self.user.return_value = {"id": "user-1", "username": "tester"}
        self.guilds = self.enterContext(patch.object(auth, "get_user_guilds_from_token", new_callable=AsyncMock))
        self.guilds.return_value = [{"id": "123", "permissions": "8"}]
        self.enterContext(patch.object(auth, "DISCORD_ADMIN_GUILD_ID", "123"))
        self.enterContext(patch.object(routes, "describe_commands", return_value=[{"name": "test"}]))
        self.handler = AsyncMock(return_value={"ok": True})
        self.get_command = self.enterContext(patch.object(routes, "get_command", return_value=self.handler))
        self.send = self.enterContext(patch.object(routes, "send_message", new_callable=AsyncMock))
        self.network = self.enterContext(
            patch.object(auth.httpx, "AsyncClient", side_effect=AssertionError("Unexpected network request"))
        )
        app = FastAPI()
        app.add_middleware(DiscordAuditMiddleware)
        app.include_router(routes.router)
        self.client = self.enterContext(TestClient(app))
        self.client.headers["Authorization"] = "Bearer user-access-token"

    def tearDown(self):
        self.network.assert_not_called()

    def test_list_and_execute_using_user_token(self):
        self.assertEqual(self.client.get("/commands").json(), {"commands": [{"name": "test"}]})
        response = self.client.post("/commands/test", json={"params": {"value": 3}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"command": "test", "result": {"ok": True}})
        self.handler.assert_awaited_once_with({"value": 3})
        self.user.assert_awaited_with("user-access-token")
        self.guilds.assert_awaited_with("user-access-token")

    def test_missing_bearer_or_service_key_alone_cannot_access_commands(self):
        self.client.headers.pop("Authorization")
        for headers in ({}, {"X-API-Key": "fake-service-key"}, {"Authorization": "Basic fake"}):
            for path, method in (("/commands", "GET"), ("/commands/test", "POST")):
                with self.subTest(headers=headers, method=method):
                    response = self.client.request(method, path, headers=headers, json={"params": {}})
                    self.assertEqual(response.status_code, 401)
        self.user.assert_not_awaited()
        self.handler.assert_not_awaited()

    def test_non_admin_and_non_member_rejected(self):
        for guilds in ([{"id": "123", "permissions": "0"}], []):
            self.guilds.return_value = guilds
            self.assertEqual(self.client.get("/commands").status_code, 403)
            self.assertEqual(self.client.post("/commands/test", json={}).status_code, 403)
        self.handler.assert_not_awaited()

    def test_owner_is_authorized(self):
        self.guilds.return_value = [{"id": "123", "owner": True, "permissions": "0"}]
        self.assertEqual(self.client.get("/commands").status_code, 200)

    def test_allowed_role_authorization_still_supported(self):
        app = FastAPI()

        @app.get("/role-check")
        async def role_check(
            context: dict = Depends(auth.discord_authorization_wrapper(require_admin=True, required_role_id="role-1")),
        ):
            return context["user"]

        self.guilds.return_value = [{"id": "123", "permissions": "0"}]
        with (
            patch.object(auth, "get_current_member_in_target_guild", new_callable=AsyncMock) as member,
            TestClient(app) as client,
        ):
            member.return_value = {"roles": ["role-1"]}
            response = client.get("/role-check", headers={"Authorization": "Bearer role-token"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["id"], "user-1")

    def test_audit_records_verified_user_action_and_status_not_secrets(self):
        with self.assertLogs("mira.audit", level="INFO") as logs:
            response = self.client.post(
                "/message/?access_token=query-secret&user_id=forged-user",
                json={"message": "private message body"},
            )
        self.assertEqual(response.status_code, 200)
        record = json.loads(logs.records[0].getMessage().split("discord_api_audit ", 1)[1])
        self.assertEqual(
            record,
            {
                "user_id": "user-1",
                "username": "tester",
                "method": "POST",
                "path": "/message/",
                "status_code": 200,
            },
        )
        for secret in ("query-secret", "user-access-token", "private message body", "forged-user"):
            self.assertNotIn(secret, " ".join(logs.output))
        self.send.assert_awaited_once_with("private message body")

    def test_denied_and_failed_actions_are_audited(self):
        self.guilds.return_value = [{"id": "123", "permissions": "0"}]
        with self.assertLogs("mira.audit", level="INFO") as logs:
            self.assertEqual(self.client.post("/commands/test", json={}).status_code, 403)
        self.assertIn('"status_code": 403', logs.output[0])
        self.guilds.return_value = [{"id": "123", "permissions": "8"}]
        self.handler.side_effect = RuntimeError("Bot not ready")
        with self.assertLogs("mira.audit", level="INFO") as logs:
            self.assertEqual(self.client.post("/commands/test", json={}).status_code, 503)
        self.assertIn('"status_code": 503', logs.output[0])

    def test_invalid_token_cannot_execute(self):
        self.user.side_effect = HTTPException(status_code=401, detail="Invalid Discord session")
        self.assertEqual(self.client.post("/commands/test", json={}).status_code, 401)
        self.handler.assert_not_awaited()
        self.guilds.assert_not_awaited()


class DiscordTokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_or_expired_discord_token_returns_401_without_leaking_response(self):
        for status in (401, 403):
            client = AsyncMock()
            client.get.return_value = httpx.Response(status, text="sensitive-discord-error")
            with patch.object(auth.httpx, "AsyncClient") as factory:
                factory.return_value.__aenter__.return_value = client
                with self.assertRaises(HTTPException) as raised:
                    await auth.get_discord_user_from_token("expired-token")
            self.assertEqual(raised.exception.status_code, 401)
            self.assertNotIn("sensitive", raised.exception.detail)
