"""Cancellation boundaries for durable watch state."""

from __future__ import annotations

import asyncio


async def async_drain_on_cancel[T](task: asyncio.Task[T]) -> T:
    """Wait for a write or rollback to finish, even if cancellation repeats."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A caller cancellation and entry unload can both cancel the waiter.
        draining = asyncio.gather(task, return_exceptions=True)
        while not draining.done():
            try:
                await asyncio.shield(draining)
            except asyncio.CancelledError:
                continue
        raise
