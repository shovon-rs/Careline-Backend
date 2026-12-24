from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import fakeredis
import httpx
import jwt
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Settings, get_settings
from app.core.runtime import Runtime
from app.core.signing import _digest
from app.db.base import Base
from app.integrations.laravel.client import LaravelClient
from app.main import create_app
from app.modules.flags import service as flags

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = _KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
PUBLIC_PEM = _KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

HMAC_SECRET = "test-laravel-secret"
INTERNAL_SECRET = "test-internal-secret"


def make_token(
    user_id: int,
    user_type: str = "patient",
    *,
    support_role=None,
    mfa=True,
    ttl=300,
    iat=None,
    clinic_id=None,
    patient_id=None,
    wrong_key=False,
    aud="careline",
) -> str:
    now = int(time.time()) if iat is None else iat
    claims = {
        "iss": "dosevana",
        "aud": aud,
        "sub": str(user_id),
        "iat": now,
        "exp": now + ttl,
        "jti": uuid.uuid4().hex,
        "user_type": user_type,
        "clinic_id": clinic_id,
        "patient_id": patient_id,
        "amr": ["pwd", "mfa"] if mfa else ["pwd"],
    }
    if support_role:
        claims["support_role"] = support_role
    key = _OTHER_KEY if wrong_key else _KEY
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"})


class FakeLaravel:
    """Stands in for Dosevana. Checks the signature and the forwarded user token,
    and returns only that user's own data, like the real internal API must."""

    ORDERS = {
        101: [{"order_id": "DV-1001", "status": "shipped", "tracking_number": "1Z999"}],
        202: [{"order_id": "DV-2002", "status": "processing", "tracking_number": None}],
    }

    def __init__(self):
        self.calls: list[dict] = []
        self.notifications: list[dict] = []
        self.down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("laravel down")
        body = request.content or b""
        ts = int(request.headers.get("X-CareLine-Timestamp", "0"))
        nonce = request.headers.get("X-CareLine-Nonce", "")
        expected = _digest(HMAC_SECRET, ts, nonce, request.method, request.url.raw_path.decode(), body)
        if request.headers.get("X-CareLine-Signature") != expected:
            return httpx.Response(401, json={"status": "error"})
        path = request.url.path.removeprefix("/api/internal/support")
        user = None
        token = request.headers.get("X-CareLine-User-Token")
        if token:
            try:
                user = jwt.decode(token, PUBLIC_PEM, algorithms=["RS256"], audience="careline", issuer="dosevana")
            except jwt.PyJWTError:
                return httpx.Response(401, json={"status": "error"})
        self.calls.append({"path": path, "user": int(user["sub"]) if user else None, "params": dict(request.url.params)})
        if path == "/notify":
            self.notifications.append(json.loads(body))
            return httpx.Response(200, json={"status": "success", "data": {"queued": True}})
        if user is None:  # every other route needs the user's own token
            return httpx.Response(401, json={"status": "error"})
        uid = int(user["sub"])
        if path == "/profile":
            return httpx.Response(200, json={"status": "success", "data": {"display_name": f"User {uid}"}})
        if path == "/orders":
            return httpx.Response(200, json={"status": "success", "data": self.ORDERS.get(uid, [])})
        if path == "/refills":
            return httpx.Response(200, json={"status": "success", "data": []})
        if path == "/customer":
            if user.get("support_role") not in ("agent", "lead"):
                return httpx.Response(404, json={"status": "error"})
            target = int(request.url.params["user_id"])
            return httpx.Response(200, json={"status": "success", "data": {"user_id": target, "orders": self.ORDERS.get(target, [])}})
        return httpx.Response(404, json={"status": "error"})


@pytest.fixture
def fake_laravel() -> FakeLaravel:
    return FakeLaravel()


TEST_DB = os.environ.get("CARELINE_TEST_DATABASE_URL")  # e.g. a throwaway MySQL; tables are dropped!


@pytest.fixture
def settings(tmp_path) -> Settings:
    db = tmp_path / "careline.db"
    return Settings(
        env="test",
        database_url=TEST_DB or f"sqlite+aiosqlite:///{db.as_posix()}",
        jwt_public_key_pem=PUBLIC_PEM,
        laravel_base_url="http://laravel.test",
        laravel_hmac_secret=HMAC_SECRET,
        internal_hmac_secret=INTERNAL_SECRET,
        job_backend="inprocess",
        run_outbox_relay_in_process=True,
        outbox_poll_seconds=0.02,
        ai_debounce_seconds=0.15,
        offline_alert_delay_seconds=0.05,
        local_storage_dir=str(tmp_path / "uploads"),
        dev_skip_scan=True,
        rate_messages_per_minute=1000,
        rate_guest_creates_per_hour=1000,
        ws_reauth_seconds=300,
    )


@pytest.fixture
def client(settings, fake_laravel):
    if TEST_DB:
        # Build the schema through the real migrations (includes the MySQL full-text index).
        async def drop():
            engine = create_async_engine(TEST_DB)
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
                await conn.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
            await engine.dispose()

        asyncio.run(drop())
        os.environ["CARELINE_DATABASE_URL"] = TEST_DB
        get_settings.cache_clear()
        command.upgrade(AlembicConfig(str(Path(__file__).parents[1] / "alembic.ini")), "head")
    else:
        engine = create_engine(settings.database_url.replace("+aiosqlite", ""))
        Base.metadata.create_all(engine)
        engine.dispose()
    flags.clear_cache()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    def factory(s: Settings) -> Runtime:
        laravel = LaravelClient(s, transport=httpx.MockTransport(fake_laravel.handler))
        return Runtime.create(s, redis=redis, laravel=laravel)

    app = create_app(settings, runtime_factory=factory)
    with TestClient(app) as c:
        yield c
    flags.clear_cache()


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def wait_for(check: Callable[[], object], timeout: float = 5.0, interval: float = 0.03):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = check()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"condition not met in {timeout}s (last={last!r})")


def cid() -> str:
    return uuid.uuid4().hex


PATIENT_A = 101
PATIENT_B = 202
AGENT_1 = 9001
AGENT_2 = 9002
LEAD = 9100


@pytest.fixture
def tokens():
    return {
        "a": make_token(PATIENT_A, "patient", patient_id=5001, clinic_id=31),
        "b": make_token(PATIENT_B, "patient", patient_id=5002, clinic_id=32),
        "agent1": make_token(AGENT_1, "admin", support_role="agent"),
        "agent2": make_token(AGENT_2, "admin", support_role="agent"),
        "lead": make_token(LEAD, "admin", support_role="lead"),
    }


def start_chat(client: TestClient, token: str, text: str | None = None) -> dict:
    body: dict = {}
    if text:
        body["message"] = {"body": text, "client_message_id": cid()}
    resp = client.post("/v1/conversations", json=body, headers=auth(token))
    assert resp.status_code == 201, resp.text
    return resp.json()


def send(client: TestClient, token: str, conversation_id: str, text: str, client_message_id: str | None = None):
    return client.post(
        f"/v1/conversations/{conversation_id}/messages",
        json={"body": text, "client_message_id": client_message_id or cid()},
        headers=auth(token),
    )


def messages(client: TestClient, token: str, conversation_id: str, after: int = 0) -> list[dict]:
    resp = client.get(f"/v1/conversations/{conversation_id}/messages", params={"after_seq": after}, headers=auth(token))
    assert resp.status_code == 200, resp.text
    return resp.json()["messages"]


def enable_ai(client: TestClient, lead_token: str, enabled: bool = True, auto_reply: bool = True) -> None:
    """Turn the AI on. auto_reply=True is Stage B (the AI replies itself); False is Stage A (drafts only)."""
    resp = client.patch("/v1/inbox/flags/ai.enabled", json={"enabled": enabled, "audience": []}, headers=auth(lead_token))
    assert resp.status_code == 200, resp.text
    resp = client.patch("/v1/inbox/flags/ai.auto_reply", json={"enabled": auto_reply, "audience": []}, headers=auth(lead_token))
    assert resp.status_code == 200, resp.text
    flags.clear_cache()


def add_article(client: TestClient, lead_token: str, title: str, body: str, audience: str = "all") -> str:
    resp = client.post("/v1/inbox/articles", json={"title": title, "body": body, "audience": audience}, headers=auth(lead_token))
    assert resp.status_code == 201, resp.text
    art_id = resp.json()["id"]
    resp = client.patch(f"/v1/inbox/articles/{art_id}", json={"status": "approved"}, headers=auth(lead_token))
    assert resp.status_code == 200, resp.text
    return art_id
