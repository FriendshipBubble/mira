"""Discord-admin-only, read-only access to the message log (stored by backend_2_0)."""

from collections.abc import Iterator
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from api.auth import discord_authorization_wrapper
from config import DISCORD_ADMIN_GUILD_ID
from message_logs import MessageLogDatabase, timestamp

router = APIRouter(
    prefix="/admin/message-logs",
    tags=["Message logs"],
    dependencies=[Depends(discord_authorization_wrapper(require_admin=True))],
)


# Snowflake IDs are strings so JavaScript clients don't lose precision.
class Channel(BaseModel):
    channel_id: str
    channel_name: str | None
    message_count: int
    edited_count: int
    deleted_count: int
    last_message_at: str


class Author(BaseModel):
    author_id: str
    author_name: str
    author_is_bot: bool
    message_count: int
    last_message_at: str


class Edit(BaseModel):
    content: str
    edited_at: str


class Deletion(BaseModel):
    deleted_at: str
    bulk: bool


class LoggedMessage(BaseModel):
    message_id: str
    channel_id: str
    channel_name: str | None
    author_id: str
    author_name: str
    author_is_bot: bool
    content: str
    current_content: str
    reply_to_message_id: str | None
    attachment_count: int
    created_at: str
    edits: list[Edit]
    deletion: Deletion | None


class MessagePage(BaseModel):
    messages: list[LoggedMessage]
    # Pass as `before` to load the previous (older) page; null when there is none.
    next_before: str | None


def get_message_log_database() -> Iterator[MessageLogDatabase]:
    database = None
    try:
        database = MessageLogDatabase()
        yield database
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Message log database is unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="Message log database is not configured correctly") from exc
    finally:
        if database is not None:
            database.close()


def get_bot():
    from bot_runtime import bot

    return bot


Database = Annotated[MessageLogDatabase, Depends(get_message_log_database)]
Snowflake = Annotated[int, Path(gt=0, lt=2**64)]
Before = Annotated[int | None, Query(gt=0, lt=2**64)]
OptionalSnowflake = Annotated[int | None, Query(gt=0, lt=2**64)]
Limit = Annotated[int, Query(ge=1, le=200)]


def guild_id() -> int:
    return int(DISCORD_ADMIN_GUILD_ID)


def channel_names(bot, channel_ids) -> dict[int, str]:
    # Names come from the bot's cache; the log itself only stores IDs.
    guild = bot.get_guild(guild_id()) if bot is not None else None
    if guild is None:
        return {}
    names = {}
    for channel_id in set(channel_ids):
        channel = guild.get_channel_or_thread(channel_id)
        if channel is not None:
            names[channel_id] = channel.name
    return names


def message_page(rows: list[dict], limit: int, bot) -> dict:
    # Callers fetch limit + 1 rows (newest first) to know whether an older page exists.
    has_more = len(rows) > limit
    rows = rows[:limit]
    names = channel_names(bot, (row["channel_id"] for row in rows))
    messages = []
    for row in reversed(rows):
        edits = [{"content": edit["content"], "edited_at": timestamp(edit["edited_at"])} for edit in row["edits"]]
        deletion = row["deletion"]
        messages.append(
            {
                "message_id": str(row["message_id"]),
                "channel_id": str(row["channel_id"]),
                "channel_name": names.get(row["channel_id"]),
                "author_id": str(row["author_id"]),
                "author_name": row["author_name"],
                "author_is_bot": bool(row["author_is_bot"]),
                "content": row["content"],
                "current_content": edits[-1]["content"] if edits else row["content"],
                "reply_to_message_id": str(row["reply_to_message_id"]) if row["reply_to_message_id"] else None,
                "attachment_count": row["attachment_count"],
                "created_at": timestamp(row["created_at"]),
                "edits": edits,
                "deletion": {"deleted_at": timestamp(deletion["deleted_at"]), "bulk": deletion["bulk"]}
                if deletion
                else None,
            }
        )
    next_before = messages[0]["message_id"] if has_more else None
    return {"messages": messages, "next_before": next_before}


@router.get("/channels", response_model=list[Channel])
def list_channels(database: Database, bot=Depends(get_bot), author_id: OptionalSnowflake = None):
    """With `author_id`: only channels that member wrote in, with that member's counts."""
    rows = database.list_channels(guild_id(), author_id=author_id)
    names = channel_names(bot, (row["channel_id"] for row in rows))
    return [
        {
            **row,
            "channel_id": str(row["channel_id"]),
            "channel_name": names.get(row["channel_id"]),
            "last_message_at": timestamp(row["last_message_at"]),
        }
        for row in rows
    ]


@router.get("/authors", response_model=list[Author])
def list_authors(database: Database, channel_id: OptionalSnowflake = None):
    """With `channel_id`: only members who wrote in that channel, with their counts there."""
    return [
        {
            **row,
            "author_id": str(row["author_id"]),
            "author_is_bot": bool(row["author_is_bot"]),
            "last_message_at": timestamp(row["last_message_at"]),
        }
        for row in database.list_authors(guild_id(), channel_id=channel_id)
    ]


@router.get("/channels/{channel_id}/messages", response_model=MessagePage)
def channel_messages(
    channel_id: Snowflake,
    database: Database,
    bot=Depends(get_bot),
    author_id: OptionalSnowflake = None,
    before: Before = None,
    limit: Limit = 100,
):
    """Conversation in chronological order: the newest `limit` messages older than `before`."""
    rows = database.channel_messages(guild_id(), channel_id, author_id=author_id, before=before, limit=limit + 1)
    return message_page(rows, limit, bot)


@router.get("/authors/{author_id}/messages", response_model=MessagePage)
def author_messages(
    author_id: Snowflake,
    database: Database,
    bot=Depends(get_bot),
    channel_id: OptionalSnowflake = None,
    before: Before = None,
    limit: Limit = 100,
):
    rows = database.author_messages(guild_id(), author_id, channel_id=channel_id, before=before, limit=limit + 1)
    return message_page(rows, limit, bot)


@router.get("/changes", response_model=MessagePage)
def changed_messages(
    database: Database,
    bot=Depends(get_bot),
    kind: Literal["all", "edited", "deleted"] = "all",
    channel_id: OptionalSnowflake = None,
    author_id: OptionalSnowflake = None,
    before: Before = None,
    limit: Limit = 100,
):
    """Only edited and/or deleted messages, optionally in one channel and/or by one member."""
    rows = database.changed_messages(
        guild_id(), kind, channel_id=channel_id, author_id=author_id, before=before, limit=limit + 1
    )
    return message_page(rows, limit, bot)
