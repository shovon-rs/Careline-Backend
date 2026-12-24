"""Standalone outbox relay for production: `python -m app.workers.outbox_relay`.
Several can run; MySQL row locks (SKIP LOCKED) make sure each row is sent once."""

from __future__ import annotations

import asyncio
import signal

from app.core.config import get_settings
from app.core.logging import setup_logging
from app.core.runtime import Runtime
from app.modules.jobs.outbox import run_relay


async def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    rt = Runtime.create(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass
    try:
        await run_relay(rt, stop)
    finally:
        await rt.close()


if __name__ == "__main__":
    asyncio.run(main())
