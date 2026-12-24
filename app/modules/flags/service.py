"""Feature flags: group rollout and the AI on/off switch.

Known flags:
  widget.enabled        rollout per user type (patient, customer, guest, ...)
  ai.enabled            the AI answers at all (global switch)
  ai.auto_reply         off = Stage A (AI drafts for staff), on = Stage B (AI replies itself)
  ai.topic.<topic>      per-topic switch, e.g. ai.topic.orders
"""

from __future__ import annotations

import time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import utcnow
from app.db.models import FeatureFlag

DEFAULT_FLAGS = {
    "widget.enabled": (True, []),
    "ai.enabled": (False, []),  # off until the BAA is confirmed and the test set passes
    # Stage A while off: the AI drafts, staff approve. Stage B when on: the AI replies itself.
    "ai.auto_reply": (False, []),
}

_cache: dict[str, tuple[float, FeatureFlag | None]] = {}
_TTL = 10.0


async def _load(session: AsyncSession, key: str) -> FeatureFlag | None:
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < _TTL:
        return hit[1]
    flag = await session.get(FeatureFlag, key)
    _cache[key] = (time.monotonic(), flag)
    return flag


def clear_cache() -> None:
    _cache.clear()


async def is_enabled(session: AsyncSession, key: str, user_type: str | None = None) -> bool:
    flag = await _load(session, key)
    if flag is None:
        enabled, audience = DEFAULT_FLAGS.get(key, (False, []))
    else:
        enabled, audience = flag.enabled, flag.audience or []
    if not enabled:
        return False
    return not audience or (user_type is not None and user_type in audience)


async def ai_enabled(session: AsyncSession, user_type: str, topic: str | None = None) -> bool:
    if not await is_enabled(session, "ai.enabled", user_type):
        return False
    if topic is None:
        return True
    flag = await _load(session, f"ai.topic.{topic}")
    # A topic is on unless a lead has turned it off.
    return flag is None or flag.enabled


async def list_flags(session: AsyncSession) -> list[dict]:
    rows = {f.key: f for f in (await session.scalars(select(FeatureFlag))).all()}
    out = []
    for key, (enabled, audience) in DEFAULT_FLAGS.items():
        if key not in rows:
            out.append({"key": key, "enabled": enabled, "audience": audience, "updated_at": None})
    for flag in rows.values():
        out.append({"key": flag.key, "enabled": flag.enabled, "audience": flag.audience, "updated_at": flag.updated_at})
    return sorted(out, key=lambda f: f["key"])


async def set_flag(session: AsyncSession, key: str, enabled: bool, audience: list[str], by: int) -> FeatureFlag:
    flag = await session.get(FeatureFlag, key)
    if flag is None:
        flag = FeatureFlag(key=key)
        session.add(flag)
    flag.enabled = enabled
    flag.audience = audience
    flag.updated_by = by
    flag.updated_at = utcnow()
    clear_cache()
    return flag
