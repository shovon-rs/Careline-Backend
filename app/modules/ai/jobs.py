"""The AI reply job (architecture.md section 9).

Queued by each customer message with the conversation version at that moment. A job
whose version is no longer current does nothing, so bursts get one answer (rule 3), and
a reply is saved only if mode is still `bot` and the version is unchanged (rule 2).
No streaming in version 1: the reply is shown only after that check.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy import select

from app.core import office_hours
from app.core.ids import utcnow
from app.core.runtime import Runtime
from app.db.models import MODE_BOT, SENDER_AI, SENDER_CUSTOMER, AiRun, Conversation, Message
from app.integrations.laravel.client import LaravelUnavailable
from app.modules.ai import safety
from app.modules.ai.providers import AiContext, AiDecision
from app.modules.auth.principal import AUDIENCE_BY_USER_TYPE
from app.modules.conversations import service as svc
from app.modules.flags import service as flags
from app.modules.jobs.outbox import add_event
from app.modules.jobs.registry import job
from app.modules.knowledge import service as kb
from app.modules.realtime import channels

logger = logging.getLogger(__name__)

AI_NAME = "CareLine AI assistant"
LOCK_SECONDS = 90


def _offline_notice(rt: Runtime) -> str:
    if office_hours.is_open(rt.settings):
        return "A member of our team will reply here shortly."
    nxt = office_hours.next_open(rt.settings)
    when = f" Our hours are {office_hours.describe(rt.settings)}." if nxt else ""
    return f"Our team is offline right now.{when} Leave your message here, or ask for a callback, and we'll get back to you."


async def _acquire(rt: Runtime, conversation_id: str) -> str | None:
    token = str(time.monotonic_ns())
    for _ in range(60):
        try:
            if await rt.redis.set(f"careline:ai-lock:{conversation_id}", token, nx=True, ex=LOCK_SECONDS):
                return token
        except Exception:  # noqa: BLE001 - Redis down: the version check still protects saves
            return token
        await asyncio.sleep(0.5)
    return None


async def _release(rt: Runtime, conversation_id: str, token: str) -> None:
    key = f"careline:ai-lock:{conversation_id}"
    try:
        if await rt.redis.get(key) == token:
            await rt.redis.delete(key)
    except Exception:  # noqa: BLE001
        pass


def make_tool_runner(rt: Runtime, conversation_id: str, user_token: str | None, used: list[str]):
    """Tools act as the customer: the server supplies the customer's own token.
    The model cannot choose a user; it has no field for one."""

    async def run(name: str, args: dict[str, Any]) -> dict[str, Any]:
        used.append(name)
        if user_token is None:
            return {"error": "account_unavailable"}
        try:
            if name == "get_order_status":
                return {"orders": (await rt.laravel.orders(user_token) or [])[:5]}
            if name == "get_tracking":
                return {"tracking": await rt.laravel.tracking(user_token, str(args.get("order", ""))[:40])}
            if name == "get_refill_date":
                return {"refills": (await rt.laravel.refills(user_token) or [])[:5]}
        except LaravelUnavailable:
            return {"error": "account_unavailable"}
        return {"error": "unknown_tool"}

    return run


@job("ai.reply")
async def reply(rt: Runtime, conversation_id: str, version: int) -> str:
    # Cheap check first: a newer message already queued a newer job.
    async with rt.sessionmaker() as session:
        conv = await session.scalar(select(Conversation).where(Conversation.public_id == conversation_id))
        if conv is None or conv.mode != MODE_BOT or conv.version != version:
            return "stale"

    lock = await _acquire(rt, conversation_id)
    if lock is None:
        return await _fail_safe(rt, conversation_id, version, "ai_busy")
    try:
        return await _reply_locked(rt, conversation_id, version)
    except Exception:  # noqa: BLE001 - any failure (search, database, provider) goes to people
        logger.exception("ai reply failed")
        return await _fail_safe(rt, conversation_id, version, "ai_error")
    finally:
        await _release(rt, conversation_id, lock)


async def _fail_safe(rt: Runtime, conversation_id: str, version: int, reason: str) -> str:
    async with rt.sessionmaker() as session:
        conv = await session.scalar(select(Conversation.id).where(Conversation.public_id == conversation_id))
    if conv is None:
        return "missing"
    run = AiRun(
        conversation_id=conv,
        base_version=version,
        model=getattr(rt.ai_provider, "model", "none"),
        prompt_version=rt.settings.ai_prompt_version,
        outcome="error",
    )
    return await _handoff(rt, conversation_id, version, reason=reason, run=run)


async def _reply_locked(rt: Runtime, conversation_id: str, version: int) -> str:
    started = time.monotonic()
    async with rt.sessionmaker() as session:
        conv = await session.scalar(select(Conversation).where(Conversation.public_id == conversation_id))
        if conv is None or conv.mode != MODE_BOT or conv.version != version:
            return "stale"
        history_rows = (
            await session.scalars(select(Message).where(Message.conversation_id == conv.id).order_by(Message.seq.desc()).limit(20))
        ).all()
        conv_id, user_type, turns = conv.id, conv.user_type, conv.ai_turns
        ai_on = await flags.ai_enabled(session, user_type)
    history_rows = list(reversed(history_rows))
    history = [{"role": m.sender_type, "content": m.body} for m in history_rows]
    latest_parts: list[str] = []
    for m in reversed(history_rows):
        if m.sender_type != SENDER_CUSTOMER:
            break
        latest_parts.insert(0, m.body)
    latest = "\n".join(latest_parts).strip()

    def finish(outcome: str, decision: AiDecision | None = None, articles: list | None = None) -> AiRun:
        return AiRun(
            conversation_id=conv_id,
            base_version=version,
            model=getattr(rt.ai_provider, "model", "none"),
            prompt_version=rt.settings.ai_prompt_version,
            tools_used=decision.tools_used if decision else [],
            article_versions=[[h.id, h.version] for h in (articles or []) if decision and h.public_id in decision.article_ids],
            tokens=decision.tokens if decision else 0,
            latency_ms=int((time.monotonic() - started) * 1000),
            outcome=outcome,
        )

    if not ai_on:
        return await _handoff(rt, conversation_id, version, reason="ai_switched_off", run=finish("handoff"), say=False)
    if not latest:
        return "nothing_to_answer"
    if turns >= rt.settings.ai_max_turns_per_conversation:
        return await _handoff(rt, conversation_id, version, reason="turn_limit", run=finish("handoff"))

    match = safety.classify(latest)
    if match is not None:
        return await _handoff(
            rt,
            conversation_id,
            version,
            reason=f"safety:{match.kind}",
            run=finish("safety"),
            text=safety.reply_for(match),
            queue=match.queue,
            urgent=match.urgent,
            summary=f"Safety rule '{match.kind}' matched on the customer's message.",
        )

    topic = safety.topic_of(latest)
    async with rt.sessionmaker() as session:
        if not await flags.ai_enabled(session, user_type, topic):
            return await _handoff(rt, conversation_id, version, reason=f"topic_off:{topic}", run=finish("handoff"))
        audience = AUDIENCE_BY_USER_TYPE.get(user_type, "guest")
        articles = await kb.search(session, latest, audience)

    user_token = None
    try:
        user_token = await rt.redis.get(f"careline:utok:{conversation_id}")
    except Exception:  # noqa: BLE001
        pass
    used: list[str] = []
    ctx = AiContext(
        history=history,
        latest=latest,
        articles=articles,
        account_tools=user_token is not None,
        office_open=office_hours.is_open(rt.settings),
    )
    try:
        decision = await asyncio.wait_for(
            rt.ai_provider.decide(ctx, make_tool_runner(rt, conversation_id, user_token, used)),
            timeout=rt.settings.ai_timeout_seconds + 5,
        )
    except Exception:  # noqa: BLE001 - any AI failure goes to people
        logger.exception("ai provider failed")
        return await _handoff(rt, conversation_id, version, reason="ai_error", run=finish("error"))

    # "Confident" is not the model's own opinion: the answer must cite an article we
    # retrieved, or rest on a successful account tool result.
    retrieved = {h.public_id for h in articles}
    grounded = (decision.article_ids and set(decision.article_ids) <= retrieved) or decision.tool_ok
    if decision.handoff or not decision.reply or not grounded:
        return await _handoff(
            rt,
            conversation_id,
            version,
            reason=decision.reason or "not_grounded",
            run=finish("handoff", decision, articles),
            summary=decision.summary,
        )

    # Stage A (plan.md Phase 2): until a lead turns on ai.auto_reply, the AI only drafts.
    # The draft goes to staff as an internal note and the chat waits for a person.
    async with rt.sessionmaker() as session:
        auto_reply = await flags.is_enabled(session, "ai.auto_reply", user_type)
    if not auto_reply:
        await _handoff(
            rt,
            conversation_id,
            version,
            reason="ai_draft",
            run=finish("drafted", decision, articles),
            say=False,
            summary=f"Draft reply, NOT sent to the customer. Check it, then send or edit:\n\n{decision.reply}",
        )
        return "drafted"

    async with rt.sessionmaker() as session:
        conv = await svc.lock(session, conversation_id)
        run = finish("replied", decision, articles)
        if conv is None or conv.mode != MODE_BOT or conv.version != version:
            run.outcome = "discarded"  # taken over or a newer message arrived meanwhile
            session.add(run)
            await session.commit()
            return "discarded"
        now = utcnow()
        msg = Message(
            conversation_id=conv.id, seq=conv.last_seq + 1, sender_type=SENDER_AI, sender_name=AI_NAME, body=decision.reply, created_at=now
        )
        conv.last_seq = msg.seq
        conv.last_message_at = now
        conv.ai_turns += 1
        session.add(msg)
        session.add(run)
        await session.flush()
        svc.emit_message(session, conv, msg)
        await session.commit()
    return "replied"


async def _handoff(
    rt: Runtime,
    conversation_id: str,
    version: int,
    *,
    reason: str,
    run: AiRun,
    text: str | None = None,
    queue: str = "general",
    urgent: bool = False,
    summary: str = "",
    say: bool = True,
) -> str:
    async with rt.sessionmaker() as session:
        conv = await svc.lock(session, conversation_id)
        if conv is None or conv.mode != MODE_BOT or conv.version != version:
            run.outcome = "discarded"
            session.add(run)
            await session.commit()
            return "discarded"
        if say:
            body = (text or safety.HANDOFF_REPLY) + ("" if urgent else " " + _offline_notice(rt))
            msg = Message(conversation_id=conv.id, seq=conv.last_seq + 1, sender_type=SENDER_AI, sender_name=AI_NAME, body=body.strip())
            conv.last_seq = msg.seq
            session.add(msg)
            await session.flush()
            svc.emit_message(session, conv, msg)
        conv.queue = queue
        if urgent and "urgent" not in (conv.tags or []):
            conv.tags = [*(conv.tags or []), "urgent"]
        await svc.move_to_waiting(session, conv, actor_key=None, reason=reason)
        note = f"AI handed over ({reason})."
        if summary:
            note += f" {summary}"
        await svc.add_note(session, conv, body=note, author_type="ai", author_id=None, author_name=AI_NAME)
        if urgent:
            add_event(session, channels.INBOX, {"type": "alert", "level": "urgent", "conversation_id": conv.public_id, "reason": reason})
        session.add(run)
        await session.commit()
    if urgent and not office_hours.is_open(rt.settings) and rt.settings.oncall_notify_user_id:
        try:
            await rt.laravel.notify(
                template="careline_urgent_staff",
                link=f"{rt.settings.inbox_public_url}/conversations/{conversation_id}",
                user_id=rt.settings.oncall_notify_user_id,
            )
        except LaravelUnavailable:
            logger.error("on-call alert failed: laravel unavailable")
    return "handoff" if run.outcome != "safety" else "safety"
