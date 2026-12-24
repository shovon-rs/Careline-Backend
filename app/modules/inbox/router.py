"""Support team API: /v1/inbox. Every route needs a support role (agent or lead)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import utcnow
from app.core.runtime import Runtime
from app.db.models import (
    MODE_HUMAN,
    MODE_PENDING,
    MODE_RESOLVED,
    MODE_WAITING,
    OPEN_MODES,
    AgentStatus,
    Callback,
    CannedReply,
    Conversation,
    InternalNote,
    Message,
)
from app.integrations.laravel.client import LaravelUnavailable
from app.modules.auth.deps import get_rt, get_session, not_found, require_lead, require_staff
from app.modules.auth.principal import Principal
from app.modules.conversations import service as svc
from app.modules.conversations.schemas import ReadIn, StaffMessageCreate
from app.modules.flags import service as flags
from app.modules.jobs.outbox import add_event
from app.modules.realtime import channels

router = APIRouter(prefix="/v1/inbox", tags=["inbox"])


async def _agent(session: AsyncSession, rt: Runtime, staff: Principal) -> AgentStatus:
    """The staff member's row, created on first use with their name from Laravel."""
    agent = await session.get(AgentStatus, staff.user_id)
    if agent is None:
        name = "Support"
        try:
            profile = await rt.laravel.staff_profile(staff.raw_token)
            name = (profile or {}).get("display_name") or name
        except LaravelUnavailable:
            pass
        agent = AgentStatus(user_id=staff.user_id, display_name=name, role=staff.support_role or "agent")
        session.add(agent)
        await session.flush()
    elif agent.role != staff.support_role:
        agent.role = staff.support_role or "agent"
    return agent


async def _names(session: AsyncSession) -> dict[int, str]:
    rows = (await session.execute(select(AgentStatus.user_id, AgentStatus.display_name))).all()
    return dict(rows)


async def _previews(session: AsyncSession, convs: list[Conversation]) -> dict[int, str]:
    if not convs:
        return {}
    pairs = [and_(Message.conversation_id == c.id, Message.seq == c.last_seq) for c in convs if c.last_seq]
    if not pairs:
        return {}
    rows = (await session.execute(select(Message.conversation_id, Message.body).where(or_(*pairs)))).all()
    return {cid: (body or "")[:140] for cid, body in rows}


def _staff_view(conv: Conversation, unread: int, names: dict[int, str], preview: str | None) -> dict:
    return {
        "id": conv.public_id,
        "mode": conv.mode,
        "version": conv.version,
        "last_seq": conv.last_seq,
        "unread": unread,
        "user_type": conv.user_type,
        "display_name": conv.display_name,
        "assigned_to": conv.assigned_to,
        "assigned_name": names.get(conv.assigned_to) if conv.assigned_to else None,
        "tags": conv.tags or [],
        "queue": conv.queue,
        "first_response_at": conv.first_response_at,
        "last_customer_message_at": conv.last_customer_message_at,
        "last_message_at": conv.last_message_at,
        "created_at": conv.created_at,
        "preview": preview,
    }


async def _render(session: AsyncSession, staff: Principal, convs: list[Conversation]) -> list[dict]:
    unread = await svc.unread_counts(session, convs, "agent", staff.key)
    names = await _names(session)
    previews = await _previews(session, convs)
    return [_staff_view(c, unread.get(c.id, 0), names, previews.get(c.id)) for c in convs]


# ---------------------------------------------------------------- conversation list and search


@router.get("/conversations")
async def list_conversations(
    filter: Literal["waiting", "mine", "all", "resolved", "bot", "any"] = "waiting",
    queue: str | None = None,
    tag: str | None = None,
    q: str | None = Query(default=None, max_length=200),
    before: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    staff: Principal = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    query = select(Conversation)
    if filter == "waiting":
        query = query.where(Conversation.mode == MODE_WAITING)
    elif filter == "mine":
        query = query.where(Conversation.assigned_to == staff.user_id, Conversation.mode.in_([MODE_HUMAN, MODE_PENDING]))
    elif filter == "all":
        query = query.where(Conversation.mode.in_(OPEN_MODES))
    elif filter == "resolved":
        query = query.where(Conversation.mode == MODE_RESOLVED)
    elif filter == "bot":
        query = query.where(Conversation.mode == "bot")
    if queue:
        query = query.where(Conversation.queue == queue)
    if q:
        like = f"%{q}%"
        matching = select(Message.conversation_id).where(Message.body.like(like))
        query = query.where(or_(Conversation.display_name.like(like), Conversation.public_id == q.lower(), Conversation.id.in_(matching)))
    if before:
        query = query.where(Conversation.last_message_at < before)
    # Waiting chats: oldest first (fair queue). Other lists: newest first.
    order = Conversation.last_message_at.asc() if filter == "waiting" else Conversation.last_message_at.desc()
    convs = list((await session.scalars(query.order_by(order).limit(limit * 3 if tag else limit))).all())
    if tag:  # JSON column: filter in Python to stay portable between MySQL and SQLite
        convs = [c for c in convs if tag in (c.tags or [])][:limit]
    return await _render(session, staff, convs)


@router.get("/search")
async def search(
    q: str = Query(min_length=2, max_length=200),
    staff: Principal = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    """Search every conversation, open or resolved, by name, ID or message text."""
    return await list_conversations("any", None, None, q, None, 50, staff, session)


@router.get("/counts")
async def counts(staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(Conversation.mode, func.count()).group_by(Conversation.mode))).all()
    by_mode = dict(rows)
    mine = await session.scalar(
        select(func.count())
        .select_from(Conversation)
        .where(Conversation.assigned_to == staff.user_id, Conversation.mode.in_([MODE_HUMAN, MODE_PENDING]))
    )
    return {
        "waiting": by_mode.get(MODE_WAITING, 0),
        "bot": by_mode.get("bot", 0),
        "mine": mine or 0,
        "open_callbacks": await session.scalar(select(func.count()).select_from(Callback).where(Callback.status == "open")) or 0,
    }


# ---------------------------------------------------------------- one conversation


@router.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: str, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    conv = await svc.get_for_staff(session, conversation_id)
    svc.audit(session, conv, "viewed", staff.key)  # every staff view is recorded
    await session.commit()
    return (await _render(session, staff, [conv]))[0]


@router.get("/conversations/{conversation_id}/messages")
async def get_messages(
    conversation_id: str,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    staff: Principal = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    conv = await svc.get_for_staff(session, conversation_id)
    messages = await svc.messages_after(session, conv, after_seq, limit)
    notes = (
        await session.scalars(
            select(InternalNote)
            .where(InternalNote.conversation_id == conv.id, InternalNote.after_seq >= after_seq)
            .order_by(InternalNote.id)
        )
    ).all()
    return {
        "messages": messages,
        "notes": [svc.note_dict(n) for n in notes],
        "last_seq": conv.last_seq,
        "mode": conv.mode,
        "version": conv.version,
    }


@router.post("/conversations/{conversation_id}/take-over")
async def take_over(
    conversation_id: str,
    force: bool = False,
    staff: Principal = Depends(require_staff),
    rt: Runtime = Depends(get_rt),
    session: AsyncSession = Depends(get_session),
):
    await _agent(session, rt, staff)
    await session.commit()
    conv = await svc.take_over(session, staff, conversation_id, force=force)
    return {"id": conv.public_id, "mode": conv.mode, "assigned_to": conv.assigned_to, "version": conv.version}


class TransferIn(BaseModel):
    to_agent_id: int | None = None  # None = back to the queue


@router.post("/conversations/{conversation_id}/transfer")
async def transfer(
    conversation_id: str, data: TransferIn, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)
):
    conv = await svc.transfer(session, staff, conversation_id, data.to_agent_id)
    return {"id": conv.public_id, "mode": conv.mode, "assigned_to": conv.assigned_to}


@router.post("/conversations/{conversation_id}/pending")
async def pending(conversation_id: str, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    conv = await svc.set_pending(session, staff, conversation_id)
    return {"id": conv.public_id, "mode": conv.mode}


@router.post("/conversations/{conversation_id}/resolve")
async def resolve(conversation_id: str, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    conv = await svc.resolve(session, staff, conversation_id)
    return {"id": conv.public_id, "mode": conv.mode}


@router.post("/conversations/{conversation_id}/messages", status_code=201)
async def send(
    conversation_id: str,
    data: StaffMessageCreate,
    staff: Principal = Depends(require_staff),
    rt: Runtime = Depends(get_rt),
    session: AsyncSession = Depends(get_session),
):
    agent = await _agent(session, rt, staff)
    name = agent.display_name
    await session.commit()
    if data.is_internal:
        if not data.body:
            raise HTTPException(status_code=422, detail="Note is empty")
        conv = await svc.get_for_staff(session, conversation_id, for_update=True)
        note = await svc.add_note(session, conv, body=data.body, author_type="agent", author_id=staff.user_id, author_name=name)
        svc.audit(session, conv, "note_added", staff.key)
        await session.commit()
        return {"note": svc.note_dict(note)}
    msg, created = await svc.staff_send(
        session,
        staff,
        conversation_id,
        body=data.body,
        client_message_id=data.client_message_id,
        attachment_ids=data.attachment_ids,
        sender_name=name,
        offline_delay=rt.settings.offline_alert_delay_seconds,
    )
    return {"message": svc.message_dict(msg), "created": created}


@router.post("/conversations/{conversation_id}/read")
async def read(conversation_id: str, data: ReadIn, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    conv = await svc.get_for_staff(session, conversation_id)
    return {"seq": await svc.mark_read(session, conv, "agent", staff.key, data.seq)}


class TagsIn(BaseModel):
    tags: list[str] = Field(max_length=10)
    queue: str | None = Field(default=None, pattern=r"^(general|clinical)$")


@router.put("/conversations/{conversation_id}/tags")
async def set_tags(
    conversation_id: str, data: TagsIn, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)
):
    conv = await svc.get_for_staff(session, conversation_id, for_update=True)
    conv.tags = sorted({t.strip().lower()[:32] for t in data.tags if t.strip()})
    if data.queue:
        conv.queue = data.queue
    svc.audit(session, conv, "tags_changed", staff.key, tags=conv.tags, queue=conv.queue)
    add_event(session, channels.INBOX, {"type": "inbox.updated", **svc.conversation_state(conv)})
    await session.commit()
    return {"tags": conv.tags, "queue": conv.queue}


@router.get("/conversations/{conversation_id}/customer")
async def customer_panel(
    conversation_id: str,
    staff: Principal = Depends(require_staff),
    rt: Runtime = Depends(get_rt),
    session: AsyncSession = Depends(get_session),
):
    """Customer details from Laravel, fetched with the staff member's own token."""
    conv = await svc.get_for_staff(session, conversation_id)
    base = {
        "user_type": conv.user_type,
        "display_name": conv.display_name,
        "clinic_id": conv.clinic_id,
        "patient_id": conv.patient_id,
        "is_guest": conv.guest_id is not None and conv.user_id is None,
    }
    if conv.user_id is None:
        from app.db.models import Guest

        guest = await session.get(Guest, conv.guest_id)
        base["guest"] = {"name": guest.name, "email": guest.email} if guest else None
        svc.audit(session, conv, "customer_viewed", staff.key)
        await session.commit()
        return {**base, "account": None, "available": True}
    try:
        account = await rt.laravel.customer_panel(staff.raw_token, conv.user_id)
        available = True
    except LaravelUnavailable:
        account, available = None, False
    svc.audit(session, conv, "customer_viewed", staff.key)
    await session.commit()
    return {**base, "account": account, "available": available}


# ---------------------------------------------------------------- agents


class StatusIn(BaseModel):
    status: Literal["online", "away", "offline"]


@router.get("/agents")
async def agents(staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(AgentStatus).order_by(AgentStatus.display_name))).all()
    return [
        {"user_id": a.user_id, "display_name": a.display_name, "role": a.role, "status": a.status, "last_seen_at": a.last_seen_at}
        for a in rows
    ]


@router.get("/agents/me")
async def me(staff: Principal = Depends(require_staff), rt: Runtime = Depends(get_rt), session: AsyncSession = Depends(get_session)):
    agent = await _agent(session, rt, staff)
    await session.commit()
    return {"user_id": agent.user_id, "display_name": agent.display_name, "role": agent.role, "status": agent.status}


@router.put("/agents/me/status")
async def set_status(
    data: StatusIn, staff: Principal = Depends(require_staff), rt: Runtime = Depends(get_rt), session: AsyncSession = Depends(get_session)
):
    agent = await _agent(session, rt, staff)
    if agent.status != data.status:
        agent.status = data.status
        agent.status_changed_at = utcnow()
        svc.audit(session, None, "agent_status", staff.key, status=data.status)
    agent.last_seen_at = utcnow()
    add_event(session, channels.INBOX, {"type": "agents.updated"})
    await session.commit()
    return {"status": agent.status}


# ---------------------------------------------------------------- callbacks


@router.get("/callbacks")
async def callbacks(
    status: Literal["open", "done", "cancelled"] = "open",
    staff: Principal = Depends(require_staff),
    session: AsyncSession = Depends(get_session),
):
    rows = (
        await session.execute(
            select(Callback, Conversation.public_id, Conversation.display_name)
            .join(Conversation, Conversation.id == Callback.conversation_id)
            .where(Callback.status == status)
            .order_by(Callback.preferred_at.is_(None), Callback.preferred_at, Callback.created_at)
            .limit(200)
        )
    ).all()
    return [
        {
            "id": cb.public_id,
            "conversation_id": pid,
            "display_name": name,
            "phone": cb.phone,
            "preferred_at": cb.preferred_at,
            "note": cb.note,
            "status": cb.status,
            "created_at": cb.created_at,
        }
        for cb, pid, name in rows
    ]


class CallbackUpdate(BaseModel):
    status: Literal["done", "cancelled"]
    resolve_conversation: bool = False


@router.patch("/callbacks/{callback_id}")
async def update_callback(
    callback_id: str, data: CallbackUpdate, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)
):
    cb = await session.scalar(select(Callback).where(Callback.public_id == callback_id).with_for_update())
    if cb is None:
        raise not_found()
    cb.status = data.status
    cb.handled_by = staff.user_id
    conv = await session.get(Conversation, cb.conversation_id)
    svc.audit(session, conv, f"callback_{data.status}", staff.key, callback_id=cb.public_id)
    await session.commit()
    if data.resolve_conversation and conv is not None:
        await svc.resolve(session, staff, conv.public_id, reason="callback_completed")
    return {"id": cb.public_id, "status": cb.status}


# ---------------------------------------------------------------- canned replies


class CannedIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=5000)


@router.get("/canned-replies")
async def list_canned(staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(CannedReply).order_by(CannedReply.title))).all()
    return [{"id": r.public_id, "title": r.title, "body": r.body} for r in rows]


@router.post("/canned-replies", status_code=201)
async def create_canned(data: CannedIn, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)):
    row = CannedReply(title=data.title, body=data.body, created_by=staff.user_id)
    session.add(row)
    await session.commit()
    return {"id": row.public_id, "title": row.title, "body": row.body}


@router.patch("/canned-replies/{reply_id}")
async def update_canned(
    reply_id: str, data: CannedIn, staff: Principal = Depends(require_staff), session: AsyncSession = Depends(get_session)
):
    row = await session.scalar(select(CannedReply).where(CannedReply.public_id == reply_id))
    if row is None:
        raise not_found()
    row.title, row.body = data.title, data.body
    await session.commit()
    return {"id": row.public_id, "title": row.title, "body": row.body}


@router.delete("/canned-replies/{reply_id}", status_code=204)
async def delete_canned(reply_id: str, staff: Principal = Depends(require_lead), session: AsyncSession = Depends(get_session)):
    row = await session.scalar(select(CannedReply).where(CannedReply.public_id == reply_id))
    if row is None:
        raise not_found()
    await session.delete(row)
    await session.commit()


# ---------------------------------------------------------------- flags (support lead only)


class FlagIn(BaseModel):
    enabled: bool
    audience: list[str] = Field(default_factory=list)


@router.get("/flags")
async def get_flags(staff: Principal = Depends(require_lead), session: AsyncSession = Depends(get_session)):
    return await flags.list_flags(session)


@router.patch("/flags/{key}")
async def patch_flag(key: str, data: FlagIn, staff: Principal = Depends(require_lead), session: AsyncSession = Depends(get_session)):
    if not (key in flags.DEFAULT_FLAGS or key.startswith("ai.topic.")):
        raise not_found()
    flag = await flags.set_flag(session, key, data.enabled, data.audience, staff.user_id)
    svc.audit(session, None, "flag_changed", staff.key, key=key, enabled=data.enabled, audience=data.audience)
    await session.commit()
    return {"key": flag.key, "enabled": flag.enabled, "audience": flag.audience}
