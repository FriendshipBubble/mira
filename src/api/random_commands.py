"""Discord-admin-only CRUD for persisted slash-command definitions."""

from collections.abc import Iterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from api.auth import discord_authorization_wrapper
from database import CommandDatabase, serialize_command, validate_definition

require_discord_admin = discord_authorization_wrapper(require_admin=True)
router = APIRouter(
    prefix="/admin/random-commands",
    tags=["Random command administration"],
    dependencies=[Depends(require_discord_admin)],
)


class CommandDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command_name: StrictStr = Field(min_length=1, max_length=32)
    description: StrictStr = Field(min_length=1, max_length=100)
    options: list[StrictStr] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_command(self):
        validate_definition(self.command_name, self.description, self.options)
        return self


class CommandPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command_name: StrictStr | None = Field(default=None, min_length=1, max_length=32)
    description: StrictStr | None = Field(default=None, min_length=1, max_length=100)
    options: list[StrictStr] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_changes(self):
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        if any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Command fields cannot be null")
        validate_definition(
            self.command_name if self.command_name is not None else "placeholder",
            self.description if self.description is not None else "Placeholder",
            self.options if self.options is not None else ["Placeholder"],
        )
        return self


class CommandResponse(CommandDefinition):
    id: int
    # ISO 8601 UTC timestamps.
    created_at: str
    updated_at: str


class CommandSummary(BaseModel):
    id: int
    created_at: str
    updated_at: str
    command_name: str
    description: str


def get_command_database() -> Iterator[CommandDatabase]:
    database = None
    try:
        database = CommandDatabase()
        yield database
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="A command with that name already exists") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Command database is unavailable") from exc
    except ValueError as exc:
        # Missing/invalid database configuration must not expose credentials.
        raise HTTPException(status_code=503, detail="Command database is not configured correctly") from exc
    finally:
        if database is not None:
            database.close()


Database = Annotated[CommandDatabase, Depends(get_command_database)]
CommandID = Annotated[int, Path(gt=0)]


def require_command(row):
    if row is None:
        raise HTTPException(status_code=404, detail="Command not found")
    return serialize_command(row)


@router.get("", response_model=list[CommandSummary])
def list_definitions(database: Database):
    return [serialize_command(row, include_options=False) for row in database.list_commands(include_options=False)]


@router.post("", response_model=CommandResponse, status_code=status.HTTP_201_CREATED)
def create_definition(payload: CommandDefinition, database: Database, response: Response):
    row = database.create_command(payload.command_name, payload.description, payload.options)
    response.headers["Location"] = f"/admin/random-commands/{row.id}"
    return serialize_command(row)


@router.get("/{command_id}", response_model=CommandResponse)
def get_definition(command_id: CommandID, database: Database):
    return require_command(database.get_command_by_id(command_id))


@router.put("/{command_id}", response_model=CommandResponse)
def replace_definition(command_id: CommandID, payload: CommandDefinition, database: Database):
    return require_command(database.update_command(command_id, payload.model_dump()))


@router.patch("/{command_id}", response_model=CommandResponse)
def patch_definition(command_id: CommandID, payload: CommandPatch, database: Database):
    return require_command(database.update_command(command_id, payload.model_dump(exclude_unset=True)))


@router.delete("/{command_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_definition(command_id: CommandID, database: Database):
    if not database.delete_command_by_id(command_id):
        raise HTTPException(status_code=404, detail="Command not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
