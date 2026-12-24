"""Conversation rules. Every state change goes through here.

Rules that must never break (architecture.md section 6):
1. One owner: takeover locks the row and succeeds only if nobody owns the chat.
2. AI stops on takeover: `version` goes up on every state change AND every customer
   message; an AI reply is saved only if mode is still `bot` and version is unchanged.
3. One AI reply at a time: each customer message queues an AI job tagged with the new
   version; a job whose version is no longer current does nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import utcnow
from app.db.models import (
    MODE_BOT,
    MODE_HUMAN,
    MODE_PENDING,
    MODE_RESOLVED,
    MODE_WAITING,
    SENDER_AGENT,
    SENDER_CUSTOMER,
    SENDER_SYSTEM,
    AgentStatus,
    Attachment,
    Conversation,
    ConversationEvent,
    InternalNote,
    Message,
    ReadState,
)
from app.modules.auth.deps import not_found
from app.modules.auth.principal import Principal
from app.modules.flags import service as flags
from app.modules.jobs.outbox import add_event, add_job
from app.modules.realtime import channels

# ---------------------------------------------------------------- serialization


def message_dict(msg: Message, attachments: Sequence[Attachment] = ()) -> dict[str, Any]:
    return {
        "id": msg.public_id,
        "seq": msg.seq,
        "sender_type": msg.sender_type,
        "sender_name": msg.sender_name,
        "body": msg.body,
        "client_message_id": msg.client_message_id,
        "created_at": msg.created_at.isoformat(),
        "attachments": [attachment_dict(a) for a in attachments],
    }


def note_dict(note: InternalNote) -> dict[str, Any]:
    return {
        "id": note.public_id,
        "after_seq": note.after_seq,
        "author_type": note.author_type,
        "author_name": note.author_name,
        "body": note.body,
        "created_at": note.created_at.isoformat(),
    }


def attachment_dict(att: Attachment) -> dict[str, Any]:
    return {
        "id": att.public_id,
        "filename": att.filename,
        "mime_type": att.mime_type,
        "size": att.size,
        "scan_status": att.scan_status,
    }


def conversation_state(conv: Conversation) -> dict[str, Any]:
    return {
        "conversation_id": conv.public_id,
        "mode": conv.mode,
        "version": conv.version,
        "assigned_to": conv.assigned_to,
        "last_seq": conv.last_seq,
        "queue": conv.queue,
        "tags": conv.tags or [],
        "last_message_at": conv.last_message_at.isoformat(),
    }


# ---------------------------------------------------------------- audit and events


def audit(session: AsyncSession, conv: Conversation | None, type_: str, actor_key: str | None, **details: Any) -> None:
    session.add(ConversationEvent(conversation_id=conv.id if conv else None, type=type_, actor_key=actor_key, details=details))


def emit_state(session: AsyncSession, conv: Conversation) -> None:
    state = conversation_state(conv)
    add_event(session, channels.conversation(conv.public_id), {"type": "conversation.updated", **_public_state(state)})
    add_event(session, channels.INBOX, {"type": "inbox.updated", **state})


def _public_state(state: dict) -> dict:
    # Customers see their mode and sequence, not staff details.
    return {k: state[k] for k in ("conversation_id", "mode", "last_seq")}


def emit_message(session: AsyncSession, conv: Conversation, msg: Message, attachments: Sequence[Attachment] = ()) -> None:
    event = {
        "type": "message.created",
        "conversation_id": conv.public_id,
        "seq": msg.seq,
        "message": message_dict(msg, attachments),
    }
    add_event(session, channels.conversation(conv.public_id), event)
    # sender_type lets the inbox alert staff to new customer messages (not their own replies).
    add_event(
        session,
        channels.INBOX,
        {"type": "inbox.updated", **conversation_state(conv), "message_seq": msg.seq, "sender_type": msg.sender_type},
    )


# ---------------------------------------------------------------- loading


async def lock(session: AsyncSession, public_id: str) -> Conversation | None:
    """Load a conversation with a row lock (MySQL) / write lock (SQLite) for a state change."""
    return await session.scalar(select(Conversation).where(Conversation.public_id == public_id).with_for_update())


async def get_for_customer(session: AsyncSession, principal: Principal, public_id: str, *, for_update: bool = False) -> Conversation:
    query = select(Conversation).where(Conversation.public_id == public_id, Conversation.owner_key == principal.key)
    if for_update:
        query = query.with_for_update()
    conv = await session.scalar(query)
    if conv is None:
        raise not_found()
    return conv


async def get_for_staff(session: AsyncSession, public_id: str, *, for_update: bool = False) -> Conversation:
    query = select(Conversation).where(Conversation.public_id == public_id)
    if for_update:
        query = query.with_for_update()
    conv = await session.scalar(query)
    if conv is None:
        raise not_found()
    return conv


def _bump(conv: Conversation) -> None:
    conv.version += 1


def _next_seq(conv: Conversation) -> int:
    conv.last_seq += 1
    conv.last_message_at = utcnow()
    return conv.last_seq


# ---------------------------------------------------------------- customer actions


async def create_conversation(session: AsyncSession, principal: Principal, *, language: str, display_name: str | None) -> Conversation:
    ai_on = await flags.ai_enabled(session, principal.user_type)
    conv = Conversation(
        owner_key=principal.key,
        user_id=principal.user_id,
        user_type=principal.user_type,
        guest_id=principal.guest_id,
        clinic_id=principal.clinic_id,
        client_id=principal.client_id,
        patient_id=principal.patient_id,
        display_name=display_name,
        mode=MODE_BOT if ai_on else MODE_WAITING,
        language=language,
        tags=[],
    )
    session.add(conv)
    await session.flush()
    audit(session, conv, "created", principal.key, mode=conv.mode)
    emit_state(session, conv)
    return conv


async def _attachments_for(session: AsyncSession, conv: Conversation, ids: list[str], uploader: str) -> list[Attachment]:
    if not ids:
        return []
    rows = (
        await session.scalars(
            select(Attachment).where(
                Attachment.public_id.in_(ids),
                Attachment.conversation_id == conv.id,
                Attachment.uploaded_by == uploader,
                Attachment.message_id.is_(None),
            )
        )
    ).all()
    if len(rows) != len(set(ids)):
        raise HTTPException(status_code=422, detail="Unknown attachment")
    return list(rows)


async def existing_message(session: AsyncSession, conv: Conversation, client_message_id: str) -> Message | None:
    return await session.scalar(select(Message).where(Message.conversation_id == conv.id, Message.client_message_id == client_message_id))


async def customer_send(
    session: AsyncSession,
    principal: Principal,
    public_id: str,
    *,
    body: str,
    client_message_id: str,
    attachment_ids: list[str],
    ai_debounce_seconds: float,
) -> tuple[Message, bool]:
    """Returns (message, created). A retried client_message_id returns the first message."""
    conv = await get_for_customer(session, principal, public_id, for_update=True)
    previous = await existing_message(session, conv, client_message_id)
    if previous is not None:
        await session.commit()  # nothing changed; keeps loaded rows usable
        return previous, False
    if not body and not attachment_ids:
        raise HTTPException(status_code=422, detail="Message is empty")
    attachments = await _attachments_for(session, conv, attachment_ids, principal.key)

    old_mode = conv.mode
    if conv.mode == MODE_RESOLVED:
        conv.mode = MODE_WAITING
        conv.assigned_to = None
        conv.resolved_at = None
        audit(session, conv, "reopened", principal.key)
    elif conv.mode == MODE_PENDING:
        conv.mode = MODE_HUMAN if conv.assigned_to else MODE_WAITING
    elif conv.mode == MODE_BOT and not await flags.ai_enabled(session, conv.user_type):
        # The AI was switched off: new messages go to the team.
        conv.mode = MODE_WAITING
        audit(session, conv, "ai_switched_off", None)
    _bump(conv)  # rule 2: every customer message changes the version
    seq = _next_seq(conv)
    conv.last_customer_message_at = conv.last_message_at

    msg = Message(
        conversation_id=conv.id,
        seq=seq,
        sender_type=SENDER_CUSTOMER,
        sender_id=principal.user_id or principal.guest_id,
        sender_name=None,
        body=body,
        client_message_id=client_message_id,
    )
    session.add(msg)
    await session.flush()
    for att in attachments:
        att.message_id = msg.id
    await _mark_read(session, conv, "customer", principal.key, seq)

    emit_message(session, conv, msg, attachments)
    if conv.mode != old_mode:
        emit_state(session, conv)
    if conv.mode == MODE_BOT:
        # Rule 3: the job runs after a short wait; if more messages arrive the version
        # changes and this job does nothing, so the customer gets one answer.
        add_job(session, "ai.reply", {"conversation_id": conv.public_id, "version": conv.version}, ai_debounce_seconds)
    await session.commit()
    return msg, True


async def request_handoff(session: AsyncSession, principal: Principal, public_id: str, reason: str = "customer_asked") -> Conversation:
    conv = await get_for_customer(session, principal, public_id, for_update=True)
    if conv.mode in (MODE_BOT, MODE_RESOLVED):
        await move_to_waiting(session, conv, actor_key=principal.key, reason=reason)
    await session.commit()
    return conv


async def move_to_waiting(
    session: AsyncSession, conv: Conversation, *, actor_key: str | None, reason: str, notice: str | None = None
) -> None:
    """Hand the chat to the team. The caller holds the row lock and commits."""
    conv.mode = MODE_WAITING
    conv.assigned_to = None
    conv.resolved_at = None
    _bump(conv)
    audit(session, conv, "handoff", actor_key, reason=reason)
    if notice:
        await add_system_message(session, conv, notice)
    emit_state(session, conv)


async def add_system_message(session: AsyncSession, conv: Conversation, body: str) -> Message:
    msg = Message(conversation_id=conv.id, seq=_next_seq(conv), sender_type=SENDER_SYSTEM, body=body)
    session.add(msg)
    await session.flush()
    emit_message(session, conv, msg)
    return msg


async def add_note(
    session: AsyncSession, conv: Conversation, *, body: str, author_type: str, author_id: int | None, author_name: str | None
) -> InternalNote:
    note = InternalNote(
        conversation_id=conv.id,
        after_seq=conv.last_seq,
        author_type=author_type,
        author_id=author_id,
        author_name=author_name,
        body=body,
    )
    session.add(note)
    await session.flush()
    add_event(
        session,
        channels.conversation_staff(conv.public_id),
        {"type": "note.created", "conversation_id": conv.public_id, "note": note_dict(note)},
    )
    return note


async def _mark_read(session: AsyncSession, conv: Conversation, reader_type: str, reader_id: str, seq: int) -> int:
    state = await session.get(ReadState, (conv.id, reader_type, reader_id))
    seq = min(seq, conv.last_seq)
    if state is None:
        state = ReadState(conversation_id=conv.id, reader_type=reader_type, reader_id=reader_id, last_seq=seq)
        session.add(state)
    elif seq > state.last_seq:
        state.last_seq = seq
    return state.last_seq


async def mark_read(session: AsyncSession, conv: Conversation, reader_type: str, reader_id: str, seq: int) -> int:
    last = await _mark_read(session, conv, reader_type, reader_id, seq)
    add_event(
        session,
        channels.conversation(conv.public_id),
        {"type": "message.read", "conversation_id": conv.public_id, "reader_type": reader_type, "seq": last},
    )
    await session.commit()
    return last


async def unread_counts(session: AsyncSession, convs: Sequence[Conversation], reader_type: str, reader_id: str) -> dict[int, int]:
    if not convs:
        return {}
    rows = (
        await session.execute(
            select(ReadState.conversation_id, ReadState.last_seq).where(
                ReadState.conversation_id.in_([c.id for c in convs]),
                ReadState.reader_type == reader_type,
                ReadState.reader_id == reader_id,
            )
        )
    ).all()
    seen = dict(rows)
    return {c.id: max(0, c.last_seq - seen.get(c.id, 0)) for c in convs}


async def messages_after(session: AsyncSession, conv: Conversation, after_seq: int, limit: int) -> list[dict]:
    msgs = (
        await session.scalars(
            select(Message).where(Message.conversation_id == conv.id, Message.seq > after_seq).order_by(Message.seq).limit(limit)
        )
    ).all()
    return await _with_attachments(session, msgs)


async def messages_before(session: AsyncSession, conv: Conversation, before_seq: int, limit: int) -> list[dict]:
    msgs = (
        await session.scalars(
            select(Message).where(Message.conversation_id == conv.id, Message.seq < before_seq).order_by(Message.seq.desc()).limit(limit)
        )
    ).all()
    return await _with_attachments(session, list(reversed(msgs)))


async def _with_attachments(session: AsyncSession, msgs: Sequence[Message]) -> list[dict]:
    if not msgs:
        return []
    atts = (await session.scalars(select(Attachment).where(Attachment.message_id.in_([m.id for m in msgs])))).all()
    by_msg: dict[int, list[Attachment]] = {}
    for att in atts:
        by_msg.setdefault(att.message_id, []).append(att)
    return [message_dict(m, by_msg.get(m.id, [])) for m in msgs]


# ---------------------------------------------------------------- staff actions


async def take_over(session: AsyncSession, staff: Principal, public_id: str, *, force: bool = False) -> Conversation:
    """Rule 1: one owner. A support lead may take a chat someone else owns with force=True."""
    conv = await get_for_staff(session, public_id, for_update=True)
    previous = conv.assigned_to
    owned_by_other = previous is not None and previous != staff.user_id and conv.mode != MODE_RESOLVED
    if owned_by_other and not (force and staff.is_lead):
        await session.rollback()
        raise HTTPException(status_code=409, detail="Already taken")
    if conv.assigned_to == staff.user_id and conv.mode == MODE_HUMAN:
        await session.commit()  # nothing changed; keeps loaded rows usable
        return conv
    conv.assigned_to = staff.user_id
    conv.mode = MODE_HUMAN
    conv.resolved_at = None
    _bump(conv)  # rule 2: any AI reply in flight is now discarded
    audit(session, conv, "taken_over", staff.key, **({"from_agent": previous, "forced": True} if owned_by_other else {}))
    emit_state(session, conv)
    await session.commit()
    return conv


def _require_owner_or_lead(conv: Conversation, staff: Principal) -> None:
    if conv.assigned_to != staff.user_id and not staff.is_lead:
        raise HTTPException(status_code=409, detail="You do not own this conversation")


async def transfer(session: AsyncSession, staff: Principal, public_id: str, to_agent_id: int | None) -> Conversation:
    conv = await get_for_staff(session, public_id, for_update=True)
    _require_owner_or_lead(conv, staff)
    if to_agent_id is None:
        conv.mode = MODE_WAITING
        conv.assigned_to = None
    else:
        target = await session.get(AgentStatus, to_agent_id)
        if target is None:
            raise HTTPException(status_code=422, detail="Unknown agent")
        conv.mode = MODE_HUMAN
        conv.assigned_to = to_agent_id
    _bump(conv)
    audit(session, conv, "transferred", staff.key, to=to_agent_id)
    emit_state(session, conv)
    await session.commit()
    return conv


async def set_pending(session: AsyncSession, staff: Principal, public_id: str) -> Conversation:
    conv = await get_for_staff(session, public_id, for_update=True)
    _require_owner_or_lead(conv, staff)
    if conv.mode != MODE_HUMAN:
        raise HTTPException(status_code=409, detail="Only an active conversation can wait on the customer")
    conv.mode = MODE_PENDING
    _bump(conv)
    audit(session, conv, "pending", staff.key)
    emit_state(session, conv)
    await session.commit()
    return conv


async def resolve(session: AsyncSession, actor: Principal | None, public_id: str, *, reason: str = "agent") -> Conversation:
    conv = await get_for_staff(session, public_id, for_update=True)
    if actor is not None and conv.assigned_to not in (None, actor.user_id) and not actor.is_lead:
        raise HTTPException(status_code=409, detail="You do not own this conversation")
    if conv.mode == MODE_RESOLVED:
        await session.commit()  # nothing changed; keeps loaded rows usable
        return conv
    conv.mode = MODE_RESOLVED
    conv.resolved_at = utcnow()
    _bump(conv)
    audit(session, conv, "resolved", actor.key if actor else None, reason=reason)
    emit_state(session, conv)
    await session.commit()
    return conv


async def staff_send(
    session: AsyncSession,
    staff: Principal,
    public_id: str,
    *,
    body: str,
    client_message_id: str,
    attachment_ids: list[str],
    sender_name: str,
    offline_delay: float,
) -> tuple[Message, bool]:
    conv = await get_for_staff(session, public_id, for_update=True)
    previous = await existing_message(session, conv, client_message_id)
    if previous is not None:
        await session.commit()  # nothing changed; keeps loaded rows usable
        return previous, False
    if not body and not attachment_ids:
        raise HTTPException(status_code=422, detail="Message is empty")
    # Replying takes the conversation if nobody owns it, so the AI stops (rule 2).
    if conv.assigned_to is None or conv.mode in (MODE_BOT, MODE_WAITING, MODE_RESOLVED):
        if conv.assigned_to not in (None, staff.user_id) and conv.mode != MODE_RESOLVED:
            raise HTTPException(status_code=409, detail="Already taken")
        conv.assigned_to = staff.user_id
        conv.mode = MODE_HUMAN
        conv.resolved_at = None
        _bump(conv)
        audit(session, conv, "taken_over", staff.key, by_reply=True)
        emit_state(session, conv)
    elif conv.assigned_to != staff.user_id and not staff.is_lead:
        raise HTTPException(status_code=409, detail="You do not own this conversation")
    elif conv.mode == MODE_PENDING:
        pass  # a follow-up while waiting on the customer keeps it pending

    attachments = await _attachments_for(session, conv, attachment_ids, staff.key)
    seq = _next_seq(conv)
    if conv.first_response_at is None:
        conv.first_response_at = conv.last_message_at
    msg = Message(
        conversation_id=conv.id,
        seq=seq,
        sender_type=SENDER_AGENT,
        sender_id=staff.user_id,
        sender_name=sender_name,
        body=body,
        client_message_id=client_message_id,
    )
    session.add(msg)
    await session.flush()
    for att in attachments:
        att.message_id = msg.id
    await _mark_read(session, conv, "agent", staff.key, seq)
    emit_message(session, conv, msg, attachments)
    # If the customer has left, alert them by email/SMS after a short delay.
    add_job(session, "conversations.offline_alert", {"conversation_id": conv.public_id, "seq": seq}, offline_delay)
    await session.commit()
    return msg, True


async def list_for_customer(session: AsyncSession, principal: Principal, limit: int = 20) -> list[Conversation]:
    return list(
        (
            await session.scalars(
                select(Conversation)
                .where(Conversation.owner_key == principal.key)
                .order_by(Conversation.last_message_at.desc())
                .limit(limit)
            )
        ).all()
    )


async def agents_online(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(AgentStatus).where(AgentStatus.status == "online")) or 0)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None
