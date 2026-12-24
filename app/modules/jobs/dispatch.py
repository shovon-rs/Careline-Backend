from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Protocol

from app.modules.jobs.registry import load_jobs

if TYPE_CHECKING:
    from app.core.runtime import Runtime

logger = logging.getLogger(__name__)


class Dispatcher(Protocol):
    async def dispatch(self, name: str, payload: dict[str, Any], delay_seconds: float = 0) -> None: ...


class InProcessDispatcher:
    """Runs jobs as asyncio tasks in this process. For development and tests."""

    def __init__(self, rt: Runtime):
        self._rt = rt
        self._tasks: set[asyncio.Task] = set()

    async def dispatch(self, name: str, payload: dict[str, Any], delay_seconds: float = 0) -> None:
        jobs = load_jobs()
        if name not in jobs:
            raise KeyError(f"unknown job {name}")
        task = asyncio.create_task(self._run(name, jobs[name], payload, delay_seconds))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, name, fn, payload, delay):
        if delay:
            await asyncio.sleep(delay)
        try:
            await fn(self._rt, **payload)
        except Exception:  # noqa: BLE001
            logger.exception("job failed", extra={"fields": {"job": name}})

    async def wait_idle(self, timeout: float = 5.0) -> None:
        """Tests: wait until queued jobs have finished."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self._tasks and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()


class CeleryDispatcher:
    async def dispatch(self, name: str, payload: dict[str, Any], delay_seconds: float = 0) -> None:
        from app.workers.celery_app import celery_app

        queue = "ai" if name.startswith("ai.") else "general"
        await asyncio.to_thread(celery_app.send_task, name, kwargs=payload, countdown=delay_seconds or None, queue=queue)

    async def close(self) -> None:
        return None
