"""Live events over WebSocket.

- The socket opens with a one-time ticket (30 s), so the real token never sits in a URL.
- The client must send a fresh token every 5 minutes or the socket is closed.
- Laravel's access-changed event closes the user's sockets at once.
- Events are only hints: the database is the source of truth. Each event carries `seq`
  so the client can spot a gap and refetch.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from sqlalchemy import select

from app.core.ids import new_secret, utcnow
from app.core.ratelimit import hit
from app.core.runtime import Runtime
from app.db.models import AgentStatus, Conversation
from app.modules.auth.deps import current_principal, get_rt, resolve_token
from app.modules.auth.principal import Principal
from app.modules.auth.tokens import AuthError
from app.modules.realtime import channels

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/realtime", tags=["realtime"])

CLOSE_AUTH = 4401  # login needed or expired; the client gets a new ticket
CLOSE_ENDED = 4403  # access ended; the client must not reconnect with the same login


@router.post("/ticket")
async def ticket(principal: Principal = Depends(current_principal), rt: Runtime = Depends(get_rt)):
    await hit(rt.redis, f"ticket:{principal.key}", rt.settings.rate_tickets_per_minute, 60)
    value = new_secret(nbytes=24)
    await rt.redis.set(f"careline:ticket:{value}", json.dumps(principal.to_dict()), ex=rt.settings.ws_ticket_ttl_seconds)
    return {"ticket": value, "expires_in": rt.settings.ws_ticket_ttl_seconds}


async def _consume_ticket(rt: Runtime, value: str) -> Principal | None:
    key = f"careline:ticket:{value}"
    async with rt.redis.pipeline(transaction=True) as pipe:
        pipe.get(key)
        pipe.delete(key)
        raw, _ = await pipe.execute()
    if not raw:
        return None
    return Principal.from_dict(json.loads(raw))


class Connection:
    def __init__(self, ws: WebSocket, rt: Runtime, principal: Principal):
        self.ws = ws
        self.rt = rt
        self.principal = principal
        self.deadline = time.monotonic() + rt.settings.ws_reauth_seconds
        self.pubsub = rt.redis.pubsub()
        self.watching: set[str] = set()
        self._last_seen_write = 0.0
        self._send_lock = asyncio.Lock()

    async def send(self, data: dict) -> None:
        async with self._send_lock:
            await self.ws.send_json(data)

    async def start(self) -> None:
        await self.pubsub.subscribe(channels.access(self.principal.key))
        if self.principal.is_staff:
            await self.pubsub.subscribe(channels.INBOX)
        await self.touch_presence()

    async def touch_presence(self) -> None:
        await self.rt.redis.set(f"careline:presence:{self.principal.key}", "1", ex=self.rt.settings.presence_ttl_seconds)
        if self.principal.is_staff and time.monotonic() - self._last_seen_write > 30:
            self._last_seen_write = time.monotonic()
            async with self.rt.sessionmaker() as session:
                agent = await session.get(AgentStatus, self.principal.user_id)
                if agent is not None:
                    agent.last_seen_at = utcnow()
                    await session.commit()

    async def subscribe(self, conversation_id: str) -> bool:
        async with self.rt.sessionmaker() as session:
            query = select(Conversation.id).where(Conversation.public_id == conversation_id)
            if not self.principal.is_staff:
                query = query.where(Conversation.owner_key == self.principal.key)
            found = await session.scalar(query)
        if found is None:
            return False
        names = [channels.conversation(conversation_id)]
        if self.principal.is_staff:
            names.append(channels.conversation_staff(conversation_id))
        await self.pubsub.subscribe(*names)
        self.watching.add(conversation_id)
        return True

    async def unsubscribe(self, conversation_id: str) -> None:
        await self.pubsub.unsubscribe(channels.conversation(conversation_id), channels.conversation_staff(conversation_id))
        self.watching.discard(conversation_id)

    async def reauth(self, token: str) -> bool:
        async with self.rt.sessionmaker() as session:
            try:
                fresh = await resolve_token(token, self.rt, session)
            except AuthError:
                return False
        if fresh.key != self.principal.key or fresh.support_role != self.principal.support_role:
            return False
        self.principal = fresh
        self.deadline = time.monotonic() + self.rt.settings.ws_reauth_seconds
        return True

    async def pump(self) -> None:
        """Forward Redis events to the socket."""
        access_channel = channels.access(self.principal.key)
        while True:
            if time.monotonic() > self.deadline:
                await self.ws.close(code=CLOSE_AUTH, reason="token refresh required")
                return
            message = await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if message is None:
                await asyncio.sleep(0.01)
                continue
            if message["channel"] == access_channel:
                await self.ws.close(code=CLOSE_ENDED, reason="access ended")
                return
            try:
                await self.send(json.loads(message["data"]))
            except (json.JSONDecodeError, TypeError):
                continue

    async def read(self) -> None:
        while True:
            data = await self.ws.receive_json()
            kind = data.get("type") if isinstance(data, dict) else None
            if kind == "ping":
                await self.touch_presence()
                await self.send({"type": "pong", "reauth_in": max(0, int(self.deadline - time.monotonic()))})
            elif kind == "auth":
                ok = await self.reauth(str(data.get("token", "")))
                if not ok:
                    await self.ws.close(code=CLOSE_AUTH, reason="token refused")
                    return
                await self.send({"type": "auth.ok"})
            elif kind == "subscribe":
                ok = await self.subscribe(str(data.get("conversation_id", "")))
                await self.send({"type": "subscribed" if ok else "not_found", "conversation_id": data.get("conversation_id")})
            elif kind == "unsubscribe":
                await self.unsubscribe(str(data.get("conversation_id", "")))
            elif kind == "typing":
                cid = str(data.get("conversation_id", ""))
                if cid in self.watching:
                    who = "agent" if self.principal.is_staff else "customer"
                    await self.rt.redis.publish(
                        channels.conversation(cid), json.dumps({"type": "typing", "conversation_id": cid, "who": who})
                    )

    async def close(self) -> None:
        try:
            await self.pubsub.aclose()
        except Exception:  # noqa: BLE001
            pass


@router.websocket("")
async def realtime(ws: WebSocket, ticket: str = ""):
    rt: Runtime = ws.app.state.rt
    await ws.accept()
    principal = await _consume_ticket(rt, ticket) if ticket else None
    if principal is None:
        await ws.close(code=CLOSE_AUTH, reason="invalid ticket")
        return
    conn = Connection(ws, rt, principal)
    await conn.start()
    await conn.send({"type": "ready", "reauth_in": rt.settings.ws_reauth_seconds})
    tasks = [asyncio.create_task(conn.pump()), asyncio.create_task(conn.read())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done:
            exc = task.exception()
            if exc and not isinstance(exc, WebSocketDisconnect):
                logger.warning("socket closed with error", extra={"fields": {"error": type(exc).__name__}})
    finally:
        await conn.close()
