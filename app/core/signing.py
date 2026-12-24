"""Signed service-to-service requests (CareLine <-> Laravel).

Signature = HMAC-SHA256(secret, "{timestamp}\\n{nonce}\\n{METHOD}\\n{path}\\n{sha256(body)}").
The receiver rejects old timestamps and reused nonces, so a captured request cannot be replayed.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

MAX_SKEW_SECONDS = 300


def sign(secret: str, method: str, path: str, body: bytes, timestamp: int | None = None, nonce: str | None = None) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else timestamp
    nonce = nonce or secrets.token_hex(16)
    return {
        "X-CareLine-Timestamp": str(ts),
        "X-CareLine-Nonce": nonce,
        "X-CareLine-Signature": _digest(secret, ts, nonce, method, path, body),
    }


def _digest(secret: str, ts: int, nonce: str, method: str, path: str, body: bytes) -> str:
    message = f"{ts}\n{nonce}\n{method.upper()}\n{path}\n{hashlib.sha256(body).hexdigest()}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


async def verify(secret: str, method: str, path: str, body: bytes, headers, redis) -> bool:
    try:
        ts = int(headers.get("X-CareLine-Timestamp", ""))
    except ValueError:
        return False
    nonce = headers.get("X-CareLine-Nonce", "")
    given = headers.get("X-CareLine-Signature", "")
    if not nonce or not given or abs(time.time() - ts) > MAX_SKEW_SECONDS:
        return False
    if not hmac.compare_digest(_digest(secret, ts, nonce, method, path, body), given):
        return False
    # One-time nonce. SET NX fails if we have seen it in the last 10 minutes.
    return bool(await redis.set(f"careline:nonce:{nonce}", "1", nx=True, ex=MAX_SKEW_SECONDS * 2))
