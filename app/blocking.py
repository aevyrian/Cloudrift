"""Finish filesystem/database work before cancellation releases its owner."""
import asyncio


async def finish_work(awaitable):
    """Preserve the whole operation, including lock acquisition, through caller cancellation."""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Keep the owner until its write or recovery has actually finished.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


async def run_blocking(function, /, *args, **kwargs):
    return await finish_work(asyncio.to_thread(function, *args, **kwargs))
