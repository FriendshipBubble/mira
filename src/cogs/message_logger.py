"""Forward guild messages (incl. edits/deletes) and reaction emoji to RabbitMQ for the backend_2_0 worker."""

import logging
from datetime import UTC, datetime

import discord
from discord.ext import commands

from config import MESSAGE_LOG_BUFFER_SIZE, RABBITMQ_URL
from event_publisher import EventPublisher

logger = logging.getLogger(__name__)


def message_payload(message: discord.Message) -> dict:
    return {
        "message_id": message.id,
        "guild_id": message.guild.id,
        "channel_id": message.channel.id,
        "author_id": message.author.id,
        "author_name": message.author.name,
        "author_is_bot": message.author.bot,
        "content": message.content,
        "reply_to_message_id": message.reference.message_id if message.reference else None,
        "attachment_count": len(message.attachments),
        "created_at": message.created_at.isoformat(),
    }


def edit_payload(message: discord.Message) -> dict:
    return {
        "message_id": message.id,
        "guild_id": message.guild.id,
        "channel_id": message.channel.id,
        "author_id": message.author.id,
        "content": message.content,
        "edited_at": message.edited_at.isoformat(),
    }


def delete_payload(message_id: int, guild_id: int, channel_id: int, *, bulk: bool) -> dict:
    return {
        "message_id": message_id,
        "guild_id": guild_id,
        "channel_id": channel_id,
        "bulk": bulk,
        "deleted_at": datetime.now(UTC).isoformat(),
    }


def reaction_payload(payload: discord.RawReactionActionEvent) -> dict:
    return {
        "message_id": payload.message_id,
        "guild_id": payload.guild_id,
        "channel_id": payload.channel_id,
        "user_id": payload.user_id,
        "emoji_name": payload.emoji.name,
        "emoji_id": payload.emoji.id,
        "emoji_animated": payload.emoji.animated,
        "occurred_at": datetime.now(UTC).isoformat(),
    }


class MessageLoggerCog(commands.Cog):
    def __init__(self, bot: commands.Bot, publisher: EventPublisher | None):
        self.bot = bot
        self.publisher = publisher

    async def cog_load(self):
        if self.publisher is None:
            logger.info("RABBITMQ_URL is not set; message logging is disabled")
            return
        self.publisher.start()

    async def cog_unload(self):
        if self.publisher is not None:
            await self.publisher.stop()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if self.publisher is None or message.guild is None:
            return
        self.publisher.publish("message.created", message_payload(message))

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        message = payload.message
        # Embed unfurls also trigger updates; only real edits carry edited_at.
        if self.publisher is None or payload.guild_id is None or message.edited_at is None:
            return
        self.publisher.publish("message.edited", edit_payload(message))

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if self.publisher is not None and payload.guild_id is not None:
            data = delete_payload(payload.message_id, payload.guild_id, payload.channel_id, bulk=False)
            self.publisher.publish("message.deleted", data)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        if self.publisher is None or payload.guild_id is None:
            return
        for message_id in payload.message_ids:
            data = delete_payload(message_id, payload.guild_id, payload.channel_id, bulk=True)
            self.publisher.publish("message.deleted", data)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if self.publisher is not None and payload.guild_id is not None:
            self.publisher.publish("reaction.added", reaction_payload(payload))

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        if self.publisher is not None and payload.guild_id is not None:
            self.publisher.publish("reaction.removed", reaction_payload(payload))


async def setup(bot: commands.Bot):
    publisher = EventPublisher(RABBITMQ_URL, buffer_size=MESSAGE_LOG_BUFFER_SIZE) if RABBITMQ_URL else None
    await bot.add_cog(MessageLoggerCog(bot, publisher))
