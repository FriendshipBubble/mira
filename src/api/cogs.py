"""Admin-only operations on already loaded Discord extensions."""

import asyncio
import logging
import re
from typing import Annotated

import discord
from discord.ext import commands
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel

from api.auth import discord_authorization_wrapper
from config import DISCORD_ADMIN_GUILD_ID, DISCORD_COMMAND_GUILD_ID, LOCAL_DEBUG

logger = logging.getLogger(__name__)
reload_lock = asyncio.Lock()
COG_NAME_PATTERN = r"^(?:cogs\.)?[a-z][a-z0-9_]*$"
router = APIRouter(
    prefix="/admin/cogs",
    tags=["Cog administration"],
    dependencies=[Depends(discord_authorization_wrapper(require_admin=True))],
)


def get_bot():
    from bot_runtime import bot

    return bot


class ReloadResponse(BaseModel):
    extension: str
    reloaded: bool
    synced: bool
    scope: str | None
    guild_id: int | None
    command_count: int | None


class CogResponse(BaseModel):
    name: str
    extension: str
    reload_url: str


@router.get("", response_model=list[CogResponse])
async def list_cogs(bot: Annotated[commands.Bot, Depends(get_bot)]):
    async with reload_lock:
        if bot.is_closed() or not bot.is_ready():
            raise HTTPException(status_code=503, detail="Discord bot is not ready")
        return [
            CogResponse(
                name=extension.removeprefix("cogs."),
                extension=extension,
                reload_url=f"/admin/cogs/{extension.removeprefix('cogs.')}/reload",
            )
            for extension in sorted(bot.extensions)
            if extension.startswith("cogs.") and len(extension) <= 100 and re.fullmatch(COG_NAME_PATTERN, extension)
        ]


@router.post("/{cog_name}/reload", response_model=ReloadResponse)
async def reload_cog(
    cog_name: Annotated[str, Path(pattern=COG_NAME_PATTERN, max_length=100)],
    bot: Annotated[commands.Bot, Depends(get_bot)],
    sync_commands: Annotated[bool, Query(description="Sync the command tree to Discord after reloading")] = True,
):
    extension = cog_name if cog_name.startswith("cogs.") else f"cogs.{cog_name}"
    async with reload_lock:
        if bot.is_closed() or not bot.is_ready():
            raise HTTPException(status_code=503, detail="Discord bot is not ready")
        # Do not permit arbitrary module imports or loading previously unloaded code.
        if extension not in bot.extensions:
            raise HTTPException(status_code=404, detail="Cog extension is not loaded")
        try:
            await bot.reload_extension(extension)
        except commands.ExtensionError as exc:
            logger.exception("Failed to reload extension %s", extension)
            raise HTTPException(status_code=500, detail="Cog reload failed; check server logs") from exc

        # Always refresh local copies, even without a Discord API sync. Otherwise
        # existing guild commands can still point at callbacks from the old cog.
        guild = None
        if LOCAL_DEBUG:
            guild = discord.Object(id=int(DISCORD_COMMAND_GUILD_ID or DISCORD_ADMIN_GUILD_ID))
            bot.tree.copy_global_to(guild=guild)
        count = None
        if sync_commands:
            try:
                synced = await bot.tree.sync(guild=guild)
                count = len(synced)
            except discord.DiscordException as exc:
                logger.exception("Cog %s reloaded but Discord command sync failed", extension)
                raise HTTPException(
                    status_code=502,
                    detail={"message": "Cog reloaded, but Discord command sync failed", "reloaded": True},
                ) from exc
        logger.info("Reloaded extension %s (sync_commands=%s)", extension, sync_commands)
        return ReloadResponse(
            extension=extension,
            reloaded=True,
            synced=sync_commands,
            scope=("guild" if guild else "global") if sync_commands else None,
            guild_id=guild.id if guild else None,
            command_count=count,
        )
