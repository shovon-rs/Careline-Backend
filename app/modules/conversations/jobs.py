from __future__ import annotations

import logging
from datetime import timedelta
from urllib.parse import urlencode

from sqlalchemy import or_, select

from app.core.ids import new_secret, sha256_hex, utcnow
from app.core.runtime import Runtime
from app.db.models import (
    MODE_BOT,
    MODE_HUMAN,
    MODE_PENDING,
    MODE_RESOLVED,
    AgentStatus,
    Conversation,
    Guest,
    ReadState,
)
from app.integrations.laravel.client import LaravelUnavailable
from app.modules.conversations import service as svc
from app.modules.jobs.registry import job

logger = logging.getLogger(__name__)

AUTO_CLOSE_NOTICE = "This chat was closed because there was no reply for a while. Write again any time to reopen it."


@job("conversations.offline_alert")
async def offline_alert(rt: Runtime, conversation_id: str, seq: int) -> str:
    """Staff replied. If the customer has not read it and has no open socket, send an
    email/SMS through Laravel. The alert never holds the message text."""
    async with rt.sessionmaker() as session:
        conv = await session.scalar(select(Conversation).where(Conversation.public_id == conversation_id))
        if conv is None:
            return "missing"
        state = await session.get(ReadState, (conv.id, "customer", conv.owner_key))
        if state is not None and state.last_seq >= seq:
            return "read"
        # Only one alert per batch of replies: skip if a newer reply will alert later.
        if conv.last_seq > seq and await _newer_agent_reply(session, conv, seq):
            return "superseded"
        try:
            if await rt.redis.exists(f"careline:presence:{conv.owner_key}"):
                return "online"
        except Exception:  # noqa: BLE001
            pass
        link = rt.settings.widget_public_url
        try:
            if conv.user_id is not None:
                ok = await rt.laravel.notify(template="careline_new_reply", link=link, user_id=conv.user_id)
            else:
                guest = await session.get(Guest, conv.guest_id)
                if guest is None or guest.linked_user_id:
                    return "no_guest"
                code = new_secret(nbytes=24)
                guest.resume_hash = sha256_hex(code)
                guest.resume_expires_at = utcnow() + timedelta(hours=rt.settings.guest_resume_ttl_hours)
                await session.commit()
                link = f"{rt.settings.widget_public_url}?{urlencode({'resume': code})}"
                ok = await rt.laravel.notify(template="careline_new_reply", link=link, email=guest.email, name=guest.name)
        except LaravelUnavailable:
            logger.warning("offline alert not sent: laravel unavailable")
            return "failed"
        svc.audit(session, conv, "offline_alert", None, sent=ok)
        await session.commit()
        return "sent" if ok else "failed"


async def _newer_agent_reply(session, conv: Conversation, seq: int) -> bool:
    from app.db.models import SENDER_AGENT, Message

    found = await session.scalar(
        select(Message.id).where(Message.conversation_id == conv.id, Message.seq > seq, Message.sender_type == SENDER_AGENT).limit(1)
    )
    return found is not None


@job("conversations.auto_close")
async def auto_close(rt: Runtime) -> int:
    """Close bot and pending chats with no activity for the agreed time."""
    cutoff = utcnow() - timedelta(hours=rt.settings.auto_close_hours)
    closed = 0
    async with rt.sessionmaker() as session:
        ids = (
            await session.scalars(
                select(Conversation.public_id)
                .where(Conversation.mode.in_([MODE_BOT, MODE_PENDING]), Conversation.last_message_at < cutoff)
                .limit(500)
            )
        ).all()
    for public_id in ids:
        async with rt.sessionmaker() as session:
            conv = await svc.lock(session, public_id)
            if conv is None or conv.mode not in (MODE_BOT, MODE_PENDING) or conv.last_message_at >= cutoff:
                await session.rollback()
                continue
            await svc.add_system_message(session, conv, AUTO_CLOSE_NOTICE)
            conv.mode = MODE_RESOLVED
            conv.resolved_at = utcnow()
            conv.version += 1
            svc.audit(session, conv, "auto_closed", None)
            svc.emit_state(session, conv)
            await session.commit()
            closed += 1
    return closed


@job("conversations.requeue_away_agents")
async def requeue_away_agents(rt: Runtime) -> int:
    """An agent who went offline or away (or whose app stopped sending pings) loses their
    chats after a grace period, so customers are not left with nobody."""
    cutoff = utcnow() - timedelta(seconds=rt.settings.agent_away_grace_seconds)
    moved = 0
    async with rt.sessionmaker() as session:
        gone = (
            await session.scalars(
                select(AgentStatus.user_id).where(
                    or_(
                        (AgentStatus.status != "online") & (AgentStatus.status_changed_at < cutoff),
                        (AgentStatus.status == "online") & (AgentStatus.last_seen_at < cutoff),
                    )
                )
            )
        ).all()
        if not gone:
            return 0
        ids = (
            await session.scalars(
                select(Conversation.public_id).where(Conversation.assigned_to.in_(gone), Conversation.mode.in_([MODE_HUMAN, MODE_PENDING]))
            )
        ).all()
    for public_id in ids:
        async with rt.sessionmaker() as session:
            conv = await svc.lock(session, public_id)
            if conv is None or conv.assigned_to not in gone:
                await session.rollback()
                continue
            previous = conv.assigned_to
            if conv.mode == MODE_HUMAN:
                await svc.move_to_waiting(session, conv, actor_key=None, reason="agent_away")
            else:  # pending: keep waiting on the customer, but with no owner
                conv.assigned_to = None
                conv.version += 1
                svc.emit_state(session, conv)
            svc.audit(session, conv, "requeued", None, from_agent=previous)
            await session.commit()
            moved += 1
    return moved


PERIODIC_JOBS = {
    "conversations.auto_close": 15 * 60,
    "conversations.requeue_away_agents": 60,
}
