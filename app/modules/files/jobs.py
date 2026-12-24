"""Virus scan for uploads, using ClamAV (clamd) over TCP."""

from __future__ import annotations

import asyncio
import logging
import struct

from sqlalchemy import select

from app.core.runtime import Runtime
from app.db.models import Attachment
from app.modules.jobs.registry import job

logger = logging.getLogger(__name__)


async def clamd_scan(host: str, port: int, data: bytes) -> str:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5)
    try:
        writer.write(b"zINSTREAM\0")
        for start in range(0, len(data), 64 * 1024):
            chunk = data[start : start + 64 * 1024]
            writer.write(struct.pack("!L", len(chunk)) + chunk)
        writer.write(struct.pack("!L", 0))
        await writer.drain()
        reply = (await asyncio.wait_for(reader.read(4096), timeout=30)).decode(errors="replace")
    finally:
        writer.close()
    if reply.strip("\0").endswith("OK"):
        return "clean"
    if "FOUND" in reply:
        return "infected"
    return "error"


@job("files.scan")
async def scan_attachment(rt: Runtime, attachment_id: str) -> str:
    async with rt.sessionmaker() as session:
        att = await session.scalar(select(Attachment).where(Attachment.public_id == attachment_id))
        if att is None or att.scan_status != "pending":
            return "skipped"
        if rt.settings.clamd_host:
            try:
                att.scan_status = await clamd_scan(rt.settings.clamd_host, rt.settings.clamd_port, await rt.storage.get(att.storage_key))
            except Exception:  # noqa: BLE001
                logger.exception("virus scan failed")
                att.scan_status = "error"
        elif rt.settings.dev_skip_scan and not rt.settings.is_production:
            att.scan_status = "clean"
        else:
            # No scanner: the file stays unavailable. Safe default.
            return "pending"
        await session.commit()
        return att.scan_status
