from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from app.database import engine


def run_async[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Run one Celery task in its own loop without leaking pooled asyncpg connections.

    Celery's prefork workers call synchronous task functions repeatedly.  Each call
    uses ``asyncio.run`` and therefore owns a distinct event loop.  SQLAlchemy pool
    connections are loop-bound, so the pool must be disposed before that loop is
    closed or a later task can receive a connection attached to a dead loop.
    """

    async def isolated() -> T:
        try:
            return await coroutine
        finally:
            await engine.dispose()

    return asyncio.run(isolated())
