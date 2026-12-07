# Mira Bot Local Run Guide

This project runs a FastAPI app and a `discord.py` bot in the same process.

## 1) Prerequisites

- Python 3.12+
- A Discord bot token
- Bot invited to your server with:
  - `bot` scope
  - `applications.commands` scope
  - Send Messages permission in the target channel

## 2) Create and activate virtual environment

From the `mira` folder:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 3) Configure environment variables with .env

Create a `.env` file in the `mira` folder:

```bash
cp .env.example .env
```

Then edit `.env` and set values:

```dotenv
DISCORD_TOKEN=your_bot_token
DISCORD_CHANNEL_ID=your_channel_id
DISCORD_CLIENT_ID=your_discord_app_client_id
DISCORD_CLIENT_SECRET=your_discord_app_client_secret
DISCORD_REDIRECT_URI=http://127.0.0.1:8000/oauth/discord/callback
DISCORD_OAUTH_SCOPES=identify guilds guilds.members.read
DISCORD_ADMIN_GUILD_ID=your_server_guild_id
DISCORD_REPORT_CHANNEL_ID=your_moderation_channel_id
# DISCORD_ALLOWED_ROLE_ID=your_allowed_role_id
```

Notes:
- Local runs default to `APP_ENV=local`, which enables verbose Discord and slash-command diagnostics. Set `APP_ENV=production` when running outside the local Compose configuration.
- Local runs skip slash-command syncing by default, preventing every reload from making another Discord API request. To register or update commands during development, temporarily set `SYNC_COMMANDS=true` in `.env` and restart once; local sync targets `DISCORD_COMMAND_GUILD_ID` (or falls back to `DISCORD_ADMIN_GUILD_ID`) for immediate updates. Set it back to `false` afterward. Production syncs global commands on startup.
- If local guild commands appear alongside older global commands, set both `SYNC_COMMANDS=true` and `CLEAR_GLOBAL_COMMANDS=true` for one startup to remove the global registrations. This is destructive for all servers using the same Discord application, so only do this if that application is not also serving production; set both back to `false` afterward. Discord may take time to stop displaying cached global commands.
- Keep `SYNC_COMMANDS=false` while iterating on non-command code. Discord rate limits are automatic; don't repeatedly restart just to retry a sync.
- `DISCORD_CHANNEL_ID` must be a numeric Discord channel ID.
- `DISCORD_TOKEN` is required and loaded automatically from `.env`.
- For OAuth, add the exact same callback URL (`DISCORD_REDIRECT_URI`) in your Discord Developer Portal app settings.
- `DISCORD_ADMIN_GUILD_ID` is required for protected `/message/` and `/say/` calls.
- `DISCORD_REPORT_CHANNEL_ID` is the channel where `/report` submissions are sent; the bot needs permission to view the channel and send messages/embed links there.
- `DISCORD_OAUTH_SCOPES` should include `identify guilds guilds.members.read`.
- If `DISCORD_ALLOWED_ROLE_ID` is set, protected endpoints allow: admin OR member of that role.
- If `DISCORD_ALLOWED_ROLE_ID` is not set, protected endpoints allow: admin only.

### User identity and API audit logs

`GET /commands` and `POST /commands/{command_name}` use the same Discord OAuth
admin/allowed-role authorization as `/message/`. Send the signed-in user's access
token as `Authorization: Bearer <token>`; `X-API-Key` alone is not accepted.
The frontend no longer needs `SERVICE_API_KEY`, and it is not required for backend startup.
Existing random-command and cog administration routes remain admin-only.

The `mira.audit` logger records verified Discord user IDs/usernames, HTTP methods,
paths, and response status codes for protected API requests, including denied
requests where identity was verified. It never includes bearer tokens, query
strings or request bodies. Retain these server logs if a durable history is needed;
this does not create an audit database. Expired/invalid Discord tokens return 401;
sign in again to obtain a new token. No caller-supplied user ID is trusted.

Successful Discord identity, guild and role lookups are cached per token and
endpoint for 30 seconds (bounded to 512 entries per API process). This avoids
repeating Discord requests on edit → save → list navigation. Permission changes
or token revocation may take up to 30 seconds to be observed; expired cache
entries are never used as fallback if Discord fails. Raw tokens are not cache keys.
Discord rate limits return HTTP 429 with `Retry-After`, not a misleading 403;
wait the indicated interval before retrying. Genuine missing `guilds` scope
returns 403 with instructions to sign out and back in; transport/server failures
return 502. Warning logs include the upstream status/path, not credentials or bodies.

## 4) Start locally

From the `mira` folder:

```bash
uvicorn main:app --app-dir src --reload
```

Expected startup logs include:
- `Loaded cog: cogs.ping`
- `Slash-command sync skipped (set SYNC_COMMANDS=true to sync)` (default local mode)
- `<bot_name> has connected to Discord!`

## 5) Test the bot

### A) Discord slash command

In your server channel, run:

- `/ping`

Expected response:
- `Pong!`

### B) FastAPI endpoint triggers Discord message

Send a local API request:

```bash
curl -X POST http://127.0.0.1:8000/message/ \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message":"Hello from FastAPI"}'
```

You can also pass token as query param (helpful in docs/admin testing):

```bash
curl -X POST "http://127.0.0.1:8000/message/?access_token=YOUR_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message":"Hello from FastAPI"}'
```

Or use the alias endpoint:

```bash
curl -X POST http://127.0.0.1:8000/say/ \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message":"Hello from /say"}'
```

Expected result:
- HTTP `200` response with your JSON payload
- A message appears in the configured Discord channel

Access control behavior:
- The OAuth user must be in `DISCORD_ADMIN_GUILD_ID`.
- The OAuth user must be server owner/admin, or have `DISCORD_ALLOWED_ROLE_ID` if configured.

### C) Test Discord OAuth for API calls

1. Open this URL in your browser:

```text
http://127.0.0.1:8000/oauth/discord/login
```

2. Copy the `authorize_url` value from the JSON response and open it.
3. Approve the Discord consent screen.
4. You will be redirected to `/oauth/discord/callback` and receive token JSON.
  - This callback also sets an HTTP-only cookie used by protected endpoints.
5. Copy `access_token` and test API call:

```bash
curl "http://127.0.0.1:8000/oauth/discord/me?access_token=YOUR_ACCESS_TOKEN"
```

Expected result:
- Your Discord user profile JSON (`id`, `username`, etc.)

### D) Verify server admin authorization

Validate that the OAuth token belongs to an admin in your configured server:

```bash
curl http://127.0.0.1:8000/oauth/discord/check-admin \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN"
```

If you already completed `/oauth/discord/callback` in the same browser session,
you can call `/oauth/discord/check-admin` from FastAPI docs/admin UI without manually
adding `Authorization`, because the cookie is used automatically.

Expected result:
- `{"ok": true, ...}` with user and guild authorization details

## Message and emoji log (RabbitMQ → backend_2_0)

The `message_logger` cog forwards every guild message, message edit, message
deletion (including bulk purges) and reaction add/remove to RabbitMQ. The
separate `../backend_2_0` worker stores them in MySQL. The original content goes
in `discord_messages`, every edited version in `discord_message_edits`, and
deletions in `discord_message_deletions`. See
[backend_2_0/README.md](../backend_2_0/README.md) for the full design, local setup,
example queries and the event contract.

- Set `RABBITMQ_URL` to enable it. If it's unset, the cog logs
  `message logging is disabled` and does nothing.
- Mira never waits on RabbitMQ or MySQL inside `on_message`. Events go into a
  bounded in-memory buffer (`MESSAGE_LOG_BUFFER_SIZE`, default 10000), and a
  background task publishes them with reconnect/backoff. If the buffer fills during
  an outage, new events are dropped and a warning is logged.
- The local `docker-compose.yml` now also runs `rabbitmq` (management UI at
  <http://127.0.0.1:15672>) and names its network `bubble_local`, so the backend's
  Compose project can join it. `RABBITMQ_PASSWORD` is now required in `.env`.
- In production, RabbitMQ is deployed with `backend_2_0`. Point `RABBITMQ_URL` at its
  unique alias (for example `bubble-rabbitmq-prod`).
- The exchange/queue names in `src/event_publisher.py` must match
  `backend_2_0/src/worker/topology.py`.
- `migrations/env.py` ignores tables it doesn't own, so autogenerate never drops
  the backend's log tables from the shared database.

### Read API for the admin panel

The read API is in `src/api/message_logs.py` and `src/message_logs.py`. It is
read-only and **Discord server administrator only**; the allowed role is not
enough, because these routes expose full message contents. Results are always
limited to `DISCORD_ADMIN_GUILD_ID`.

| Method | Endpoint | Result |
| --- | --- | --- |
| GET | `/admin/message-logs/channels?author_id=` | Channels with message/edited/deleted counts and last activity (optionally only one member's) |
| GET | `/admin/message-logs/authors?channel_id=` | Members with message count, latest username, bot flag (optionally only in one channel) |
| GET | `/admin/message-logs/channels/{channel_id}/messages?author_id=&before=&limit=` | Conversation page, optionally only one member |
| GET | `/admin/message-logs/authors/{author_id}/messages?channel_id=&before=&limit=` | One member's messages, optionally in one channel |
| GET | `/admin/message-logs/changes?kind=all\|edited\|deleted&channel_id=&author_id=&before=&limit=` | Only edited and/or deleted messages, optionally in one channel and/or by one member |

Message pages return the newest `limit` messages (default 100, max 200) that are
older than `before`, in chronological order. Each message has its original
`content`, `current_content` (after the latest edit), an `edits` list and a
`deletion` object (or `null`). Use `next_before` to load the previous page.
Snowflake IDs are returned as strings. Channel names come from the bot's cache,
so they are `null` when the bot can't see the channel. Messages that were edited
or deleted but never logged as created (sent before logging started) don't
appear in these views. The SQL is written against the schema owned by
`backend_2_0`; update both when that schema changes.

## MySQL storage and Alembic schema migrations

All application persistence uses MySQL 8.0+ (local Compose provides MySQL 8.4).
SQLAlchemy models share one metadata collection in `src/models.py`; Alembic owns
schema creation and changes. The bot never creates or alters tables on startup.
Future features should add models to this shared metadata and commit a migration.

Set `DATABASE_URL` in `.env`, using a dedicated database and application user:

```dotenv
DATABASE_URL=mysql+pymysql://mira:URL_ENCODED_PASSWORD@127.0.0.1:3306/mira?charset=utf8mb4
```

Use `mysql` as the hostname inside local Compose, or your existing MySQL server's
hostname in production. URL-encode special characters in credentials (for example,
`@` becomes `%40`). Never commit a real URL or put credentials in Alembic config.
The database and MySQL user must already exist; Alembic manages tables within the
database, not MySQL users or database provisioning. MySQL sessions use UTC and
connections use `utf8mb4` for Unicode/emoji support.

### Apply and create migrations

From the project root, after installing the Python dependencies:

```bash
alembic upgrade head
alembic current
alembic history
```

After changing or adding models, generate a new revision against a development
database already upgraded to the current head:

```bash
alembic revision --autogenerate -m "add new feature tables"
alembic upgrade head
alembic check
```

Review generated migrations before committing: renames, data migrations, triggers,
and some MySQL-specific defaults may need manual edits. Do not edit migrations
that have already been deployed; add another revision. `alembic downgrade -1`
reverts the latest revision **and may delete data**. Back up before schema changes;
MySQL DDL is generally nontransactional, so a failed migration may require manual
recovery. Use one migration runner per environment, not one per bot instance.
For separate physical databases, run Alembic once per `DATABASE_URL`; independent
schema histories should have their own Alembic configuration/version directories.

### Local Docker setup

Set `MYSQL_PASSWORD` and `MYSQL_ROOT_PASSWORD` in `.env` and match the application
password in `DATABASE_URL` (hostname `mysql`). Then:

```bash
docker compose up -d mysql rabbitmq
docker compose run --rm mira alembic -c /app/alembic.ini upgrade head
docker compose up -d mira
```

The `mysql_data` named volume persists MySQL data across container replacements.
`docker compose down -v` deletes it. Root credentials are for provisioning only;
the bot uses the separate `MYSQL_USER`. For Python running on the host, change the
URL hostname to `127.0.0.1` and use `MYSQL_PORT` (default `3306`). Initialization
variables apply only when the MySQL volume is empty; changing them later does not
change existing accounts. Production uses an externally managed MySQL server on
the external network and requires its own `DATABASE_URL`. The deployment workflow
runs `alembic upgrade head` before replacing the bot; allow the migration user DDL
permissions, or use a separate migration credential in your deployment process.

### Existing SQLite installations

`DATABASE_PATH` and automatic SQLite schema creation are no longer used. Existing
SQLite files/old `mira_data` Docker volumes are not changed or deleted. Alembic
creates the MySQL schema but does **not** copy rows from SQLite. Export existing
definitions and recreate them with the administration API below (or perform a reviewed data
import) before switching the bot. Keep the old files/volume until verified.

## Database-backed random-response commands

The `database_commands` cog creates slash commands from the MySQL `random_commands`
table. Run `alembic upgrade head` before loading this cog.

| Column | Meaning |
| --- | --- |
| `id` | Auto-incrementing primary key |
| `created_at` | UTC creation timestamp (automatic) |
| `updated_at` | UTC timestamp updated automatically when the definition changes |
| `command_name` | Unique slash-command name, without `/` |
| `description` | Slash-command description (1–100 characters) |
| `options` | Native JSON list of possible response strings |

### Frontend administration API

Manage definitions through the complete CRUD API; there is no database command-line interface. Every endpoint
requires a Discord OAuth user who is the owner or has **Administrator** permission
in `DISCORD_ADMIN_GUILD_ID`. Membership in `DISCORD_ALLOWED_ROLE_ID` alone is not
enough, and `X-API-Key` service authentication is not accepted for these routes.
These are separate from the existing service-only `/commands` execution endpoints.

Use `Authorization: Bearer <discord_access_token>` (recommended), or the existing
HTTP-only OAuth login cookie. Existing `access_token` query authentication also
works, but avoid it because URLs can appear in logs/history. The Discord OAuth
token must include `identify guilds`; permissions are checked on every request.
For a separately hosted frontend, use your backend/reverse proxy to forward the
user token, or configure a narrowly scoped CORS policy separately; no unrestricted
CORS access is enabled by these endpoints.

| Method | Endpoint | Result |
| --- | --- | --- |
| GET | `/admin/random-commands` | List summaries without `options`, ordered by ID |
| POST | `/admin/random-commands` | Create a definition; `201` and `Location` header |
| GET | `/admin/random-commands/{id}` | Get one definition |
| PUT | `/admin/random-commands/{id}` | Replace all editable fields |
| PATCH | `/admin/random-commands/{id}` | Update one or more editable fields |
| DELETE | `/admin/random-commands/{id}` | Delete a definition; empty `204` response |

POST and PUT accept this JSON body (PATCH accepts any nonempty subset):

```json
{
  "command_name": "answer",
  "description": "Get a random answer",
  "options": ["Yes", "No", "Maybe"]
}
```

List responses include only `id`, `created_at`, `updated_at`, `command_name`, and
`description`. The list query does not load the potentially large `options` JSON
from MySQL. Use `GET /admin/random-commands/{id}` to fetch options for one command.
Detail and create/update responses include all three editable fields as well as
`id`, `created_at`, and `updated_at`.
Timestamps are ISO 8601 UTC strings ending in `Z`, and `options` is a JSON array,
not a JSON-encoded string. IDs and timestamps are read-only. PUT/PATCH can rename
the command while keeping its ID. POST never silently overwrites another command.

Error responses use FastAPI's `detail` field: `401` for missing authentication,
`403` for insufficient server permissions, `404` for missing IDs, `409` for a
duplicate command name, `422` for invalid bodies/IDs (including null fields and
unknown fields), and `503` for database configuration/connectivity failures.
Discord OAuth lookup failures also retain the existing authentication error
responses. Database error details and credentials are never returned.

Interactive request schemas and examples are available at `/docs` and the
machine-readable contract at `/openapi.json`. Authenticate via OAuth first or
provide the Bearer header when integrating from the frontend.

CRUD changes are saved immediately but **do not automatically reload or sync the
Discord commands**. After saving, the frontend can call the cog reload API below.
Static-cog name conflicts are checked at cog load, not by this database API.

### Reload a cog through the API

`GET /admin/cogs` lists the loaded cog extensions available for reload, sorted by
extension name. Each entry contains `name` (for example `database_commands`),
`extension` (`cogs.database_commands`), and `reload_url`
(`/admin/cogs/database_commands/reload`). It returns an empty list when no cogs
are loaded, or `503` if the bot is not ready. Listing does not reload or sync
anything. It requires the same Discord-admin-only OAuth authentication as reload.

`POST /admin/cogs/{cog_name}/reload` reloads an already loaded extension. It uses
the same Discord-admin-only OAuth authentication as the CRUD API (no service-key
or allowed-role bypass). Both `database_commands` and `cogs.database_commands`
are accepted; arbitrary module paths and unloaded extensions are rejected.

After editing definitions, call
`POST /admin/cogs/database_commands/reload` with the user's Bearer token. By
default this also syncs the full command tree: the configured development guild
locally, or global commands in production. This explicit operation syncs even
when startup `SYNC_COMMANDS=false`; it never clears global commands using
`CLEAR_GLOBAL_COMMANDS`. Global registration updates may take time to appear.
Avoid frequent syncing because Discord rate limits apply.

Set `?sync_commands=false` to refresh callbacks/responses without publishing
command names/descriptions/additions/deletions to Discord. Local command copies
are refreshed even when API syncing is disabled. Requests are serialized within
the bot process so two reloads cannot modify the command tree concurrently.

Successful responses include `extension`, `reloaded`, `synced`, `scope`
(`guild`/`global`, or null without sync), `guild_id`, and `command_count` (the
total synced tree size, or null without sync). Errors: `401`/`403` for auth,
`404` for unloaded extensions, `422` for invalid names, `503` when the bot is not
ready, and `500` if reload fails (details stay in server logs). If reload succeeds
but Discord sync fails, `502` returns a `detail` object containing `reloaded: true`;
the frontend must not present that as a failed reload. No application restart
is needed. This operates on extensions, not the Python cog class names.

After adding the example, `/answer` returns one randomly selected response.
Options are response texts, **not slash-command parameters**. Each must be a
non-blank string of at most 2,000 characters. Mentions are disabled in responses.
Names must satisfy Discord's lowercase slash-command rules (1–32 characters).
Invalid rows, conflicting names, and commands exceeding Discord's command limit
are logged and skipped. Static cogs always take precedence over database rows.

Definitions are read only at startup or when `cogs.database_commands` is reloaded;
running commands use the loaded snapshot without querying MySQL. Restarting with
`SYNC_COMMANDS=true` is the simplest way to publish additions, deletions, or changes
to names/descriptions. Production already defaults to syncing. Global updates may
take time to appear in Discord. If reloading the extension programmatically with
`bot.reload_extension("cogs.database_commands")`, sync the tree afterward (and in
local mode first call `copy_global_to` for the development guild), just as startup
does. Admin-only APIs are available for editing and reloading; no public Discord
command for these operations is exposed.

Tests can be run without a Discord connection:

```bash
python -m unittest discover -s tests -v
```

Unit tests and offline migration SQL tests need no database. Set
`TEST_DATABASE_URL` to a **dedicated disposable MySQL database** to also run the
integration test; it downgrades to base, upgrades, checks metadata/CRUD/timestamps,
and downgrades again, deleting its tables. Never point it at real data. CI runs
this test against a fresh MySQL 8.4 service.

## 6) Troubleshooting

- Slash command not visible:
  - Re-invite bot with `applications.commands` scope.
  - Wait a few seconds after startup sync.
- `Discord bot is not ready` or `503` from API:
  - Check token validity and bot login in logs.
- `Unable to access Discord channel ...`:
  - Verify `DISCORD_CHANNEL_ID` and channel permissions.
- `Discord OAuth is not configured`:
  - Set `DISCORD_CLIENT_ID` and `DISCORD_CLIENT_SECRET` in `.env`.
- `Authenticated user is not in the configured server`:
  - Ensure `DISCORD_ADMIN_GUILD_ID` matches the server where the user is a member.
- `Authenticated user is not an admin in configured server`:
  - Grant Administrator permission or use a server owner account for OAuth login.
- `Invalid OAuth state`:
  - Restart login flow from `/oauth/discord/login` and do not reuse old callback URLs.
- `Import ... could not be resolved` in editor:
  - Ensure VS Code uses `mira/.venv` interpreter.

## Host deployment with Docker Compose

The deployment workflow writes a self-contained `docker-compose.yml` into each
environment's `DEPLOY_PATH` on the self-hosted runner. It pins the image tag,
host port, and Compose project name (`mira-dev` or `mira-prod`) in that file.
The workflow regenerates it on every deployment, so edit the tracked
`docker-compose.prod.yml` template or the GitHub environment's `HOST_PORT`
variable rather than editing the generated file on the host.
For same-repository pull requests, the dev build and deployment both use the
PR merge commit, so template changes (including networks) can be tested on the
dev host before merging. This workflow skips fork PR deployments. Production
uses the merged commit after a push to `main`.
Because the dev environment executes PR Compose configurations on the host,
restrict branch write access, review workflow changes, and require a reviewer
for the GitHub `dev` environment. Look for `Generated Compose file:` to confirm
which host directory and template commit were used. The generated file is
named `docker-compose.yml`, not `docker-compose.prod.yml`.

Create a separate `.env` with the bot's credentials in each deploy directory
before the first deployment. The workflow requires this file but does not copy,
print, or overwrite it. From the appropriate `DEPLOY_PATH` on the host, use
ordinary commands without exporting image, port, or project variables:

```bash
docker compose pull
docker compose up -d
docker compose ps
docker compose logs -f
docker compose down
```

The checked-in `docker-compose.prod.yml` is the deployment template; the host
uses its generated `docker-compose.yml` by default. If the GHCR image is private,
the host's Docker installation must already be authenticated to pull it.
