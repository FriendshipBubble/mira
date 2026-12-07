"""Destructive integration test: TEST_DATABASE_URL MUST be a dedicated scratch database.

CI must explicitly provide TEST_DATABASE_URL using mysql+pymysql. This test drops
and recreates migrated tables, then restores the scratch schema to base during
cleanup even after failure. Never use a shared or production database.
DATABASE_URL is never a target or fallback: it is temporarily overridden with
the explicit TEST_DATABASE_URL for Alembic and restored afterwards. Without
TEST_DATABASE_URL, all live database work is skipped.
"""

import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from database import CommandDatabase
from database_settings import get_database_url

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set; requires a dedicated MySQL scratch database")
class MySQLIntegrationTests(unittest.TestCase):
    def test_migrations_crud_server_timestamps_and_metadata_parity(self):
        # Prevent unrelated local dotenv settings from influencing migrations.
        with (
            patch.dict(os.environ, {"DATABASE_URL": TEST_DATABASE_URL}),
            patch("database_settings.load_dotenv"),
        ):
            url = get_database_url(TEST_DATABASE_URL)
            self.assertEqual(url.drivername, "mysql+pymysql")
            config = Config()
            config.set_main_option("script_location", str(ROOT / "migrations"))
            database = CommandDatabase(TEST_DATABASE_URL)
            try:
                command.downgrade(config, "base")
                command.upgrade(config, "head")
                self.assertEqual(database.list_commands(), [])
                database.set_command("antwoord", "Omschrijving 🌈", ["Ja 🌈", "是", "Nee"])
                first = database.list_commands()[0]
                self.assertEqual(first.options, ["Ja 🌈", "是", "Nee"])
                self.assertEqual(first.description, "Omschrijving 🌈")
                self.assertIsInstance(first.created_at, datetime)
                self.assertIsInstance(first.updated_at, datetime)
                self.assertIsNone(first.created_at.tzinfo)
                self.assertGreater(first.id, 0)

                # Set a past timestamp instead of sleeping: raw SQL must invoke
                # the server ON UPDATE clause, not a Python ORM hook.
                old = datetime(2000, 1, 1)
                with database.engine.begin() as connection:
                    connection.execute(
                        sa.text("UPDATE random_commands SET updated_at = :old WHERE id = :id"),
                        {"old": old, "id": first.id},
                    )
                self.assertEqual(database.list_commands()[0].updated_at, old)
                with database.engine.begin() as connection:
                    connection.execute(
                        sa.text("UPDATE random_commands SET description = :description WHERE id = :id"),
                        {"description": "Raw SQL 🌈", "id": first.id},
                    )
                raw_updated = database.list_commands()[0]
                self.assertGreater(raw_updated.updated_at, old)
                self.assertEqual(raw_updated.created_at, first.created_at)
                self.assertEqual(raw_updated.description, "Raw SQL 🌈")

                with database.engine.begin() as connection:
                    connection.execute(
                        sa.text("UPDATE random_commands SET updated_at = :old WHERE id = :id"),
                        {"old": old, "id": first.id},
                    )
                database.set_command("antwoord", "Bijgewerkt", ["Misschien 🤔", "否"])
                updated = database.list_commands()[0]
                self.assertEqual(updated.id, first.id)
                self.assertEqual(updated.created_at, first.created_at)
                self.assertGreater(updated.updated_at, old)
                self.assertEqual(updated.options, ["Misschien 🤔", "否"])
                self.assertEqual(updated.description, "Bijgewerkt")

                database.set_command("tweede", "Tweede", ["Twee"])
                rows = database.list_commands()
                self.assertEqual([row.command_name for row in rows], ["antwoord", "tweede"])
                command.upgrade(config, "head")
                self.assertEqual([row.id for row in database.list_commands()], [row.id for row in rows])
                command.check(config)

                database.delete_command("antwoord")
                database.delete_command("missing")
                self.assertEqual([row.command_name for row in database.list_commands()], ["tweede"])
                database.delete_command("tweede")
                self.assertEqual(database.list_commands(), [])

                # The frontend CRUD API uses these ID-based methods rather than
                # the name-based upsert/delete operations.
                created = database.create_command("api", "Created via API", ["One"])
                self.assertEqual(database.get_command_by_id(created.id).options, ["One"])
                renamed = database.update_command(created.id, {"command_name": "renamed", "options": ["Two"]})
                self.assertEqual(renamed.id, created.id)
                self.assertEqual(renamed.command_name, "renamed")
                self.assertEqual(renamed.description, "Created via API")
                self.assertEqual(renamed.options, ["Two"])
                self.assertEqual(renamed.created_at, created.created_at)
                self.assertTrue(database.delete_command_by_id(created.id))
                self.assertFalse(database.delete_command_by_id(created.id))
                self.assertIsNone(database.get_command_by_id(created.id))
                self.assertIsNone(database.update_command(created.id, {"description": "Missing"}))

                command.downgrade(config, "base")
                self.assertFalse(sa.inspect(database.engine).has_table("random_commands"))
            finally:
                try:
                    command.downgrade(config, "base")
                finally:
                    database.close()


if __name__ == "__main__":
    unittest.main()
