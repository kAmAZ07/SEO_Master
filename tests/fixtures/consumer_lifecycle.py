"""Exercise the application lifecycle without a broker or database."""

import asyncio
import gc
import weakref
from unittest.mock import AsyncMock


async def check_consumers(module, monkeypatch, names):
    running = {}
    stopped = set()

    def worker(name):
        async def consume():
            running[name] = weakref.ref(asyncio.current_task())
            try:
                # No external waiter keeps this task alive on behalf of the app.
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                stopped.add(name)
        return consume

    monkeypatch.setattr(module, "init_db", AsyncMock())
    monkeypatch.setattr(module, "start_alerts", lambda: asyncio.create_task(worker("alerts")()))
    for name in names:
        monkeypatch.setattr(module, name, worker(name))

    expected = {*names, "alerts"}
    async with module.app.router.lifespan_context(module.app):
        await asyncio.sleep(0)
        gc.collect()
        assert set(running) == expected
        assert all(ref() is not None and not ref().done() for ref in running.values())
    assert stopped == expected
