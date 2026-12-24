"""Client for the Dosevana (Laravel) internal support API.

Rule: CareLine never just names a user. Every user-scoped call carries that user's own
signed chat token (or the staff member's token), and Laravel verifies it itself.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.core.config import Settings
from app.core.logging import request_id_var
from app.core.signing import sign

logger = logging.getLogger(__name__)

PREFIX = "/api/internal/support"


class LaravelUnavailable(Exception):
    pass


class LaravelClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self._settings = settings
        self._http = httpx.AsyncClient(
            base_url=settings.laravel_base_url,
            timeout=settings.laravel_timeout_seconds,
            transport=transport,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, *, user_token: str | None, params=None, body=None) -> Any:
        full_path = PREFIX + path
        content = json.dumps(body).encode() if body is not None else b""
        request = self._http.build_request(method, full_path, params=params, content=content or None)
        # Sign the exact path and query that will be sent.
        signed_path = request.url.raw_path.decode()
        headers = sign(self._settings.laravel_hmac_secret, method, signed_path, content)
        headers["Accept"] = "application/json"
        if content:
            headers["Content-Type"] = "application/json"
        if user_token:
            headers["X-CareLine-User-Token"] = user_token
        rid = request_id_var.get()
        if rid:
            headers["X-Request-ID"] = rid
        request.headers.update(headers)
        try:
            resp = await self._http.send(request)
        except httpx.HTTPError as exc:
            raise LaravelUnavailable(str(exc)) from exc
        if resp.status_code >= 500:
            raise LaravelUnavailable(f"laravel returned {resp.status_code}")
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            logger.warning("laravel refused request", extra={"fields": {"path": path, "status": resp.status_code}})
            return None
        data = resp.json()
        # Dosevana envelope: {"status", "status_code", "message", "data"}
        return data.get("data", data) if isinstance(data, dict) else data

    # --- Customer-scoped (user's own token) ---

    async def profile(self, user_token: str) -> dict | None:
        return await self._call("GET", "/profile", user_token=user_token)

    async def orders(self, user_token: str) -> list[dict] | None:
        return await self._call("GET", "/orders", user_token=user_token)

    async def tracking(self, user_token: str, order_ref: str) -> dict | None:
        return await self._call("GET", "/orders/tracking", user_token=user_token, params={"order": order_ref})

    async def refills(self, user_token: str) -> list[dict] | None:
        return await self._call("GET", "/refills", user_token=user_token)

    # --- Staff-scoped (staff member's token; Laravel checks the support role) ---

    async def customer_panel(self, staff_token: str, for_user_id: int) -> dict | None:
        return await self._call("GET", "/customer", user_token=staff_token, params={"user_id": for_user_id})

    async def staff_profile(self, staff_token: str) -> dict | None:
        return await self._call("GET", "/profile", user_token=staff_token)

    # --- Service-only: fixed templates, no message text ---

    async def notify(
        self, *, template: str, link: str, user_id: int | None = None, email: str | None = None, name: str | None = None
    ) -> bool:
        body = {"template": template, "link": link, "user_id": user_id, "email": email, "name": name}
        result = await self._call("POST", "/notify", user_token=None, body=body)
        return result is not None
