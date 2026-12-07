"""MySQL storage for random-response commands."""

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.orm import Session, defer

from database_settings import create_database_engine
from models import RandomCommand


def validate_options(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("Options must be a non-empty JSON list of strings")
    if any(not isinstance(option, str) or not option.strip() or len(option) > 2000 for option in value):
        raise ValueError("Each option must be a non-blank string of at most 2000 characters")
    return tuple(value)


def validate_definition(name: str, description: str, options: object) -> tuple[str, ...]:
    # Use discord.py's own Unicode-aware slash-command name validation.
    from discord import app_commands

    async def callback(interaction):
        pass

    app_commands.Command(name=name, description=description, callback=callback)
    if not description.strip() or len(description) > 100:
        raise ValueError("Description must contain 1–100 characters")
    return validate_options(options)


class CommandDatabase:
    def __init__(self, database_url: str | None = None):
        self.engine = create_database_engine(database_url)

    def close(self) -> None:
        self.engine.dispose()

    def list_commands(self, *, include_options: bool = True) -> list[RandomCommand]:
        statement = sa.select(RandomCommand).order_by(RandomCommand.id)
        if not include_options:
            statement = statement.options(defer(RandomCommand.options, raiseload=True))
        with Session(self.engine) as session:
            return list(session.scalars(statement))

    def get_command_by_id(self, command_id: int) -> RandomCommand | None:
        with Session(self.engine) as session:
            return session.get(RandomCommand, command_id)

    def create_command(self, name: str, description: str, options: list[str]) -> RandomCommand:
        validate_definition(name, description, options)
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            row = RandomCommand(command_name=name, description=description, options=options)
            session.add(row)
            session.flush()
            session.refresh(row)
        return row

    def update_command(self, command_id: int, changes: dict) -> RandomCommand | None:
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            row = session.get(RandomCommand, command_id, with_for_update=True)
            if row is None:
                return None
            validate_definition(
                changes.get("command_name", row.command_name),
                changes.get("description", row.description),
                changes.get("options", row.options),
            )
            for key in ("command_name", "description", "options"):
                if key in changes:
                    setattr(row, key, changes[key])
            session.flush()
            session.refresh(row)
        return row

    def delete_command_by_id(self, command_id: int) -> bool:
        with self.engine.begin() as connection:
            result = connection.execute(sa.delete(RandomCommand).where(RandomCommand.id == command_id))
            return result.rowcount > 0

    def set_command(self, name: str, description: str, options: list[str]) -> None:
        validate_definition(name, description, options)
        statement = insert(RandomCommand).values(command_name=name, description=description, options=options)
        statement = statement.on_duplicate_key_update(
            description=statement.inserted.description, options=statement.inserted.options
        )
        with self.engine.begin() as connection:
            connection.execute(statement)

    def delete_command(self, name: str) -> None:
        with self.engine.begin() as connection:
            connection.execute(sa.delete(RandomCommand).where(RandomCommand.command_name == name))


def serialize_command(row: RandomCommand, *, include_options: bool = True) -> dict:
    def timestamp(value: datetime) -> str:
        return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")

    result = {
        "id": row.id,
        "created_at": timestamp(row.created_at),
        "updated_at": timestamp(row.updated_at),
        "command_name": row.command_name,
        "description": row.description,
    }
    if include_options:
        result["options"] = row.options
    return result
