from __future__ import annotations

import logging
import time

from fastapi import HTTPException

logger = logging.getLogger(__name__)


async def hit(redis, bucket: str, limit: int, window_seconds: int) -> None:
    """Fixed-window limit. Fails open if Redis is down, so chat keeps working."""
    window = int(time.time() // window_seconds)
    key = f"careline:rl:{bucket}:{window}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, window_seconds + 1)
    except Exception:  # noqa: BLE001
        logger.warning("rate limit skipped: redis unavailable")
        return
    if count > limit:
        raise HTTPException(status_code=429, detail="Too many requests. Please wait a moment.")
