"""Transactional outbox.

Code that changes data adds outbox rows in the SAME transaction. A relay publishes them
after commit. Nothing is published or queued before the save is committed, and a crash
between save and publish loses nothing: the relay sends it on its next pass.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from app.core.ids import utcnow
from app.db.models import Outbox

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.runtime import Runtime

logger = logging.getLogger(__name__)


def add_event(session: AsyncSession, channel: str, event: dict[str, Any]) -> None:
    session.add(Outbox(kind="event", topic=channel, payload=event))


def add_job(session: AsyncSession, name: str, payload: dict[str, Any], delay_seconds: float = 0) -> None:
    run_after = utcnow() + timedelta(seconds=delay_seconds) if delay_seconds else None
    session.add(Outbox(kind="job", topic=name, payload=payload, run_after=run_after))


async def drain_once(rt: Runtime, batch: int = 100) -> int:
    """Send unsent rows in order. Stops at the first failure so order is kept."""
    sent = 0
    async with rt.sessionmaker() as session:
        query = select(Outbox).where(Outbox.sent_at.is_(None)).order_by(Outbox.id).limit(batch)
        if rt.engine.dialect.name == "mysql":
            # Several relays can run; each row is sent by one of them.
            query = query.with_for_update(skip_locked=True)
        rows = (await session.scalars(query)).all()
        for row in rows:
            try:
                if row.kind == "event":
                    await rt.redis.publish(row.topic, json.dumps(row.payload))
                else:
                    delay = 0.0
                    if row.run_after is not None:
                        delay = max(0.0, (row.run_after - utcnow()).total_seconds())
                    await rt.dispatcher.dispatch(row.topic, row.payload, delay)
            except Exception:  # noqa: BLE001
                row.attempts += 1
                logger.warning("outbox send failed", extra={"fields": {"outbox_id": row.id, "topic": row.topic}})
                break
            row.sent_at = utcnow()
            sent += 1
        await session.commit()
    return sent


async def run_relay(rt: Runtime, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            count = await drain_once(rt)
        except Exception:  # noqa: BLE001
            logger.exception("outbox relay pass failed")
            count = 0
        if count == 0:
            try:
                await asyncio.wait_for(stop.wait(), timeout=rt.settings.outbox_poll_seconds)
            except asyncio.TimeoutError:
                pass
