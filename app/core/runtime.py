"""Everything a request handler or a background job needs, created once per process."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.session import make_engine, make_sessionmaker
from app.integrations.laravel.client import LaravelClient
from app.modules.auth.tokens import KeyProvider


@dataclass
class Runtime:
    settings: Settings
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    redis: Any
    keys: KeyProvider
    laravel: LaravelClient
    storage: Any
    dispatcher: Any = None
    ai_provider: Any = None
    extras: dict = field(default_factory=dict)

    @classmethod
    def create(cls, settings: Settings, *, redis=None, for_worker: bool = False, laravel: LaravelClient | None = None) -> Runtime:
        from app.modules.ai.providers import make_provider
        from app.modules.files.storage import make_storage
        from app.modules.jobs.dispatch import CeleryDispatcher, InProcessDispatcher

        engine = make_engine(settings, for_worker=for_worker)
        rt = cls(
            settings=settings,
            engine=engine,
            sessionmaker=make_sessionmaker(engine),
            redis=redis or aioredis.from_url(settings.redis_url, decode_responses=True, socket_timeout=3),
            keys=KeyProvider(settings),
            laravel=laravel or LaravelClient(settings),
            storage=make_storage(settings),
        )
        rt.dispatcher = InProcessDispatcher(rt) if settings.job_backend == "inprocess" else CeleryDispatcher()
        rt.ai_provider = make_provider(settings)
        return rt

    async def close(self) -> None:
        await self.dispatcher.close()
        await self.laravel.close()
        try:
            await self.redis.aclose()
        except Exception:  # noqa: BLE001
            pass
        await self.engine.dispose()
