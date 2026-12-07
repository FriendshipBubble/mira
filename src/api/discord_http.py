"""Bounded, short-lived cache for Discord OAuth lookups during page navigation."""

import asyncio
import hashlib
import logging
import math
from collections import OrderedDict
from copy import deepcopy
from time import monotonic

import httpx
from fastapi import HTTPException

logger = logging.getLogger(__name__)
CACHE_TTL_SECONDS = 30
CACHE_MAX_ENTRIES = 512
# Keys contain token fingerprints, never raw bearer tokens. Cache successes only.
oauth_cache: OrderedDict[tuple[str, str], tuple[float, object]] = OrderedDict()
# Concurrent identical lookups share one Discord request; /users/@me/guilds allows only 1 request/second.
inflight: dict[tuple[str, str], asyncio.Future] = {}


async def discord_oauth_get(token: str, path: str, *, forbidden_detail: str, forbidden_status: int = 403):
    key = (hashlib.sha256(token.encode()).hexdigest(), path)
    now = monotonic()
    cached = oauth_cache.get(key)
    if cached is not None:
        expires_at, data = cached
        if expires_at > now:
            oauth_cache.move_to_end(key)
            return deepcopy(data)
        del oauth_cache[key]

    pending = inflight.get(key)
    if pending is not None:
        return deepcopy(await asyncio.shield(pending))

    future = asyncio.get_running_loop().create_future()
    inflight[key] = future
    try:
        data = await _fetch(key, token, path, forbidden_detail=forbidden_detail, forbidden_status=forbidden_status)
    except asyncio.CancelledError:
        future.cancel()
        raise
    except BaseException as exc:
        future.set_exception(exc)
        future.exception()  # Mark as retrieved when no other request was waiting.
        raise
    else:
        future.set_result(deepcopy(data))
        return data
    finally:
        inflight.pop(key, None)


async def _fetch(key, token: str, path: str, *, forbidden_detail: str, forbidden_status: int):
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"https://discord.com/api{path}",
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.RequestError as exc:
        logger.warning("Discord OAuth lookup unavailable (path=%s)", path)
        raise HTTPException(status_code=502, detail="Discord is unavailable; try again shortly") from exc

    if response.status_code >= 400:
        # Never log headers, token, response body or request query strings.
        logger.warning("Discord OAuth lookup failed (path=%s, status=%s)", path, response.status_code)
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            if retry_after is None:
                try:
                    retry_after = response.json().get("retry_after", 5)
                except (ValueError, AttributeError):
                    retry_after = 5
            try:
                seconds = min(3600, max(1, math.ceil(float(retry_after))))
            except (TypeError, ValueError, OverflowError):
                seconds = 5
            raise HTTPException(
                status_code=429,
                detail=f"Discord rate limit reached. Wait {seconds} seconds, then try again.",
                headers={"Retry-After": str(seconds)},
            )
        if response.status_code == 401:
            raise HTTPException(status_code=401, detail="Discord session expired or invalid; sign in again")
        if response.status_code == 403:
            raise HTTPException(status_code=forbidden_status, detail=forbidden_detail)
        raise HTTPException(status_code=502, detail="Discord could not verify your account; try again shortly")

    try:
        data = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Discord returned an invalid response; try again shortly") from exc
    oauth_cache[key] = (monotonic() + CACHE_TTL_SECONDS, deepcopy(data))
    oauth_cache.move_to_end(key)
    while len(oauth_cache) > CACHE_MAX_ENTRIES:
        oauth_cache.popitem(last=False)
    return data
