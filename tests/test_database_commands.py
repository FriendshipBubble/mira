"""Offline cog tests using native ORM rows and a mocked storage dependency."""

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord import app_commands
from discord.ext import commands
from sqlalchemy.exc import OperationalError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cogs.database_commands import DatabaseCommandsCog
from database import CommandDatabase
from models import RandomCommand


def row(name, options, description="Description", id=1):
    return RandomCommand(id=id, command_name=name, description=description, options=options)


class CogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix=(), intents=discord.Intents.none())
        self.addAsyncCleanup(self.bot.close)
        self.database = Mock(spec=CommandDatabase)
        self.database.list_commands.return_value = []
        factory = patch("cogs.database_commands.CommandDatabase", return_value=self.database)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    async def test_callbacks_snapshot_independent_options_and_disable_mentions(self):
        first, second = row("first", ["A", "B"]), row("second", ["C"], id=2)
        self.database.list_commands.return_value = [first, second]
        cog = DatabaseCommandsCog(self.bot, "mysql+pymysql://unused/scratch")
        await self.bot.add_cog(cog)
        self.factory.assert_called_once_with("mysql+pymysql://unused/scratch")
        first.options[:] = ["Changed"]
        second.options = ["Changed"]
        self.database.list_commands.return_value = []
        for name, expected in [("first", ("A", "B")), ("second", ("C",))]:
            command = self.bot.tree.get_command(name)
            self.assertEqual(command.parameters, [])
            self.assertEqual(command.description, "Description")
            with patch("cogs.database_commands.random.choice", side_effect=lambda options: options[-1]) as choice:
                interaction = AsyncMock()
                await command.callback(interaction)
            choice.assert_called_once_with(expected)
            interaction.response.send_message.assert_awaited_once()
            args, kwargs = interaction.response.send_message.call_args
            self.assertEqual(args, (expected[-1],))
            for flag in ("everyone", "users", "roles", "replied_user"):
                self.assertFalse(getattr(kwargs["allowed_mentions"], flag))
        self.database.list_commands.assert_called_once_with()

    async def test_invalid_rows_and_static_conflicts_do_not_block_valid_commands(self):
        async def callback(interaction: discord.Interaction):
            pass

        static = app_commands.Command(name="ping", description="Static", callback=callback)
        self.bot.tree.add_command(static)
        invalid = [
            row("ping", ["No"]),
            row("broken", '["legacy JSON string"]'),
            row("empty", []),
            row("bad name", ["Yes"]),
            row("blank", [" "]),
            row("description", ["Yes"], description=""),
            row("number", [1]),
        ]
        self.database.list_commands.return_value = [*invalid, row("valid", ["Yes"])]
        cog = DatabaseCommandsCog(self.bot)
        with self.assertLogs("cogs.database_commands", level="ERROR") as logs:
            await self.bot.add_cog(cog)
        self.assertEqual(len(logs.records), len(invalid))
        self.assertIs(self.bot.tree.get_command("ping"), static)
        self.assertEqual({command.name for command in self.bot.tree.get_commands()}, {"ping", "valid"})
        await self.bot.remove_cog(cog.qualified_name)
        self.assertIs(self.bot.tree.get_command("ping"), static)
        self.database.close.assert_called_once_with()

    async def test_unload_reload_removes_development_copies_and_reads_fresh_rows(self):
        self.database.list_commands.return_value = [row("old", ["Old"])]
        cog = DatabaseCommandsCog(self.bot, development_guild_id=123)
        await self.bot.add_cog(cog)
        guild = discord.Object(id=123)
        self.bot.tree.copy_global_to(guild=guild)
        self.assertIs(self.bot.tree.get_command("old", guild=guild), self.bot.tree.get_command("old"))
        await self.bot.remove_cog(cog.qualified_name)
        self.assertIsNone(self.bot.tree.get_command("old"))
        self.assertIsNone(self.bot.tree.get_command("old", guild=guild))
        self.database.close.assert_called_once_with()
        replacement = Mock(spec=CommandDatabase)
        replacement.list_commands.return_value = [row("new", ["New"])]
        self.factory.return_value = replacement
        reloaded = DatabaseCommandsCog(self.bot, development_guild_id=123)
        await self.bot.add_cog(reloaded)
        replacement.list_commands.assert_called_once_with()
        self.assertIsNotNone(self.bot.tree.get_command("new"))
        self.assertIsNone(self.bot.tree.get_command("old"))
        await self.bot.remove_cog(reloaded.qualified_name)
        replacement.close.assert_called_once_with()

    async def test_unload_preserves_commands_replaced_by_another_owner(self):
        self.database.list_commands.return_value = [row("owned", ["Old"])]
        cog = DatabaseCommandsCog(self.bot, development_guild_id=123)
        await self.bot.add_cog(cog)

        async def callback(interaction: discord.Interaction):
            pass

        replacement = app_commands.Command(name="owned", description="Replacement", callback=callback)
        guild = discord.Object(id=123)
        self.bot.tree.add_command(replacement, override=True)
        self.bot.tree.add_command(replacement, guild=guild)
        await self.bot.remove_cog(cog.qualified_name)
        self.assertIs(self.bot.tree.get_command("owned"), replacement)
        self.assertIs(self.bot.tree.get_command("owned", guild=guild), replacement)
        self.assertEqual(cog._registered, [])
        self.database.close.assert_called_once_with()

    async def test_database_closed_when_load_fails(self):
        failure = OperationalError("SELECT", {}, Exception("unavailable"))
        self.database.list_commands.side_effect = failure
        cog = DatabaseCommandsCog(self.bot)
        with self.assertRaises(OperationalError) as raised:
            await self.bot.add_cog(cog)
        self.assertIs(raised.exception, failure)
        self.database.close.assert_called_once_with()
        self.assertIsNone(self.bot.get_cog(cog.qualified_name))
        self.assertEqual(self.bot.tree.get_commands(), [])


if __name__ == "__main__":
    unittest.main()
