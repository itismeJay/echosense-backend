"""Fire-and-forget work that must never delay or fail the request that started it.

Tasks are kept referenced until they finish (asyncio only holds weak references) and
any exception is logged by type, never raised.
"""

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)

_tasks: set[asyncio.Task] = set()


def _finished(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "[BACKGROUND] task=%s failed reason=%s",
            task.get_name(),
            type(exc).__name__,
            exc_info=exc,
        )


def spawn(coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro, name=name)
    _tasks.add(task)
    task.add_done_callback(_finished)
    return task


def pending_count() -> int:
    return len(_tasks)


async def drain(timeout: float = 10.0) -> None:
    """Wait for every running background task (tests, graceful shutdown)."""

    while _tasks:
        _, still_running = await asyncio.wait(list(_tasks), timeout=timeout)
        if still_running:
            return
        # Finished tasks may have spawned more (e.g. push after fan-out): loop.
        await asyncio.sleep(0)
