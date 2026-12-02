"""Состояние потребителей событий: heartbeat, supervisor с переподключением, live/ready/degraded (ТЗ §15.3).

`live` — процесс отвечает. `ready` — каждый зарегистрированный потребитель подключён и недавно слал
heartbeat. `degraded` — всё работает, но есть открытый breaker или потребитель в переподключении:
сервис принимает запросы, а события обрабатываются с задержкой.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from services.event_metrics import METRICS
from services.event_redaction import redact_text

logger = logging.getLogger(__name__)
BACKOFF_SECONDS = (1.0, 2.0, 5.0, 10.0, 30.0)
BREAKER_OPEN_VALUE = 2.0


@dataclass
class ConsumerState:
    connected: bool = False
    last_heartbeat: float = 0.0
    restarts: int = 0
    last_error: str | None = None


class HealthRegistry:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock, self._lock = clock, threading.Lock()
        self._consumers: dict[str, ConsumerState] = {}

    def register(self, name: str) -> None:
        with self._lock:
            self._consumers.setdefault(name, ConsumerState())
        METRICS.set("event_consumer_up", 0, {"consumer": name})

    def heartbeat(self, name: str) -> None:
        with self._lock:
            state = self._consumers.setdefault(name, ConsumerState())
            state.last_heartbeat = self._clock()
        METRICS.set("event_consumer_heartbeat_timestamp", self._clock(), {"consumer": name})

    def mark(self, name: str, connected: bool, error: str | None = None) -> None:
        with self._lock:
            state = self._consumers.setdefault(name, ConsumerState())
            state.connected = connected
            state.last_error = None if connected else (redact_text(error, 300) if error else state.last_error)
            if not connected and error is not None:
                state.restarts += 1
        METRICS.set("event_consumer_up", 1 if connected else 0, {"consumer": name})

    def snapshot(self, stale_seconds: float = 120.0) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            items = {name: ConsumerState(s.connected, s.last_heartbeat, s.restarts, s.last_error) for name, s in self._consumers.items()}
        consumers = {name: _describe(state, now, stale_seconds) for name, state in items.items()}
        return {"live": True, "ready": all(c["healthy"] for c in consumers.values()),
                "degraded": _degraded(consumers), "consumers": consumers}

    def reset(self) -> None:
        with self._lock:
            self._consumers.clear()


def _describe(state: ConsumerState, now: float, stale: float) -> dict[str, Any]:
    age = (now - state.last_heartbeat) if state.last_heartbeat else None
    fresh = age is not None and age <= stale
    return {"connected": state.connected, "heartbeat_age_seconds": age, "restarts": state.restarts,
            "last_error": state.last_error, "healthy": state.connected and fresh}


def _degraded(consumers: dict[str, dict[str, Any]]) -> bool:
    breaker_open = any(value >= BREAKER_OPEN_VALUE for value in _breaker_values(consumers))
    reconnecting = any(not c["connected"] and c["restarts"] > 0 for c in consumers.values())
    return breaker_open or reconnecting


def _breaker_values(consumers: dict[str, dict[str, Any]]) -> list[float]:
    return [METRICS.value("event_breaker_state", {"consumer": name}) for name in consumers]


HEALTH = HealthRegistry()


async def heartbeat_loop(name: str, interval: float = 15.0, registry: HealthRegistry = HEALTH) -> None:
    while True:
        registry.heartbeat(name)
        await asyncio.sleep(interval)


async def supervise(name: str, run_once: Callable[[], Awaitable[None]], *, registry: HealthRegistry = HEALTH,
                    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, max_cycles: int | None = None) -> None:
    """Запускает `run_once` (долгоживущий потребитель) и перезапускает при сбое с нарастающей паузой.

    Нормальный возврат без исключения считается потерей соединения. `CancelledError` пробрасывается.
    """
    registry.register(name)
    cycles = 0
    while max_cycles is None or cycles < max_cycles:
        delay = BACKOFF_SECONDS[min(cycles, len(BACKOFF_SECONDS) - 1)]
        registry.mark(name, True)
        registry.heartbeat(name)
        beat = asyncio.create_task(heartbeat_loop(name, registry=registry))
        try:
            await run_once()
            error = "consumer stopped"
        except asyncio.CancelledError:
            registry.mark(name, False)
            raise
        except Exception as exc:  # noqa: BLE001 - потребитель должен пережить любой сбой
            error = f"{type(exc).__name__}: {exc}"[:300]
            logger.warning("consumer %s failed: %s", name, error)
        finally:
            beat.cancel()
        registry.mark(name, False, error)
        cycles += 1
        await sleep(delay)


async def _watch_depth(channel: Any, queue_name: str, interval: float = 15.0) -> None:
    while True:
        try:
            queue = await channel.declare_queue(queue_name, passive=True)
            METRICS.set("event_queue_depth", queue.declaration_result.message_count, {"consumer": queue_name})
        except Exception:  # noqa: BLE001 - глубина очереди нужна для алертов, но не для работы
            logger.debug("queue depth probe failed", exc_info=True)
        await asyncio.sleep(interval)


async def consume_forever(config: Any, rabbitmq_url: str, process: Callable[[Any], Awaitable[None]]) -> None:
    """Подключается к брокеру, читает очередь потребителя и переподключается после сбоев (под supervisor)."""
    import aio_pika

    from services.event_resilience import declare_resilient_queue

    async def run_once() -> None:
        connection = await aio_pika.connect_robust(rabbitmq_url)
        async with connection:
            channel = await connection.channel()
            queue = await declare_resilient_queue(channel, config)
            depth = asyncio.create_task(_watch_depth(channel, config.queue_name))
            try:
                async with queue.iterator() as messages:
                    async for message in messages:
                        await process(message)
                        await asyncio.sleep(0)
            finally:
                depth.cancel()

    await supervise(config.consumer_name, run_once)


def events_router(stale_seconds: float = 120.0) -> Any:
    """FastAPI-маршруты: `/health/events` (live/ready/degraded) и `/metrics/events` (Prometheus)."""
    from fastapi import APIRouter
    from fastapi.responses import JSONResponse, PlainTextResponse

    router = APIRouter()

    @router.get("/health/events")
    async def events_health() -> JSONResponse:
        snapshot = HEALTH.snapshot(stale_seconds)
        status = "unavailable" if not snapshot["ready"] else ("degraded" if snapshot["degraded"] else "ok")
        return JSONResponse({"status": status, **snapshot}, status_code=200 if snapshot["ready"] else 503)

    @router.get("/metrics/events")
    async def events_metrics() -> PlainTextResponse:
        return PlainTextResponse(METRICS.render(), media_type="text/plain; version=0.0.4")

    return router
