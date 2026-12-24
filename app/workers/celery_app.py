"""Celery for production background work. Separate queues: `ai` and `general`.

Run:  celery -A app.workers.celery_app worker -Q ai,general   (add `-P solo` on Windows)
      celery -A app.workers.celery_app beat
Each task calls the same async job function the in-process runner uses.
"""

from __future__ import annotations

import asyncio

from celery import Celery

from app.core.config import get_settings
from app.modules.conversations.jobs import PERIODIC_JOBS
from app.modules.jobs.registry import load_jobs

settings = get_settings()
celery_app = Celery("careline", broker=settings.redis_url, backend=None)
celery_app.conf.update(
    task_acks_late=True,  # a crashed worker's task runs again; jobs are written to be safe to repeat
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="general",
    broker_transport_options={"visibility_timeout": 3600},
    beat_schedule={name: {"task": name, "schedule": every, "options": {"queue": "general"}} for name, every in PERIODIC_JOBS.items()},
)


def _runner(name: str):
    def run(**kwargs):
        from app.core.runtime import Runtime

        async def main():
            # Jobs write events to the outbox like the API does; the relay process sends them.
            rt = Runtime.create(settings, for_worker=True)
            try:
                return await load_jobs()[name](rt, **kwargs)
            finally:
                await rt.close()

        return asyncio.run(main())

    run.__name__ = name.replace(".", "_")
    return run


for _name in load_jobs():
    celery_app.task(name=_name, queue="ai" if _name.startswith("ai.") else "general")(_runner(_name))
