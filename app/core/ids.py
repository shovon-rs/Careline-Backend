from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone

from ulid import ULID


def new_public_id() -> str:
    """Random, sortable ID for URLs. Never expose the number primary key."""
    return str(ULID()).lower()


def new_secret(prefix: str = "", nbytes: int = 32) -> str:
    return prefix + secrets.token_urlsafe(nbytes)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def utcnow() -> datetime:
    # Naive UTC everywhere in the database, so MySQL and SQLite behave the same.
    return datetime.now(timezone.utc).replace(tzinfo=None)
