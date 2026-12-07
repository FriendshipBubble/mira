"""Offline validation, configuration, ORM, SQL compilation and serialization tests."""

import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateTable

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import database
import database_settings
from models import Base, RandomCommand


class ValidationTests(unittest.TestCase):
    def test_invalid_definitions(self):
        cases = [
            ("", "Description", ["Yes"]),
            ("bad name", "Description", ["Yes"]),
            ("UPPERCASE", "Description", ["Yes"]),
            ("x" * 33, "Description", ["Yes"]),
            ("valid", "", ["Yes"]),
            ("valid", "   ", ["Yes"]),
            ("valid", "x" * 101, ["Yes"]),
            ("valid", "Description", []),
            ("valid", "Description", None),
            ("valid", "Description", '["Yes"]'),
            ("valid", "Description", ("Yes",)),
            ("valid", "Description", {"option": "Yes"}),
            ("valid", "Description", [1]),
            ("valid", "Description", [None]),
            ("valid", "Description", ["Yes", ""]),
            ("valid", "Description", [" \n\t"]),
            ("valid", "Description", ["x" * 2001]),
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises((ValueError, TypeError)):
                database.validate_definition(*args)

    def test_valid_unicode_boundaries_and_immutable_snapshot(self):
        options = ["Ja 🌈", "  Nee  ", "x" * 2000]
        result = database.validate_definition("antwoord", "é" * 100, options)
        self.assertEqual(result, tuple(options))
        options.clear()
        self.assertEqual(result[0], "Ja 🌈")
        self.assertEqual(database.validate_definition("x" * 32, "D", ["Y"]), ("Y",))
        self.assertEqual(database.validate_definition("答案", "Unicode", ["是"]), ("是",))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        dotenv = patch("database_settings.load_dotenv")
        dotenv.start()
        self.addCleanup(dotenv.stop)
        environment = patch.dict("os.environ", {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_mysql_url_preserves_credentials_and_forces_utf8mb4(self):
        value = "mysql+pymysql://user:private%40password@localhost:3307/scratch?charset=latin1&ssl=true"
        url = database_settings.get_database_url(value)
        self.assertEqual(url.drivername, "mysql+pymysql")
        self.assertEqual(url.database, "scratch")
        self.assertEqual(url.password, "private@password")
        self.assertEqual(url.port, 3307)
        self.assertEqual(dict(url.query), {"charset": "utf8mb4", "ssl": "true"})
        self.assertNotIn("private", str(url))

    def test_environment_url_and_explicit_precedence(self):
        with patch.dict("os.environ", {"DATABASE_URL": "mysql+pymysql://unused/environment"}):
            self.assertEqual(database_settings.get_database_url().database, "environment")
            self.assertEqual(database_settings.get_database_url("mysql+pymysql://unused/explicit").database, "explicit")

    def test_invalid_urls_never_expose_credentials(self):
        values = [
            None,
            "not-a-url-private-secret",
            "mysql+pymysql://user:private-secret@host:notaport/scratch",
            "sqlite:///private-secret",
            "mysql://user:private-secret@host/scratch",
            "postgresql://user:private-secret@host/scratch",
            "mysql+pymysql://user:private-secret@host",
        ]
        for value in values:
            with self.subTest(value=value), self.assertRaises(ValueError) as raised:
                database_settings.get_database_url(value)
            self.assertNotIn("private-secret", str(raised.exception))
            self.assertNotIn("user:", str(raised.exception))

    def test_engine_security_and_connection_settings(self):
        with patch("database_settings.create_engine") as create_engine:
            engine = database_settings.create_database_engine("mysql+pymysql://unused/scratch")
        self.assertIs(engine, create_engine.return_value)
        args, kwargs = create_engine.call_args
        self.assertEqual(args[0].drivername, "mysql+pymysql")
        self.assertEqual(args[0].query["charset"], "utf8mb4")
        self.assertEqual(
            kwargs,
            {
                "pool_pre_ping": True,
                "pool_recycle": 1800,
                "hide_parameters": True,
                "connect_args": {"init_command": "SET time_zone = '+00:00'", "connect_timeout": 10},
            },
        )


class MetadataTests(unittest.TestCase):
    def test_shared_orm_metadata_and_mysql_ddl(self):
        table = RandomCommand.__table__
        self.assertIs(table.metadata, Base.metadata)
        self.assertEqual(set(Base.metadata.tables), {"random_commands"})
        self.assertEqual(
            list(table.columns.keys()), ["id", "created_at", "updated_at", "command_name", "description", "options"]
        )
        self.assertTrue(all(not column.nullable for column in table.columns))
        self.assertEqual([column.name for column in table.primary_key], ["id"])
        self.assertTrue(table.c.id.autoincrement)
        self.assertEqual(table.c.command_name.type.length, 32)
        self.assertEqual(table.c.description.type.length, 100)
        self.assertIsInstance(table.c.options.type, sa.JSON)
        for column in (table.c.created_at, table.c.updated_at):
            self.assertIsInstance(column.type, mysql.DATETIME)
            self.assertEqual(column.type.fsp, 6)
        self.assertIsInstance(table.c.updated_at.server_onupdate, sa.FetchedValue)
        ddl = str(CreateTable(table).compile(dialect=mysql.dialect()))
        for fragment in (
            "PRIMARY KEY (id)",
            "CONSTRAINT uq_random_commands_command_name UNIQUE (command_name)",
            "AUTO_INCREMENT",
            "DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)",
            "ON UPDATE CURRENT_TIMESTAMP(6)",
            "options JSON NOT NULL",
            "CHARSET=utf8mb4",
            "COLLATE utf8mb4_bin",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, ddl)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        factory = patch("database.create_database_engine")
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        self.database = database.CommandDatabase("mysql+pymysql://unused/scratch")
        self.engine = self.factory.return_value
        self.connection = self.engine.begin.return_value.__enter__.return_value

    def test_constructor_and_close_dispose_engine(self):
        self.factory.assert_called_once_with("mysql+pymysql://unused/scratch")
        self.database.close()
        self.engine.dispose.assert_called_once_with()

    def test_upsert_compiles_mysql_duplicate_key_update_without_client_timestamps(self):
        self.database.set_command("answer", "Omschrijving 🌈", ["Ja", "Nee"])
        statement = self.connection.execute.call_args.args[0]
        compiled = statement.compile(dialect=mysql.dialect())
        sql = str(compiled)
        self.assertIn("INSERT INTO random_commands (command_name, description, options)", sql)
        self.assertIn("ON DUPLICATE KEY UPDATE description = VALUES(description), options = VALUES(options)", sql)
        self.assertEqual(
            compiled.params,
            {"command_name": "answer", "description": "Omschrijving 🌈", "options": ["Ja", "Nee"]},
        )
        self.assertNotIn("created_at", sql)
        self.assertNotIn("updated_at", sql)
        self.engine.begin.return_value.__exit__.assert_called_once_with(None, None, None)

    def test_invalid_write_does_not_open_transaction(self):
        with self.assertRaises(ValueError):
            self.database.set_command("valid", "Description", [])
        self.engine.begin.assert_not_called()

    def test_list_queries_orm_rows_ordered_by_id_and_closes_session(self):
        rows = [RandomCommand(id=1, command_name="a", description="A", options=["A"])]
        with patch("database.Session") as session_factory:
            session = session_factory.return_value.__enter__.return_value
            session.scalars.return_value = iter(rows)
            result = self.database.list_commands()
        self.assertEqual(result, rows)
        self.assertIs(result[0], rows[0])
        session_factory.assert_called_once_with(self.engine)
        statement = session.scalars.call_args.args[0]
        self.assertIs(statement.column_descriptions[0]["entity"], RandomCommand)
        self.assertIn("ORDER BY random_commands.id", str(statement.compile(dialect=mysql.dialect())))
        session_factory.return_value.__exit__.assert_called_once_with(None, None, None)

    def test_delete_binds_name_instead_of_interpolating(self):
        name = "x' OR 1=1 --"
        self.database.delete_command(name)
        statement = self.connection.execute.call_args.args[0]
        compiled = statement.compile(dialect=mysql.dialect())
        self.assertIn("DELETE FROM random_commands WHERE random_commands.command_name = %s", str(compiled))
        self.assertNotIn(name, str(compiled))
        self.assertEqual(list(compiled.params.values()), [name])
        self.engine.begin.return_value.__exit__.assert_called_once_with(None, None, None)

    def test_list_without_options_excludes_json_from_query(self):
        with patch("database.Session") as session_factory:
            session = session_factory.return_value.__enter__.return_value
            session.scalars.return_value = iter([])
            self.assertEqual(self.database.list_commands(include_options=False), [])
        statement = session.scalars.call_args.args[0]
        sql = str(statement.compile(dialect=mysql.dialect()))
        self.assertNotIn("random_commands.options", sql)
        for column in ("id", "created_at", "updated_at", "command_name", "description"):
            self.assertIn(f"random_commands.{column}", sql)
        self.assertIn("ORDER BY random_commands.id", sql)
        session_factory.return_value.__exit__.assert_called_once_with(None, None, None)

    def test_write_error_propagates_through_transaction_context(self):
        failure = OperationalError("SQL", {}, Exception("offline"))
        self.connection.execute.side_effect = failure
        with self.assertRaises(OperationalError) as raised:
            self.database.set_command("answer", "Description", ["Yes"])
        self.assertIs(raised.exception, failure)
        args = self.engine.begin.return_value.__exit__.call_args.args
        self.assertIs(args[0], OperationalError)
        self.assertIs(args[1], failure)


class SerializationTests(unittest.TestCase):
    def test_summary_does_not_access_options(self):
        class SummaryRow:
            id = 7
            created_at = datetime(2026, 10, 19)
            updated_at = datetime(2026, 10, 19)
            command_name = "answer"
            description = "An answer"

            @property
            def options(self):
                raise AssertionError("Summary must not load options")

        self.assertEqual(
            database.serialize_command(SummaryRow(), include_options=False),
            {
                "id": 7,
                "created_at": "2026-10-19T00:00:00Z",
                "updated_at": "2026-10-19T00:00:00Z",
                "command_name": "answer",
                "description": "An answer",
            },
        )

    def test_serializes_native_options_unicode_and_utc_timestamps(self):
        row = RandomCommand(
            id=7,
            created_at=datetime(2026, 10, 19, 1, 2, 3, 123456),
            updated_at=datetime(2026, 10, 19, 4, 5, 6),
            command_name="antwoord",
            description="Een antwoord 🌈",
            options=["Ja", "是"],
        )
        self.assertEqual(
            database.serialize_command(row),
            {
                "id": 7,
                "created_at": "2026-10-19T01:02:03.123456Z",
                "updated_at": "2026-10-19T04:05:06Z",
                "command_name": "antwoord",
                "description": "Een antwoord 🌈",
                "options": ["Ja", "是"],
            },
        )
        self.assertIsNone(row.created_at.tzinfo)


if __name__ == "__main__":
    unittest.main()
