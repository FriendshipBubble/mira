"""Message log API tests with real authorization and a mocked database/bot."""

import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

with (
    patch.dict("os.environ", {"DISCORD_TOKEN": "fake-bot-token", "DISCORD_ADMIN_GUILD_ID": "123"}, clear=True),
    patch("dotenv.load_dotenv"),
):
    from api import auth, message_logs

BASE = "/admin/message-logs"
SENT = datetime(2026, 11, 23, 10, 0, 0, 123456)


def row(message_id, content="hi", **changes):
    data = {
        "message_id": message_id,
        "channel_id": 200,
        "author_id": 300,
        "author_name": "sven",
        "author_is_bot": 0,
        "content": content,
        "reply_to_message_id": None,
        "attachment_count": 0,
        "created_at": SENT,
        "edits": [],
        "deletion": None,
    }
    data.update(changes)
    return data


class MessageLogsAPITests(unittest.TestCase):
    def setUp(self):
        self.database = MagicMock(spec=message_logs.MessageLogDatabase)
        self.enterContext(patch.object(message_logs, "MessageLogDatabase", return_value=self.database))
        self.enterContext(patch.object(message_logs, "DISCORD_ADMIN_GUILD_ID", "123"))
        self.enterContext(patch.object(auth, "DISCORD_ADMIN_GUILD_ID", "123"))
        user = self.enterContext(patch("api.auth.get_discord_user_from_token", new_callable=AsyncMock))
        user.return_value = {"id": "user-1", "username": "tester"}
        self.guilds = self.enterContext(patch("api.auth.get_user_guilds_from_token", new_callable=AsyncMock))
        self.guilds.return_value = [{"id": "123", "owner": False, "permissions": "8"}]

        channel = SimpleNamespace(name="general")
        guild = MagicMock()
        guild.get_channel_or_thread.side_effect = lambda channel_id: channel if channel_id == 200 else None
        self.bot = MagicMock()
        self.bot.get_guild.return_value = guild

        app = FastAPI()
        app.include_router(message_logs.router)
        app.dependency_overrides[message_logs.get_bot] = lambda: self.bot
        self.client = self.enterContext(TestClient(app))
        self.client.headers["Authorization"] = "Bearer fake-access-token"

    def test_non_admin_is_rejected_before_database_access(self):
        self.guilds.return_value = [{"id": "123", "owner": False, "permissions": "0"}]
        for path in ("/channels", "/authors", "/channels/200/messages", "/authors/300/messages", "/changes"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(BASE + path).status_code, 403)
        message_logs.MessageLogDatabase.assert_not_called()

    def test_channels_resolve_names_and_use_string_ids(self):
        self.database.list_channels.return_value = [
            {"channel_id": 200, "message_count": 3, "edited_count": 1, "deleted_count": 0, "last_message_at": SENT},
            {"channel_id": 201, "message_count": 1, "edited_count": 0, "deleted_count": 1, "last_message_at": SENT},
        ]
        response = self.client.get(f"{BASE}/channels")
        self.assertEqual(response.status_code, 200)
        self.database.list_channels.assert_called_once_with(123, author_id=None)
        self.assertEqual(response.json()[0]["channel_id"], "200")
        self.assertEqual(response.json()[0]["channel_name"], "general")
        self.assertIsNone(response.json()[1]["channel_name"])
        self.assertEqual(response.json()[0]["last_message_at"], "2026-11-23T10:00:00.123456Z")

    def test_conversation_is_chronological_with_history(self):
        edited = datetime(2026, 11, 23, 10, 5)
        self.database.channel_messages.return_value = [
            row(3, "deleted one", deletion={"deleted_at": edited, "bulk": False}),
            row(
                2,
                "original",
                edits=[{"content": "v1", "edited_at": edited}, {"content": "v2", "edited_at": edited}],
                reply_to_message_id=1,
            ),
            row(1, "older, only signals another page"),
        ]
        response = self.client.get(f"{BASE}/channels/200/messages", params={"before": 10, "limit": 2})
        self.assertEqual(response.status_code, 200)
        self.database.channel_messages.assert_called_once_with(123, 200, author_id=None, before=10, limit=3)
        page = response.json()
        self.assertEqual([m["message_id"] for m in page["messages"]], ["2", "3"])
        first, second = page["messages"]
        self.assertEqual(first["content"], "original")
        self.assertEqual(first["current_content"], "v2")
        self.assertEqual(first["reply_to_message_id"], "1")
        self.assertEqual(len(first["edits"]), 2)
        self.assertEqual(second["deletion"], {"deleted_at": "2026-11-23T10:05:00Z", "bulk": False})
        self.assertEqual(page["next_before"], "2")

    def test_last_page_has_no_cursor(self):
        self.database.author_messages.return_value = [row(5)]
        page = self.client.get(f"{BASE}/authors/300/messages").json()
        self.database.author_messages.assert_called_once_with(123, 300, channel_id=None, before=None, limit=101)
        self.assertIsNone(page["next_before"])

    def test_cross_filters(self):
        self.database.channel_messages.return_value = []
        self.database.author_messages.return_value = []
        self.database.list_channels.return_value = []
        self.database.list_authors.return_value = []
        self.client.get(f"{BASE}/channels/200/messages", params={"author_id": 300})
        self.client.get(f"{BASE}/authors/300/messages", params={"channel_id": 200})
        self.client.get(f"{BASE}/channels", params={"author_id": 300})
        self.client.get(f"{BASE}/authors", params={"channel_id": 200})
        self.database.channel_messages.assert_called_once_with(123, 200, author_id=300, before=None, limit=101)
        self.database.author_messages.assert_called_once_with(123, 300, channel_id=200, before=None, limit=101)
        self.database.list_channels.assert_called_once_with(123, author_id=300)
        self.database.list_authors.assert_called_once_with(123, channel_id=200)
        self.assertEqual(self.client.get(f"{BASE}/channels", params={"author_id": 0}).status_code, 422)

    def test_changes_endpoint_filters_by_kind(self):
        self.database.changed_messages.return_value = [row(7, deletion={"deleted_at": SENT, "bulk": True})]
        response = self.client.get(f"{BASE}/changes", params={"kind": "deleted", "before": 50})
        self.assertEqual(response.status_code, 200)
        self.database.changed_messages.assert_called_once_with(
            123, "deleted", channel_id=None, author_id=None, before=50, limit=101
        )
        self.assertEqual(response.json()["messages"][0]["channel_name"], "general")
        self.assertEqual(self.client.get(f"{BASE}/changes", params={"kind": "bogus"}).status_code, 422)

    def test_changes_endpoint_combines_channel_and_member(self):
        self.database.changed_messages.return_value = []
        params = {"kind": "edited", "channel_id": 200, "author_id": 300}
        self.assertEqual(self.client.get(f"{BASE}/changes", params=params).status_code, 200)
        self.database.changed_messages.assert_called_once_with(
            123, "edited", channel_id=200, author_id=300, before=None, limit=101
        )

    def test_parameter_validation(self):
        for path in ("/channels/0/messages", "/channels/abc/messages", "/channels/1/messages?limit=500"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(BASE + path).status_code, 422)

    def test_database_failure_returns_503(self):
        self.database.list_authors.side_effect = OperationalError("SELECT", {}, Exception("down"))
        response = self.client.get(f"{BASE}/authors")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "Message log database is unavailable")
        self.database.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
