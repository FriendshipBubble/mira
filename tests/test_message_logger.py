"""Message logger cog and RabbitMQ publisher tests without a broker or Discord connection."""

import asyncio
import json
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

with (
    patch.dict("os.environ", {"DISCORD_TOKEN": "fake-bot-token", "DISCORD_ADMIN_GUILD_ID": "123"}, clear=True),
    patch("dotenv.load_dotenv"),
):
    import event_publisher
    from cogs import message_logger


def fake_message(guild=True):
    return SimpleNamespace(
        id=1300000000000000001,
        guild=SimpleNamespace(id=1100000000000000001) if guild else None,
        channel=SimpleNamespace(id=1200000000000000001),
        author=SimpleNamespace(id=1000000000000000001, name="sven", bot=False),
        content="hoi 👋",
        reference=SimpleNamespace(message_id=1300000000000000000),
        attachments=[object()],
        created_at=datetime(2026, 11, 23, 10, 0, tzinfo=UTC),
    )


def fake_reaction(guild_id=1100000000000000001):
    return SimpleNamespace(
        message_id=1300000000000000001,
        guild_id=guild_id,
        channel_id=1200000000000000001,
        user_id=1000000000000000002,
        emoji=SimpleNamespace(name="🔥", id=None, animated=False),
    )


class MessageLoggerCogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.publisher = MagicMock()
        self.cog = message_logger.MessageLoggerCog(MagicMock(), self.publisher)

    async def test_guild_message_is_published(self):
        await self.cog.on_message(fake_message())
        event_type, data = self.publisher.publish.call_args.args
        self.assertEqual(event_type, "message.created")
        self.assertEqual(data["content"], "hoi 👋")
        self.assertEqual(data["reply_to_message_id"], 1300000000000000000)
        self.assertEqual(data["attachment_count"], 1)
        self.assertEqual(data["created_at"], "2026-11-23T10:00:00+00:00")

    async def test_direct_messages_are_ignored(self):
        await self.cog.on_message(fake_message(guild=False))
        await self.cog.on_raw_reaction_add(fake_reaction(guild_id=None))
        self.publisher.publish.assert_not_called()

    async def test_reactions_are_published(self):
        await self.cog.on_raw_reaction_add(fake_reaction())
        await self.cog.on_raw_reaction_remove(fake_reaction())
        types = [call.args[0] for call in self.publisher.publish.call_args_list]
        self.assertEqual(types, ["reaction.added", "reaction.removed"])
        self.assertEqual(self.publisher.publish.call_args.args[1]["emoji_name"], "🔥")

    async def test_real_edit_is_published_with_new_content(self):
        message = fake_message()
        message.content = "hoi (edited)"
        message.edited_at = datetime(2026, 11, 23, 10, 5, tzinfo=UTC)
        await self.cog.on_raw_message_edit(SimpleNamespace(guild_id=message.guild.id, message=message))
        event_type, data = self.publisher.publish.call_args.args
        self.assertEqual(event_type, "message.edited")
        self.assertEqual(data["content"], "hoi (edited)")
        self.assertEqual(data["edited_at"], "2026-11-23T10:05:00+00:00")

    async def test_embed_only_update_is_ignored(self):
        message = fake_message()
        message.edited_at = None
        await self.cog.on_raw_message_edit(SimpleNamespace(guild_id=message.guild.id, message=message))
        self.publisher.publish.assert_not_called()

    async def test_single_and_bulk_deletes_are_published(self):
        await self.cog.on_raw_message_delete(SimpleNamespace(message_id=1, guild_id=2, channel_id=3))
        await self.cog.on_raw_bulk_message_delete(SimpleNamespace(message_ids={4, 5}, guild_id=2, channel_id=3))
        calls = [call.args for call in self.publisher.publish.call_args_list]
        self.assertEqual([event_type for event_type, _ in calls], ["message.deleted"] * 3)
        self.assertEqual([data["bulk"] for _, data in calls], [False, True, True])
        self.assertEqual(sorted(data["message_id"] for _, data in calls), [1, 4, 5])

    async def test_disabled_without_rabbitmq_url(self):
        cog = message_logger.MessageLoggerCog(MagicMock(), None)
        await cog.cog_load()
        await cog.on_message(fake_message())
        await cog.cog_unload()


class EventPublisherTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_never_blocks_and_drops_when_full(self):
        publisher = event_publisher.EventPublisher("amqp://unused", buffer_size=2)
        self.assertTrue(publisher.publish("message.created", {"a": 1}))
        self.assertTrue(publisher.publish("message.created", {"a": 2}))
        self.assertFalse(publisher.publish("message.created", {"a": 3}))
        self.assertEqual(publisher.dropped, 1)
        self.assertEqual(publisher.buffered, 2)

    async def test_background_task_publishes_persistent_json(self):
        exchange = MagicMock()
        exchange.publish = AsyncMock()
        connection = MagicMock()
        connection.__aenter__ = AsyncMock(return_value=connection)
        connection.__aexit__ = AsyncMock(return_value=False)
        connection.channel = AsyncMock()
        with (
            patch.object(event_publisher.aio_pika, "connect", AsyncMock(return_value=connection)),
            patch.object(event_publisher, "declare_topology", AsyncMock(return_value=exchange)),
        ):
            publisher = event_publisher.EventPublisher("amqp://unused")
            publisher.publish("reaction.added", {"emoji_name": "🔥"})
            publisher.start()
            await asyncio.wait_for(publisher.stop(), timeout=2)

        message = exchange.publish.await_args.args[0]
        self.assertEqual(exchange.publish.await_args.kwargs["routing_key"], "discord.reaction.added")
        self.assertEqual(message.delivery_mode, event_publisher.aio_pika.DeliveryMode.PERSISTENT)
        body = json.loads(message.body)
        self.assertEqual(body["type"], "reaction.added")
        self.assertEqual(body["version"], 1)
        self.assertEqual(body["data"], {"emoji_name": "🔥"})

    async def test_retries_after_broker_failure(self):
        exchange = MagicMock()
        exchange.publish = AsyncMock(side_effect=[ConnectionError("lost"), None])
        connection = MagicMock()
        connection.__aenter__ = AsyncMock(return_value=connection)
        connection.__aexit__ = AsyncMock(return_value=False)
        connection.channel = AsyncMock()
        with (
            patch.object(event_publisher.aio_pika, "connect", AsyncMock(return_value=connection)),
            patch.object(event_publisher, "declare_topology", AsyncMock(return_value=exchange)),
            patch.object(event_publisher.asyncio, "sleep", AsyncMock()),
        ):
            publisher = event_publisher.EventPublisher("amqp://unused")
            publisher.publish("message.created", {"a": 1})
            publisher.start()
            await asyncio.wait_for(publisher.stop(), timeout=2)
        self.assertEqual(exchange.publish.await_count, 2)
        self.assertEqual(publisher.buffered, 0)


if __name__ == "__main__":
    unittest.main()
