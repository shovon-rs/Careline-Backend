"""FastAPI dependencies for login and permissions.

Never return 403: the Dosevana portals log the user out on a 403. A missing or bad token
is 401; a conversation or route the caller may not see is 404.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.runtime import Runtime
from app.modules.auth.principal import Principal
from app.modules.auth.tokens import GUEST_PREFIX, AuthError, verify_guest_token, verify_user_token


def get_rt(request: Request) -> Runtime:
    return request.app.state.rt


async def get_session(rt: Runtime = Depends(get_rt)) -> AsyncIterator[AsyncSession]:
    async with rt.sessionmaker() as session:
        yield session


def not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not found")


def _bearer(request: Request) -> str | None:
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        return token or None
    return None


async def resolve_token(token: str, rt: Runtime, session: AsyncSession) -> Principal:
    if token.startswith(GUEST_PREFIX):
        return await verify_guest_token(token, session)
    return await verify_user_token(token, rt.settings, rt.keys, rt.redis)


async def optional_principal(
    request: Request, rt: Runtime = Depends(get_rt), session: AsyncSession = Depends(get_session)
) -> Principal | None:
    token = _bearer(request)
    if not token:
        return None
    try:
        return await resolve_token(token, rt, session)
    except AuthError:
        return None


async def current_principal(request: Request, rt: Runtime = Depends(get_rt), session: AsyncSession = Depends(get_session)) -> Principal:
    token = _bearer(request)
    if not token:
        raise HTTPException(status_code=401, detail="Login required", headers={"WWW-Authenticate": "Bearer"})
    try:
        return await resolve_token(token, rt, session)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail="Login expired", headers={"WWW-Authenticate": "Bearer"}) from exc


async def current_user(principal: Principal = Depends(current_principal)) -> Principal:
    if principal.kind != "user":
        raise not_found()
    return principal


async def require_staff(principal: Principal = Depends(current_principal)) -> Principal:
    if not principal.is_staff:
        raise not_found()
    return principal


async def require_lead(principal: Principal = Depends(current_principal)) -> Principal:
    if not principal.is_lead:
        raise not_found()
    return principal
