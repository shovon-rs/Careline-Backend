"""Customer API: /v1"""

from __future__ import annotations

import logging
import time
from datetime import timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import office_hours
from app.core.ids import new_secret, sha256_hex, utcnow
from app.core.ratelimit import hit
from app.core.runtime import Runtime
from app.db.models import Callback, Conversation, Guest
from app.integrations.laravel.client import LaravelUnavailable
from app.modules.auth.deps import current_principal, current_user, get_rt, get_session, not_found, optional_principal
from app.modules.auth.principal import Principal
from app.modules.auth.tokens import GUEST_PREFIX, AuthError, guest_expiry, verify_guest_token
from app.modules.conversations import service as svc
from app.modules.conversations.schemas import (
    CallbackCreate,
    ConversationCreate,
    GuestCreate,
    GuestLink,
    GuestResume,
    MessageCreate,
    ReadIn,
)
from app.modules.flags import service as flags
from app.modules.jobs.outbox import add_event
from app.modules.realtime import channels

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["customer"])


def _client_ip(request: Request) -> str:
    # Nginx sets X-Real-IP; never trust X-Forwarded-For from the browser directly.
    return request.headers.get("X-Real-IP") or (request.client.host if request.client else "unknown")


async def remember_user_token(rt: Runtime, principal: Principal, conversation_id: str) -> None:
    """Keep the customer's short-lived token so AI tools can act as them (and only them)
    while they are here. It expires with the token, so tools stop when they leave."""
    if principal.kind != "user":
        return
    ttl = principal.expires_at - int(time.time())
    if ttl <= 5:
        return
    try:
        await rt.redis.set(f"careline:utok:{conversation_id}", principal.raw_token, ex=ttl)
    except Exception:  # noqa: BLE001
        pass


async def _check_widget_enabled(session: AsyncSession, principal: Principal) -> None:
    if not await flags.is_enabled(session, "widget.enabled", principal.user_type):
        raise not_found()


# ---------------------------------------------------------------- status


@router.get("/status")
async def status(
    rt: Runtime = Depends(get_rt),
    session: AsyncSession = Depends(get_session),
    principal: Principal | None = Depends(optional_principal),
):
    user_type = principal.user_type if principal else "guest"
    return {
        "office_open": office_hours.is_open(rt.settings),
        "next_open_at": office_hours.next_open(rt.settings),
        "office_hours_text": office_hours.describe(rt.settings),
        "agents_online": await svc.agents_online(session),
        "ai_enabled": await flags.ai_enabled(session, user_type),
        "widget_enabled": await flags.is_enabled(session, "widget.enabled", user_type),
    }


# ---------------------------------------------------------------- guests


async def _verify_turnstile(rt: Runtime, token: str | None, ip: str) -> bool:
    if not rt.settings.turnstile_secret:
        return True
    if not token:
        return False
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.post(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                data={"secret": rt.settings.turnstile_secret, "response": token, "remoteip": ip},
            )
        return bool(resp.json().get("success"))
    except Exception:  # noqa: BLE001
        return False


@router.post("/guests", status_code=201)
async def create_guest(data: GuestCreate, request: Request, rt: Runtime = Depends(get_rt), session: AsyncSession = Depends(get_session)):
    ip = _client_ip(request)
    await hit(rt.redis, f"guest:{ip}", rt.settings.rate_guest_creates_per_hour, 3600)
    if data.website:  # honeypot filled: a bot
        raise HTTPException(status_code=422, detail="Could not start chat")
    if not await _verify_turnstile(rt, data.turnstile_token, ip):
        raise HTTPException(status_code=422, detail="Please confirm you are not a robot")
    if not await flags.is_enabled(session, "widget.enabled", "guest"):
        raise not_found()
    token = new_secret(GUEST_PREFIX)
    guest = Guest(name=data.name.strip(), email=data.email.lower(), token_hash=sha256_hex(token), expires_at=guest_expiry(rt.settings))
    session.add(guest)
    await session.flush()
    svc.audit(session, None, "guest_created", f"g:{guest.id}")
    await session.commit()
    return {"token": token, "expires_at": guest.expires_at}


@router.post("/guests/link")
async def link_guest(
    data: GuestLink,
    principal: Principal = Depends(current_user),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_rt),
):
    """A guest logged in during the chat. Only a confirmed login (a Laravel token) can
    link the chats, and only with the guest's own token. Typing an email never links."""
    try:
        guest_principal = await verify_guest_token(data.guest_token, session)
    except AuthError:
        raise not_found() from None
    guest = await session.get(Guest, guest_principal.guest_id)
    convs = (await session.scalars(select(Conversation).where(Conversation.owner_key == guest_principal.key).with_for_update())).all()
    for conv in convs:
        conv.owner_key = principal.key
        conv.user_id = principal.user_id
        conv.user_type = principal.user_type
        conv.clinic_id = principal.clinic_id
        conv.client_id = principal.client_id
        conv.patient_id = principal.patient_id
        svc.audit(session, conv, "guest_linked", principal.key, guest_id=guest.id)
        svc.emit_state(session, conv)
    guest.linked_user_id = principal.user_id  # the guest token stops working
    await session.commit()
    try:
        await rt.redis.publish(channels.access(guest_principal.key), '{"type":"access.ended"}')
    except Exception:  # noqa: BLE001
        pass
    return {"linked": [c.public_id for c in convs]}


@router.post("/guests/resume")
async def resume_guest(data: GuestResume, request: Request, rt: Runtime = Depends(get_rt), session: AsyncSession = Depends(get_session)):
    """Single-use link from a reply alert email. Returns a fresh guest token."""
    await hit(rt.redis, f"resume:{_client_ip(request)}", 10, 60)
    guest = await session.scalar(select(Guest).where(Guest.resume_hash == sha256_hex(data.code)).with_for_update())
    if guest is None or guest.resume_expires_at is None or guest.resume_expires_at < utcnow() or guest.linked_user_id:
        raise not_found()
    token = new_secret(GUEST_PREFIX)
    guest.token_hash = sha256_hex(token)
    guest.resume_hash = None
    guest.resume_expires_at = None
    guest.expires_at = guest_expiry(rt.settings)
    svc.audit(session, None, "guest_resumed", f"g:{guest.id}")
    await session.commit()
    return {"token": token, "expires_at": guest.expires_at}


# ---------------------------------------------------------------- conversations


@router.get("/conversations")
async def list_conversations(principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    convs = await svc.list_for_customer(session, principal)
    unread = await svc.unread_counts(session, convs, "customer", principal.key)
    return [
        {
            "id": c.public_id,
            "mode": c.mode,
            "last_seq": c.last_seq,
            "unread": unread.get(c.id, 0),
            "last_message_at": c.last_message_at,
            "created_at": c.created_at,
        }
        for c in convs
    ]


@router.post("/conversations", status_code=201)
async def start_conversation(
    data: ConversationCreate,
    principal: Principal = Depends(current_principal),
    rt: Runtime = Depends(get_rt),
    session: AsyncSession = Depends(get_session),
):
    await _check_widget_enabled(session, principal)
    await hit(rt.redis, f"conv:{principal.key}", 10, 3600)
    display_name = None
    if principal.kind == "guest":
        guest = await session.get(Guest, principal.guest_id)
        display_name = guest.name if guest else None
    else:
        try:
            profile = await rt.laravel.profile(principal.raw_token)
            display_name = (profile or {}).get("display_name")
        except LaravelUnavailable:
            display_name = None  # the inbox shows the user type instead
    conv = await svc.create_conversation(session, principal, language=data.language, display_name=display_name)
    await session.commit()
    await remember_user_token(rt, principal, conv.public_id)
    result = {"id": conv.public_id, "mode": conv.mode, "last_seq": conv.last_seq, "created_at": conv.created_at}
    if data.message:
        msg, _ = await svc.customer_send(
            session,
            principal,
            conv.public_id,
            body=data.message.body,
            client_message_id=data.message.client_message_id,
            attachment_ids=[],
            ai_debounce_seconds=rt.settings.ai_debounce_seconds,
        )
        result["message"] = svc.message_dict(msg)
        result["last_seq"] = msg.seq
    return result


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)
):
    conv = await svc.get_for_customer(session, principal, conversation_id)
    unread = await svc.unread_counts(session, [conv], "customer", principal.key)
    return {
        "id": conv.public_id,
        "mode": conv.mode,
        "last_seq": conv.last_seq,
        "unread": unread.get(conv.id, 0),
        "last_message_at": conv.last_message_at,
        "created_at": conv.created_at,
    }


@router.get("/conversations/{conversation_id}/messages")
async def get_messages(
    conversation_id: str,
    after_seq: int = Query(default=0, ge=0),
    before_seq: int | None = Query(default=None, ge=1),
    limit: int = Query(default=100, ge=1, le=200),
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
):
    conv = await svc.get_for_customer(session, principal, conversation_id)
    if before_seq is not None:
        return {"messages": await svc.messages_before(session, conv, before_seq, limit), "last_seq": conv.last_seq, "mode": conv.mode}
    return {"messages": await svc.messages_after(session, conv, after_seq, limit), "last_seq": conv.last_seq, "mode": conv.mode}


@router.post("/conversations/{conversation_id}/messages", status_code=201)
async def send_message(
    conversation_id: str,
    data: MessageCreate,
    principal: Principal = Depends(current_principal),
    rt: Runtime = Depends(get_rt),
    session: AsyncSession = Depends(get_session),
):
    if len(data.body) > rt.settings.max_message_length:
        raise HTTPException(status_code=422, detail="Message is too long")
    await hit(rt.redis, f"msg:{principal.key}", rt.settings.rate_messages_per_minute, 60)
    await remember_user_token(rt, principal, conversation_id)
    msg, created = await svc.customer_send(
        session,
        principal,
        conversation_id,
        body=data.body,
        client_message_id=data.client_message_id,
        attachment_ids=data.attachment_ids,
        ai_debounce_seconds=rt.settings.ai_debounce_seconds,
    )
    out = svc.message_dict(msg, await _attachments(session, msg.id))
    return {"message": out, "created": created}


async def _attachments(session: AsyncSession, message_id: int):
    from app.db.models import Attachment

    return (await session.scalars(select(Attachment).where(Attachment.message_id == message_id))).all()


@router.post("/conversations/{conversation_id}/read")
async def mark_read(
    conversation_id: str, data: ReadIn, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)
):
    conv = await svc.get_for_customer(session, principal, conversation_id)
    return {"seq": await svc.mark_read(session, conv, "customer", principal.key, data.seq)}


@router.post("/conversations/{conversation_id}/handoff")
async def handoff(conversation_id: str, principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    conv = await svc.request_handoff(session, principal, conversation_id)
    return {"id": conv.public_id, "mode": conv.mode}


@router.post("/conversations/{conversation_id}/callback", status_code=201)
async def request_callback(
    conversation_id: str,
    data: CallbackCreate,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_rt),
):
    await hit(rt.redis, f"callback:{principal.key}", 5, 3600)
    conv = await svc.get_for_customer(session, principal, conversation_id, for_update=True)
    preferred = data.preferred_at.replace(tzinfo=None) - (data.preferred_at.utcoffset() or timedelta()) if data.preferred_at else None
    cb = Callback(conversation_id=conv.id, phone=data.phone, preferred_at=preferred, note=data.note)
    session.add(cb)
    await session.flush()
    if conv.mode in ("bot", "resolved"):
        await svc.move_to_waiting(session, conv, actor_key=principal.key, reason="callback_requested")
    svc.audit(session, conv, "callback_requested", principal.key, callback_id=cb.public_id)
    add_event(session, channels.INBOX, {"type": "callback.created", "conversation_id": conv.public_id, "callback_id": cb.public_id})
    await session.commit()
    return {"id": cb.public_id, "status": cb.status, "preferred_at": cb.preferred_at}


# ---------------------------------------------------------------- typing (not saved)


@router.post("/conversations/{conversation_id}/typing", status_code=204)
async def typing(
    conversation_id: str,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_rt),
):
    await svc.get_for_customer(session, principal, conversation_id)
    try:
        await rt.redis.publish(
            channels.conversation(conversation_id),
            f'{{"type":"typing","conversation_id":"{conversation_id}","who":"customer"}}',
        )
    except Exception:  # noqa: BLE001
        pass
