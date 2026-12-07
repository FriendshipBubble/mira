"""Request audit records for verified Discord users, without credentials or bodies."""

import json
import logging

from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger("mira.audit")


class DiscordAuditMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            user = getattr(request.state, "discord_user", None)
            if user:
                # Do not log query strings (legacy OAuth tokens), headers or bodies.
                logger.info(
                    "discord_api_audit %s",
                    json.dumps(
                        {
                            "user_id": user["id"],
                            "username": user.get("username"),
                            "method": request.method,
                            "path": request.url.path,
                            "status_code": status_code,
                        }
                    ),
                )
