"""Slash commands whose responses are loaded from MySQL on cog load."""

import asyncio
import logging
import random

import discord
from discord import app_commands
from discord.ext import commands

from database import CommandDatabase, validate_definition

logger = logging.getLogger(__name__)


class DatabaseCommandsCog(commands.Cog):
    def __init__(self, bot: commands.Bot, database_url: str | None = None, *, development_guild_id: int | None = None):
        self.bot = bot
        self.database = CommandDatabase(database_url)
        self.development_guild_id = development_guild_id
        self._registered: list[app_commands.Command] = []

    @staticmethod
    def _make_callback(options: tuple[str, ...]):
        async def callback(interaction: discord.Interaction):
            await interaction.response.send_message(
                random.choice(options), allowed_mentions=discord.AllowedMentions.none()
            )

        return callback

    async def cog_load(self) -> None:
        try:
            rows = await asyncio.to_thread(self.database.list_commands)
        except Exception:
            await asyncio.to_thread(self.database.close)
            raise
        for row in rows:
            try:
                options = validate_definition(row.command_name, row.description, row.options)
                command = app_commands.Command(
                    name=row.command_name,
                    description=row.description,
                    callback=self._make_callback(options),
                )
                # Never override an existing static or database command.
                self.bot.tree.add_command(command)
            except (ValueError, TypeError, app_commands.CommandAlreadyRegistered, app_commands.CommandLimitReached):
                logger.exception("Skipping invalid or conflicting database command ID %s", row.id)
                continue
            self._registered.append(command)
        logger.info("Loaded %d database slash command(s)", len(self._registered))

    async def cog_unload(self) -> None:
        # Local development uses guild copies of these same command objects.
        # Remove only commands owned by this cog, including those copies.
        scopes = [None, *(discord.Object(id=guild.id) for guild in self.bot.guilds)]
        if self.development_guild_id is not None:
            scopes.append(discord.Object(id=self.development_guild_id))
        for command in self._registered:
            for guild in scopes:
                if self.bot.tree.get_command(command.name, guild=guild) is command:
                    self.bot.tree.remove_command(command.name, guild=guild)
        self._registered.clear()
        await asyncio.to_thread(self.database.close)


async def setup(bot: commands.Bot):
    from config import DATABASE_URL, DISCORD_ADMIN_GUILD_ID, DISCORD_COMMAND_GUILD_ID, LOCAL_DEBUG

    guild_id = int(DISCORD_COMMAND_GUILD_ID or DISCORD_ADMIN_GUILD_ID) if LOCAL_DEBUG else None
    await bot.add_cog(DatabaseCommandsCog(bot, DATABASE_URL, development_guild_id=guild_id))
