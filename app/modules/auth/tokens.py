"""Verify chat tokens signed by Laravel, and guest tokens issued by CareLine."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta, timezone

import httpx
import jwt
from jwt import PyJWK
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.ids import sha256_hex, utcnow
from app.db.models import Guest
from app.modules.auth.principal import Principal

logger = logging.getLogger(__name__)

GUEST_PREFIX = "g_"


class AuthError(Exception):
    pass


class KeyProvider:
    """Public keys from a PEM (dev, tests) or Laravel's JWKS endpoint, selected by `kid`."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._keys: dict[str, object] = {}
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()
        self._static = None
        if settings.jwt_public_key_pem:
            self._static = settings.jwt_public_key_pem.encode()

    async def get(self, kid: str | None):
        if self._static is not None:
            return self._static
        if kid and kid in self._keys:
            return self._keys[kid]
        # Unknown kid: refresh, at most once a minute (keys are being rotated).
        async with self._lock:
            if kid and kid in self._keys:
                return self._keys[kid]
            if time.monotonic() - self._fetched_at > 60 or not self._keys:
                await self._refresh()
        if kid and kid in self._keys:
            return self._keys[kid]
        if not kid and len(self._keys) == 1:
            return next(iter(self._keys.values()))
        raise AuthError("unknown signing key")

    async def _refresh(self) -> None:
        if not self._settings.jwks_url:
            raise AuthError("no signing keys configured")
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(self._settings.jwks_url)
            resp.raise_for_status()
            data = resp.json()
        keys = {}
        for jwk in data.get("keys", []):
            try:
                keys[jwk.get("kid", "")] = PyJWK(jwk).key
            except Exception:  # noqa: BLE001
                logger.warning("skipping unusable JWK")
        self._keys = keys
        self._fetched_at = time.monotonic()


async def verify_user_token(token: str, settings: Settings, keys: KeyProvider, redis) -> Principal:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise AuthError("malformed token") from exc
    if header.get("alg") not in settings.jwt_algorithms:
        raise AuthError("algorithm not allowed")
    key = await keys.get(header.get("kid"))
    try:
        claims = jwt.decode(
            token,
            key=key,
            algorithms=settings.jwt_algorithms,
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            leeway=settings.jwt_leeway_seconds,
            options={"require": ["exp", "iat", "sub", "aud", "iss"]},
        )
    except jwt.PyJWTError as exc:
        raise AuthError("invalid token") from exc

    try:
        user_id = int(claims["sub"])
    except (TypeError, ValueError) as exc:
        raise AuthError("invalid subject") from exc

    principal = Principal(
        kind="user",
        user_type=str(claims.get("user_type", "")),
        user_id=user_id,
        clinic_id=_int_or_none(claims.get("clinic_id")),
        client_id=_int_or_none(claims.get("client_id")),
        patient_id=_int_or_none(claims.get("patient_id")),
        support_role=claims.get("support_role"),
        mfa="mfa" in (claims.get("amr") or []),
        issued_at=int(claims["iat"]),
        expires_at=int(claims["exp"]),
        raw_token=token,
    )
    if principal.support_role and settings.staff_requires_mfa and not principal.mfa:
        raise AuthError("support staff must use two-step login")
    await _check_not_revoked(principal, redis)
    return principal


async def _check_not_revoked(principal: Principal, redis) -> None:
    """Laravel reports logouts and role changes; tokens issued before that are refused."""
    try:
        revoked_at = await redis.get(f"careline:revoked:{principal.key}")
    except Exception:  # noqa: BLE001 - Redis down: tokens are short-lived, keep chat working
        logger.warning("revocation check skipped: redis unavailable")
        return
    if revoked_at is not None and principal.issued_at <= int(float(revoked_at)):
        raise AuthError("access ended")


async def verify_guest_token(token: str, session: AsyncSession) -> Principal:
    if not token.startswith(GUEST_PREFIX):
        raise AuthError("not a guest token")
    guest = await session.scalar(select(Guest).where(Guest.token_hash == sha256_hex(token)))
    if guest is None or guest.expires_at < utcnow() or guest.linked_user_id is not None:
        raise AuthError("invalid guest token")
    return Principal(
        kind="guest",
        user_type="guest",
        guest_id=guest.id,
        expires_at=int(guest.expires_at.replace(tzinfo=timezone.utc).timestamp()),
        raw_token=token,
    )


def guest_expiry(settings: Settings):
    return utcnow() + timedelta(days=settings.guest_token_ttl_days)


def _int_or_none(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
