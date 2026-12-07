"""Offline router tests: real auth/validation and mocked Discord/database I/O."""

import sys
import unittest
from collections import Counter
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# Configuration is needed at import time only. Never load local .env secrets.
with (
    patch.dict(
        "os.environ",
        {
            "DISCORD_TOKEN": "fake-bot-token",
            "DISCORD_ADMIN_GUILD_ID": "test-guild",
            "SERVICE_API_KEY": "fake-service-key",
        },
        clear=True,
    ),
    patch("dotenv.load_dotenv"),
):
    from api import auth, discord_http, random_commands
    from models import RandomCommand


BASE = "/admin/random-commands"
DEFINITION = {"command_name": "hello", "description": "A greeting", "options": ["Hello", "Hi"]}
EXPECTED = {
    **DEFINITION,
    "id": 7,
    "created_at": "2026-10-19T10:20:30.123456Z",
    "updated_at": "2026-10-19T11:20:30.654321Z",
}
ENDPOINTS = (
    ("GET", BASE, None, "list_commands"),
    ("GET", f"{BASE}/7", None, "get_command_by_id"),
    ("POST", BASE, DEFINITION, "create_command"),
    ("PUT", f"{BASE}/7", DEFINITION, "update_command"),
    ("PATCH", f"{BASE}/7", {"description": "Changed"}, "update_command"),
    ("DELETE", f"{BASE}/7", None, "delete_command_by_id"),
)


class SaveReloadAuthorizationTests(unittest.TestCase):
    def test_edit_save_list_uses_cached_discord_permissions(self):
        discord_http.oauth_cache.clear()
        self.addCleanup(discord_http.oauth_cache.clear)
        row = RandomCommand(
            id=7,
            **DEFINITION,
            created_at=datetime(2026, 10, 19),
            updated_at=datetime(2026, 10, 19),
        )
        database = MagicMock(spec=random_commands.CommandDatabase)
        database.get_command_by_id.return_value = row
        database.update_command.return_value = row
        database.list_commands.return_value = [row]
        calls = Counter()

        async def discord_get(url, **kwargs):
            calls[url] += 1
            if calls[url] > 1:
                return httpx.Response(429, json={"retry_after": 10})
            if url.endswith("/guilds"):
                return httpx.Response(200, json=[{"id": "test-guild", "permissions": "8"}])
            return httpx.Response(200, json={"id": "verified-user", "username": "tester"})

        app = FastAPI()
        app.include_router(random_commands.router)
        with (
            patch.object(auth, "DISCORD_ADMIN_GUILD_ID", "test-guild"),
            patch.object(random_commands, "CommandDatabase", return_value=database),
            patch.object(discord_http.httpx, "AsyncClient") as factory,
            TestClient(app) as client,
        ):
            factory.return_value.__aenter__.return_value.get = AsyncMock(side_effect=discord_get)
            client.headers["Authorization"] = "Bearer save-reload-token"
            self.assertEqual(client.get(f"{BASE}/7").status_code, 200)
            self.assertEqual(client.patch(f"{BASE}/7", json={"description": "Changed"}).status_code, 200)
            self.assertEqual(client.get(BASE).status_code, 200)
        self.assertEqual(sum(calls.values()), 2)  # One identity + one guild lookup, not six.
        database.update_command.assert_called_once_with(7, {"description": "Changed"})


class RandomCommandsAPITests(unittest.TestCase):
    def setUp(self):
        self.database = MagicMock(spec=random_commands.CommandDatabase)
        self.factory = self.enterContext(patch("api.random_commands.CommandDatabase", return_value=self.database))
        self.user = self.enterContext(patch("api.auth.get_discord_user_from_token", new_callable=AsyncMock))
        self.user.return_value = {"id": "user-1", "username": "tester", "global_name": "Tester"}
        self.guilds = self.enterContext(patch("api.auth.get_user_guilds_from_token", new_callable=AsyncMock))
        self.guilds.return_value = [{"id": "test-guild", "owner": False, "permissions": "8"}]
        self.member = self.enterContext(patch("api.auth.get_current_member_in_target_guild", new_callable=AsyncMock))
        self.enterContext(patch.object(auth, "DISCORD_ADMIN_GUILD_ID", "test-guild"))
        self.enterContext(patch.object(auth, "SERVICE_API_KEY", "fake-service-key"))
        # An unexpected unmocked Discord request must fail, never reach the network.
        self.network = self.enterContext(
            patch("api.auth.httpx.AsyncClient", side_effect=AssertionError("Unexpected network request"))
        )
        app = FastAPI()
        app.include_router(random_commands.router)
        self.client = self.enterContext(TestClient(app))
        self.client.headers["Authorization"] = "Bearer fake-access-token"
        self.row = RandomCommand(
            id=7,
            **{**DEFINITION, "options": list(DEFINITION["options"])},
            created_at=datetime(2026, 10, 19, 10, 20, 30, 123456),
            updated_at=datetime(2026, 10, 19, 11, 20, 30, 654321),
        )

    def tearDown(self):
        self.network.assert_not_called()
        self.member.assert_not_awaited()

    def request(self, method, path, payload=None, *, opens_database=True):
        self.factory.reset_mock()
        self.database.reset_mock()
        response = self.client.request(method, path, **({"json": payload} if payload is not None else {}))
        if opens_database:
            self.factory.assert_called_once_with()
            self.database.close.assert_called_once_with()
        else:
            self.factory.assert_not_called()
            self.assertEqual(self.database.mock_calls, [])
        return response

    def assert_no_crud(self):
        for name in {endpoint[3] for endpoint in ENDPOINTS}:
            getattr(self.database, name).assert_not_called()

    def test_list_and_empty_list(self):
        summary = {key: value for key, value in EXPECTED.items() if key != "options"}
        for rows, expected in [([self.row], [summary]), ([], [])]:
            with self.subTest(rows=len(rows)):
                self.database.list_commands.return_value = rows
                response = self.request("GET", BASE)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), expected)
                self.database.list_commands.assert_called_once_with(include_options=False)

    def test_list_openapi_schema_does_not_include_options(self):
        schema = self.client.get("/openapi.json").json()
        response = schema["paths"][BASE]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        name = response["items"]["$ref"].rsplit("/", 1)[-1]
        self.assertNotIn("options", schema["components"]["schemas"][name]["properties"])

    def test_get(self):
        self.database.get_command_by_id.return_value = self.row
        response = self.request("GET", f"{BASE}/7")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), EXPECTED)
        self.database.get_command_by_id.assert_called_once_with(7)

    def test_create_returns_location_and_serialized_timestamps(self):
        self.database.create_command.return_value = self.row
        response = self.request("POST", BASE, DEFINITION)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.headers["location"], f"{BASE}/7")
        self.assertEqual(response.json(), EXPECTED)
        self.database.create_command.assert_called_once_with("hello", "A greeting", ["Hello", "Hi"])

    def test_put_replaces_all_fields(self):
        self.database.update_command.return_value = self.row
        response = self.request("PUT", f"{BASE}/7", DEFINITION)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), EXPECTED)
        self.database.update_command.assert_called_once_with(7, DEFINITION)

    def test_patch_passes_only_explicit_fields(self):
        for field, value in DEFINITION.items():
            with self.subTest(field=field):
                self.database.update_command.return_value = self.row
                response = self.request("PATCH", f"{BASE}/7", {field: value})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), EXPECTED)
                self.database.update_command.assert_called_once_with(7, {field: value})

    def test_delete_has_no_response_body(self):
        self.database.delete_command_by_id.return_value = True
        response = self.request("DELETE", f"{BASE}/7")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")
        self.database.delete_command_by_id.assert_called_once_with(7)

    def test_missing_rows_are_404(self):
        self.database.get_command_by_id.return_value = None
        self.database.update_command.return_value = None
        self.database.delete_command_by_id.return_value = False
        for method, path, payload, operation in ENDPOINTS:
            if path == BASE:
                continue
            with self.subTest(method=method):
                response = self.request(method, path, payload)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json(), {"detail": "Command not found"})
                self.assertEqual(getattr(self.database, operation).call_args.args[0], 7)

    def test_duplicate_create_and_updates_are_sanitized_409(self):
        for method, path, payload, operation in ENDPOINTS:
            if method not in {"POST", "PUT", "PATCH"}:
                continue
            with self.subTest(method=method):
                mock = getattr(self.database, operation)
                mock.side_effect = IntegrityError("SECRET SQL", {"password": "SECRET"}, Exception("SECRET"))
                response = self.request(method, path, payload)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json(), {"detail": "A command with that name already exists"})
                self.assertNotIn("SECRET", response.text)
                mock.side_effect = None

    def test_database_operation_errors_are_sanitized_503(self):
        for method, path, payload, operation in ENDPOINTS:
            with self.subTest(method=method, path=path):
                mock = getattr(self.database, operation)
                mock.side_effect = SQLAlchemyError("SECRET mysql+pymysql://user:password@private/db")
                response = self.request(method, path, payload)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"detail": "Command database is unavailable"})
                self.assertNotIn("SECRET", response.text)
                mock.side_effect = None

    def test_database_construction_errors_are_sanitized_without_cleanup(self):
        failures = (
            (SQLAlchemyError("SECRET connection"), "Command database is unavailable"),
            (ValueError("SECRET missing DATABASE_URL password"), "Command database is not configured correctly"),
        )
        for failure, detail in failures:
            for method, path, payload, _ in ENDPOINTS:
                with self.subTest(error=type(failure).__name__, method=method, path=path):
                    self.factory.reset_mock()
                    self.database.reset_mock()
                    self.factory.side_effect = failure
                    response = self.client.request(method, path, **({"json": payload} if payload is not None else {}))
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json(), {"detail": detail})
                    self.assertNotIn("SECRET", response.text)
                    self.factory.assert_called_once_with()
                    self.assertEqual(self.database.mock_calls, [])

    def test_missing_credentials_and_service_key_alone_are_401_before_database(self):
        del self.client.headers["Authorization"]
        for headers in ({}, {"X-API-Key": "fake-service-key"}, {"Authorization": "Basic fake-access-token"}):
            self.client.headers.update(headers)
            for method, path, payload, _ in ENDPOINTS:
                with self.subTest(headers=headers, method=method, path=path):
                    response = self.request(method, path, payload, opens_database=False)
                    self.assertEqual(response.status_code, 401)
            self.client.headers.pop("X-API-Key", None)
            self.client.headers.pop("Authorization", None)
        self.user.assert_not_awaited()
        self.guilds.assert_not_awaited()

    def test_nonadmin_and_wrong_guild_are_403_before_database(self):
        denied = (
            ([{"id": "test-guild", "permissions": "0"}], "Authenticated user is not an admin in configured server"),
            (
                [{"id": "test-guild", "permissions": "invalid"}],
                "Authenticated user is not an admin in configured server",
            ),
            (
                [{"id": "other-guild", "owner": True, "permissions": "8"}],
                "Authenticated user is not in the configured server",
            ),
            ([], "Authenticated user is not in the configured server"),
        )
        for guilds, detail in denied:
            self.guilds.return_value = guilds
            for method, path, payload, _ in ENDPOINTS:
                with self.subTest(guilds=guilds, method=method, path=path):
                    response = self.request(method, path, payload, opens_database=False)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.json(), {"detail": detail})

    def test_owner_and_administrator_accept_bearer_cookie_and_query_tokens(self):
        self.database.list_commands.return_value = []
        for guild in (
            {"id": "test-guild", "owner": True, "permissions": "0"},
            {"id": "test-guild", "owner": False, "permissions": "24"},
        ):
            for source in ("bearer", "cookie", "query"):
                with self.subTest(guild=guild, source=source):
                    self.guilds.return_value = [guild]
                    self.user.reset_mock()
                    self.guilds.reset_mock()
                    self.client.headers.pop("Authorization", None)
                    self.client.cookies.clear()
                    path = BASE
                    if source == "bearer":
                        self.client.headers["Authorization"] = "Bearer fake-access-token"
                    elif source == "cookie":
                        self.client.cookies.set(auth.DISCORD_AUTH_COOKIE_NAME, "fake-access-token")
                    else:
                        path += "?access_token=fake-access-token"
                    response = self.request("GET", path)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), [])
                    self.user.assert_awaited_once_with("fake-access-token")
                    self.guilds.assert_awaited_once_with("fake-access-token")

    def test_failed_token_lookup_denies_before_database(self):
        self.user.side_effect = HTTPException(status_code=401, detail="Invalid token")
        for method, path, payload, _ in ENDPOINTS:
            with self.subTest(method=method, path=path):
                response = self.request(method, path, payload, opens_database=False)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"detail": "Invalid token"})
        self.guilds.assert_not_awaited()

    def test_malformed_definitions_are_422_without_crud(self):
        invalid_fields = {
            "command_name": ["", "Bad", "bad name", "x" * 33, 123, None],
            "description": ["", "   ", "x" * 101, 123, None],
            "options": [[], [""], ["   "], ["x" * 2001], [123], "not a list", {}, None],
        }
        for method, path in (("POST", BASE), ("PUT", f"{BASE}/7"), ("PATCH", f"{BASE}/7")):
            for field, values in invalid_fields.items():
                for value in values:
                    with self.subTest(method=method, field=field, value=value):
                        payload = {field: value} if method == "PATCH" else {**DEFINITION, field: value}
                        response = self.request(method, path, payload)
                        self.assertEqual(response.status_code, 422)
                        self.assert_no_crud()

    def test_unknown_fields_and_read_only_fields_are_422(self):
        for method, path in (("POST", BASE), ("PUT", f"{BASE}/7"), ("PATCH", f"{BASE}/7")):
            for field, value in (("unknown", "value"), ("id", 42), ("created_at", "now"), ("updated_at", "now")):
                with self.subTest(method=method, field=field):
                    response = self.request(method, path, {**DEFINITION, field: value})
                    self.assertEqual(response.status_code, 422)
                    self.assert_no_crud()

    def test_missing_required_fields_empty_patch_and_missing_bodies_are_422(self):
        for method, path in (("POST", BASE), ("PUT", f"{BASE}/7"), ("PATCH", f"{BASE}/7")):
            payloads = [{}, None]
            if method != "PATCH":
                payloads += [{key: value for key, value in DEFINITION.items() if key != field} for field in DEFINITION]
            for payload in payloads:
                with self.subTest(method=method, payload=payload):
                    response = self.request(method, path, payload)
                    self.assertEqual(response.status_code, 422)
                    self.assert_no_crud()

    def test_invalid_ids_are_422_without_crud(self):
        for command_id in ("0", "-1", "abc", "1.5", "null"):
            for method, _, payload, _ in ENDPOINTS:
                if method == "POST":
                    continue
                with self.subTest(command_id=command_id, method=method):
                    response = self.request(method, f"{BASE}/{command_id}", payload)
                    self.assertEqual(response.status_code, 422)
                    self.assert_no_crud()


if __name__ == "__main__":
    unittest.main()
