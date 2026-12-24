"""File uploads. Type is checked from the file's bytes, not the name the browser sends.
Only files the scanner marked clean can be downloaded, through links that expire."""

from __future__ import annotations

import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ratelimit import hit
from app.core.runtime import Runtime
from app.db.models import Attachment, Conversation
from app.modules.auth.deps import current_principal, get_rt, get_session, not_found
from app.modules.auth.principal import Principal
from app.modules.conversations import service as svc
from app.modules.files.storage import LocalStorage
from app.modules.jobs.outbox import add_job

router = APIRouter(prefix="/v1", tags=["files"])

SIGNATURES = [
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"%PDF-", "application/pdf"),
]


def sniff(data: bytes) -> str | None:
    for magic, mime in SIGNATURES:
        if data.startswith(magic):
            return mime
    return None


def safe_name(name: str | None) -> str:
    name = (name or "file").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip() or "file"
    return name[:120]


async def _conversation_for(session: AsyncSession, principal: Principal, conversation_id: str) -> Conversation:
    if principal.is_staff:
        return await svc.get_for_staff(session, conversation_id)
    return await svc.get_for_customer(session, principal, conversation_id)


@router.post("/conversations/{conversation_id}/attachments", status_code=201)
async def upload(
    conversation_id: str,
    file: UploadFile,
    principal: Principal = Depends(current_principal),
    rt: Runtime = Depends(get_rt),
    session: AsyncSession = Depends(get_session),
):
    await hit(rt.redis, f"upload:{principal.key}", 10, 60)
    conv = await _conversation_for(session, principal, conversation_id)
    data = await file.read(rt.settings.max_upload_bytes + 1)
    if len(data) > rt.settings.max_upload_bytes:
        raise HTTPException(status_code=413, detail="File is too large")
    if not data:
        raise HTTPException(status_code=422, detail="File is empty")
    mime = sniff(data)
    if mime is None or mime not in rt.settings.allowed_mime_types:
        raise HTTPException(status_code=415, detail="This file type is not allowed")
    att = Attachment(
        conversation_id=conv.id,
        storage_key="",
        filename=safe_name(file.filename),
        mime_type=mime,
        size=len(data),
        uploaded_by=principal.key,
    )
    session.add(att)
    await session.flush()
    att.storage_key = f"{datetime.utcnow():%Y/%m}/{conv.public_id}/{att.public_id}"
    await rt.storage.put(att.storage_key, data, mime)
    add_job(session, "files.scan", {"attachment_id": att.public_id})
    svc.audit(session, conv, "attachment_uploaded", principal.key, attachment_id=att.public_id, size=att.size)
    await session.commit()
    return svc.attachment_dict(att)


@router.get("/attachments/{attachment_id}")
async def attachment_link(
    attachment_id: str,
    principal: Principal = Depends(current_principal),
    rt: Runtime = Depends(get_rt),
    session: AsyncSession = Depends(get_session),
):
    att = await session.scalar(select(Attachment).where(Attachment.public_id == attachment_id))
    if att is None:
        raise not_found()
    conv = await session.get(Conversation, att.conversation_id)
    if conv is None or (not principal.is_staff and conv.owner_key != principal.key):
        raise not_found()
    if att.scan_status != "clean":
        return {"id": att.public_id, "scan_status": att.scan_status, "url": None}
    if principal.is_staff:
        svc.audit(session, conv, "attachment_viewed", principal.key, attachment_id=att.public_id)
        await session.commit()
    return {"id": att.public_id, "scan_status": att.scan_status, "url": await rt.storage.signed_url(att.storage_key, att.filename)}


@router.get("/files/raw/{key:path}")
async def raw_file(
    key: str, request: Request, exp: int = Query(), sig: str = Query(), name: str = Query(default="file"), rt: Runtime = Depends(get_rt)
):
    """Only for local development storage. In production files come from S3 signed links."""
    storage = rt.storage
    if not isinstance(storage, LocalStorage) or not storage.check(key, exp, sig):
        raise not_found()
    data = await storage.get(key)
    mime = sniff(data) or "application/octet-stream"
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name(name)}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
