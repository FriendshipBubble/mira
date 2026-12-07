from contextlib import asynccontextmanager

from fastapi import FastAPI

from api.audit import DiscordAuditMiddleware
from api.cogs import router as cogs_router
from api.message_logs import router as message_logs_router
from api.random_commands import router as random_commands_router
from api.routes import router as api_router
from bot_runtime import start_bot_task, stop_bot_task


@asynccontextmanager
async def lifespan(app: FastAPI):
    await start_bot_task()
    try:
        yield
    finally:
        await stop_bot_task()


app = FastAPI(lifespan=lifespan)
app.add_middleware(DiscordAuditMiddleware)
app.include_router(api_router)
app.include_router(random_commands_router)
app.include_router(cogs_router)
app.include_router(message_logs_router)
