"""Compile the real Alembic revision offline; no engine or network is needed."""

import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def migration_config(output=None):
    # Avoid fileConfig and global logging changes while executing the real env.py.
    config = Config(output_buffer=output)
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config


class OfflineMigrationTests(unittest.TestCase):
    def compile_migration(self, action, revision):
        output = io.StringIO()
        with (
            patch.dict("os.environ", {"DATABASE_URL": "mysql+pymysql://dummy:private-secret@invalid/scratch"}),
            patch("database_settings.load_dotenv"),
            patch("database_settings.create_database_engine") as engine,
        ):
            action(migration_config(output), revision, sql=True)
        engine.assert_not_called()
        sql = output.getvalue()
        self.assertNotIn("private-secret", sql)
        self.assertNotIn("dummy:", sql)
        return sql

    def test_upgrade_emits_mysql_schema_and_revision(self):
        sql = self.compile_migration(command.upgrade, "head")
        for fragment in (
            "CREATE TABLE random_commands",
            "id INTEGER NOT NULL AUTO_INCREMENT",
            "created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)",
            "updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)",
            "command_name VARCHAR(32) NOT NULL",
            "description VARCHAR(100) NOT NULL",
            "options JSON NOT NULL",
            "CONSTRAINT pk_random_commands PRIMARY KEY (id)",
            "CONSTRAINT uq_random_commands_command_name UNIQUE (command_name)",
            "CHARSET=utf8mb4",
            "COLLATE utf8mb4_bin",
            "INSERT INTO alembic_version",
            "20261019_0001",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, sql)

    def test_downgrade_emits_table_drop_and_removes_revision(self):
        sql = self.compile_migration(command.downgrade, "head:base")
        self.assertIn("DROP TABLE random_commands", sql)
        self.assertIn("DELETE FROM alembic_version", sql)
        self.assertIn("20261019_0001", sql)
        self.assertNotIn("CREATE TABLE random_commands", sql)


if __name__ == "__main__":
    unittest.main()
