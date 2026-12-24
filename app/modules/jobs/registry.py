"""Background jobs. Each job is a plain async function, so tests can call it directly.

Celery tasks and the in-process runner are thin wrappers around the same functions.
"""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable
from typing import Any

JobFn = Callable[..., Awaitable[Any]]
JOBS: dict[str, JobFn] = {}

_JOB_MODULES = (
    "app.modules.ai.jobs",
    "app.modules.conversations.jobs",
    "app.modules.files.jobs",
)


def job(name: str):
    def register(fn: JobFn) -> JobFn:
        JOBS[name] = fn
        return fn

    return register


def load_jobs() -> dict[str, JobFn]:
    for module in _JOB_MODULES:
        importlib.import_module(module)
    return JOBS
