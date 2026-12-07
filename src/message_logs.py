"""Read-only queries on the message-log tables written by backend_2_0 (schema owned there)."""

from datetime import UTC, datetime

import sqlalchemy as sa

from database_settings import create_database_engine

MESSAGE_COLUMNS = """
    message_id, channel_id, author_id, author_name, author_is_bot, content,
    reply_to_message_id, attachment_count, created_at
"""


def timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")


class MessageLogDatabase:
    def __init__(self, database_url: str | None = None):
        self.engine = create_database_engine(database_url)

    def close(self) -> None:
        self.engine.dispose()

    def list_channels(self, guild_id: int, author_id: int | None = None) -> list[dict]:
        """Channels with logged messages; with author_id, only that member's channels and counts."""
        author_filter = "AND m.author_id = :author_id" if author_id is not None else ""
        statement = sa.text(
            f"""
            SELECT m.channel_id, COUNT(*) AS message_count, MAX(m.created_at) AS last_message_at,
                   COUNT(DISTINCT e.message_id) AS edited_count, COUNT(d.message_id) AS deleted_count
            FROM discord_messages m
            LEFT JOIN (SELECT DISTINCT message_id FROM discord_message_edits WHERE guild_id = :guild_id) e
                   ON e.message_id = m.message_id
            LEFT JOIN discord_message_deletions d ON d.message_id = m.message_id
            WHERE m.guild_id = :guild_id {author_filter}
            GROUP BY m.channel_id
            ORDER BY last_message_at DESC
            """
        )
        params = {"guild_id": guild_id, "author_id": author_id}
        with self.engine.connect() as connection:
            return [dict(row._mapping) for row in connection.execute(statement, params)]

    def list_authors(self, guild_id: int, channel_id: int | None = None) -> list[dict]:
        """Members with logged messages; with channel_id, only that channel's members and counts."""
        channel_filter = "AND channel_id = :channel_id" if channel_id is not None else ""
        # The name comes from the author's most recent message, as usernames can change.
        statement = sa.text(
            f"""
            SELECT a.author_id, latest.author_name, latest.author_is_bot,
                   a.message_count, a.last_message_at
            FROM (
                SELECT author_id, COUNT(*) AS message_count, MAX(created_at) AS last_message_at,
                       MAX(message_id) AS last_message_id
                FROM discord_messages WHERE guild_id = :guild_id {channel_filter} GROUP BY author_id
            ) a
            JOIN discord_messages latest ON latest.message_id = a.last_message_id
            ORDER BY a.last_message_at DESC
            """
        )
        params = {"guild_id": guild_id, "channel_id": channel_id}
        with self.engine.connect() as connection:
            return [dict(row._mapping) for row in connection.execute(statement, params)]

    def channel_messages(
        self, guild_id: int, channel_id: int, *, author_id: int | None = None, before: int | None, limit: int
    ) -> list[dict]:
        condition, extra = "channel_id = :channel_id", {"channel_id": channel_id}
        if author_id is not None:
            condition, extra = f"{condition} AND author_id = :author_id", {**extra, "author_id": author_id}
        return self._messages(guild_id, condition, extra, before=before, limit=limit)

    def author_messages(
        self, guild_id: int, author_id: int, *, channel_id: int | None = None, before: int | None, limit: int
    ) -> list[dict]:
        condition, extra = "author_id = :author_id", {"author_id": author_id}
        if channel_id is not None:
            condition, extra = f"{condition} AND channel_id = :channel_id", {**extra, "channel_id": channel_id}
        return self._messages(guild_id, condition, extra, before=before, limit=limit)

    def changed_messages(
        self,
        guild_id: int,
        kind: str,
        *,
        channel_id: int | None = None,
        author_id: int | None = None,
        before: int | None,
        limit: int,
    ) -> list[dict]:
        """Messages that were edited, deleted, or (kind='all') either; optionally in one channel/by one member."""
        edited = "message_id IN (SELECT message_id FROM discord_message_edits WHERE guild_id = :guild_id)"
        deleted = "message_id IN (SELECT message_id FROM discord_message_deletions WHERE guild_id = :guild_id)"
        condition = {"edited": edited, "deleted": deleted, "all": f"({edited} OR {deleted})"}[kind]
        extra = {}
        if channel_id is not None:
            condition += " AND channel_id = :channel_id"
            extra["channel_id"] = channel_id
        if author_id is not None:
            condition += " AND author_id = :author_id"
            extra["author_id"] = author_id
        return self._messages(guild_id, condition, extra, before=before, limit=limit)

    def _messages(self, guild_id: int, condition: str, extra: dict, *, before: int | None, limit: int):
        """Newest `limit` messages (older than `before`), each with its edits and deletion."""
        params = {"guild_id": guild_id, "limit": limit, **extra}
        cursor = ""
        if before is not None:
            cursor = "AND message_id < :before"
            params["before"] = before
        statement = sa.text(
            f"SELECT {MESSAGE_COLUMNS} FROM discord_messages "
            f"WHERE guild_id = :guild_id AND {condition} {cursor} "
            "ORDER BY message_id DESC LIMIT :limit"
        )
        with self.engine.connect() as connection:
            messages = [dict(row._mapping) for row in connection.execute(statement, params)]
            ids = [message["message_id"] for message in messages]
            edits: dict[int, list[dict]] = {}
            deletions: dict[int, dict] = {}
            if ids:
                expanding = {"ids": ids}
                edit_rows = connection.execute(
                    sa.text(
                        "SELECT message_id, content, edited_at FROM discord_message_edits "
                        "WHERE message_id IN :ids ORDER BY edited_at"
                    ).bindparams(sa.bindparam("ids", expanding=True)),
                    expanding,
                )
                for row in edit_rows:
                    edits.setdefault(row.message_id, []).append({"content": row.content, "edited_at": row.edited_at})
                deletion_rows = connection.execute(
                    sa.text(
                        "SELECT message_id, deleted_at, bulk FROM discord_message_deletions WHERE message_id IN :ids"
                    ).bindparams(sa.bindparam("ids", expanding=True)),
                    expanding,
                )
                for row in deletion_rows:
                    deletions[row.message_id] = {"deleted_at": row.deleted_at, "bulk": bool(row.bulk)}
        for message in messages:
            message["edits"] = edits.get(message["message_id"], [])
            message["deletion"] = deletions.get(message["message_id"])
        return messages
