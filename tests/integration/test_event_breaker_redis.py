"""AL-16: breaker на настоящем Redis — общее состояние реплик, окно 5 минут, half-open.

Запуск: TEST_REDIS_URL=redis://127.0.0.1:6379/15 pytest tests/integration/test_event_breaker_redis.py
Без переменной тесты пропускаются. Используется отдельный префикс ключей, чужие данные не затрагиваются.
"""
import asyncio
import os
import uuid

import pytest

redis_asyncio = pytest.importorskip("redis.asyncio")

from services.event_breaker import (  # noqa: E402
    CLOSED,
    HALF_OPEN,
    OPEN,
    CircuitBreaker,
    RedisStore,
)
from services.event_settings import BreakerSettings  # noqa: E402

URL = os.environ.get("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_REDIS_URL is not set")


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


SETTINGS = BreakerSettings(window_seconds=300, min_calls=10, cooldown_seconds=30, probe_calls=10)


def make(client, prefix, clock):
    return CircuitBreaker("it", SETTINGS, RedisStore(client, prefix, SETTINGS.window_seconds), clock=clock)


async def scenario(body):
    client = redis_asyncio.from_url(URL)
    prefix = f"it:{uuid.uuid4().hex}"
    try:
        await body(client, prefix)
    finally:
        for key in await client.keys(f"{prefix}:*"):
            await client.delete(key)
        await client.aclose()


def test_two_replicas_share_one_window_and_state():
    async def body(client, prefix):
        clock = Clock()
        first, second = make(client, prefix, clock), make(client, prefix, clock)
        for _ in range(3):
            await first.record(False)
        for _ in range(3):
            await second.record(False)
        for _ in range(4):
            await first.record(True)
        # 6 ошибок из 10 вызовов (60% > 50%) записали две разные реплики: окно общее, breaker открыт у обеих
        assert await first.state() == OPEN and await second.state() == OPEN
        assert (await second.allow()).allowed is False

    asyncio.run(scenario(body))


def test_window_forgets_old_failures_and_half_open_recovers():
    async def body(client, prefix):
        clock = Clock()
        breaker = make(client, prefix, clock)
        for _ in range(10):
            await breaker.record(False)
        assert await breaker.state() == OPEN
        clock.now += 31
        decision = await breaker.allow()
        assert decision.allowed and decision.state == HALF_OPEN
        for _ in range(SETTINGS.probe_calls):
            await breaker.record(True)
        assert await breaker.state() == CLOSED
        clock.now += 301
        for _ in range(9):
            await breaker.record(False)
        assert await breaker.state() == CLOSED  # меньше min_calls в окне

    asyncio.run(scenario(body))


def test_concurrent_records_do_not_lose_outcomes():
    async def body(client, prefix):
        clock = Clock()
        replicas = [make(client, prefix, clock) for _ in range(5)]
        await asyncio.gather(*(r.record(i % 2 == 0) for i in range(40) for r in replicas[:1]),
                             *(r.record(True) for r in replicas[1:] for _ in range(8)))
        total, failed = await RedisStore(client, prefix, 300).count_window(clock.now - 300)
        assert total == 72 and failed == 20

    asyncio.run(scenario(body))


def test_guard_uses_real_redis_for_breaker_and_temporary_buffer():
    from services import event_guard
    from services.event_failures import FailureContext
    from services.event_resilience import ResilientConsumerConfig
    from services.event_settings import BufferSettings

    name = f"it-{uuid.uuid4().hex[:8]}"
    config = ResilientConsumerConfig(name, f"{name}.q", "audit.x", redis_url=URL,
                                     breaker=BreakerSettings(min_calls=4), buffer=BufferSettings(ttl_seconds=60, max_items=5))

    async def body():
        client = redis_asyncio.from_url(URL)
        event_guard.reset_guards()
        try:
            for _ in range(4):
                await event_guard.record_outcome(config, False)
            assert (await event_guard.circuit_decision(config)).allowed is False
            ctx = FailureContext("e1", "X", {"password": "hunter2", "n": 1}, "token=abc123 failed", {})
            for _ in range(7):
                await event_guard.buffer_event(config, ctx)
            key = f"event_resilience:{name}:buffer"
            items = await client.lrange(key, 0, -1)
            assert len(items) == 5 and 0 < await client.ttl(key) <= 60
            assert b"hunter2" not in b"".join(items) and b"abc123" not in b"".join(items)
        finally:
            for key in await client.keys(f"event_resilience:{name}:*"):
                await client.delete(key)
            await client.aclose()
            event_guard.reset_guards()

    asyncio.run(body())
