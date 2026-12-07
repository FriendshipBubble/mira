import os

from dotenv import load_dotenv

load_dotenv()

APP_ENV = os.getenv("APP_ENV", "local").strip().lower()
LOCAL_DEBUG = APP_ENV in {"local", "development", "dev"}
SYNC_COMMANDS = os.getenv("SYNC_COMMANDS", "false" if LOCAL_DEBUG else "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
CLEAR_GLOBAL_COMMANDS = os.getenv("CLEAR_GLOBAL_COMMANDS", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID", "1471581581746634959"))
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET")
DISCORD_REDIRECT_URI = os.getenv("DISCORD_REDIRECT_URI", "http://127.0.0.1:8000/oauth/discord/callback")
DISCORD_OAUTH_SCOPES = os.getenv("DISCORD_OAUTH_SCOPES", "identify guilds guilds.members.read")
DISCORD_ADMIN_GUILD_ID = os.getenv("DISCORD_ADMIN_GUILD_ID")
DISCORD_COMMAND_GUILD_ID = os.getenv("DISCORD_COMMAND_GUILD_ID")
DISCORD_REPORT_CHANNEL_ID = os.getenv("DISCORD_REPORT_CHANNEL_ID")
DISCORD_ALLOWED_ROLE_ID = os.getenv("DISCORD_ALLOWED_ROLE_ID")
DISCORD_AUTH_COOKIE_NAME = os.getenv("DISCORD_AUTH_COOKIE_NAME", "discord_access_token")

# Shared MySQL database. Validated when the database cog connects.
DATABASE_URL = os.getenv("DATABASE_URL")

# Optional RabbitMQ broker for the message/emoji log; the logger cog stays idle when unset.
RABBITMQ_URL = os.getenv("RABBITMQ_URL")
MESSAGE_LOG_BUFFER_SIZE = int(os.getenv("MESSAGE_LOG_BUFFER_SIZE", "10000"))

# Optional legacy machine credential; user-facing API routes require Discord OAuth.
SERVICE_API_KEY = os.getenv("SERVICE_API_KEY")

ADMINISTRATOR_PERMISSION = 0x00000008

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing. Set it in your environment or .env file.")

if not DISCORD_ADMIN_GUILD_ID:
    raise RuntimeError("DISCORD_ADMIN_GUILD_ID is missing. Set it in your environment or .env file.")

