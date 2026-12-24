"""Called by Laravel only, over the private network, with a signed request."""

from __future__ import annotations

import json
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.core.runtime import Runtime
from app.core.signing import verify
from app.modules.auth.deps import get_rt
from app.modules.realtime import channels

router = APIRouter(prefix="/internal", tags=["internal"], include_in_schema=False)


class AccessChanged(BaseModel):
    user_id: int
    reason: Literal["logout", "disabled", "role_changed", "password_changed", "deleted"]


@router.post("/access-changed", status_code=204)
async def access_changed(request: Request, rt: Runtime = Depends(get_rt)):
    body = await request.body()
    if not await verify(rt.settings.internal_hmac_secret, "POST", request.url.path, body, request.headers, rt.redis):
        raise HTTPException(status_code=404, detail="Not found")
    data = AccessChanged.model_validate_json(body)
    key = f"u:{data.user_id}"
    # Tokens issued up to now are refused (for as long as any of them could still be valid).
    await rt.redis.set(f"careline:revoked:{key}", str(int(time.time())), ex=3600)
    # Open sockets close at once.
    await rt.redis.publish(channels.access(key), json.dumps({"type": "access.ended", "reason": data.reason}))
