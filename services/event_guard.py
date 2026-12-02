"""Breaker и Redis-буфер потребителя, подключённые к метрикам (ТЗ §15.2).

Breaker хранит состояние в Redis, если он настроен, и в памяти процесса, если Redis недоступен: сбой Redis
понижает защиту до одного процесса, но не останавливает обработку и не теряет событие. Буфер — временная
копия последних неудачных событий (по умолчанию 10 минут) для оператора. Событие в нём не единственное:
оно остаётся в очереди повтора, DLQ и `failed_events`.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from services.event_breaker import (
    CLOSED,
    HALF_OPEN,
    OPEN,
    CircuitBreaker,
    Decision,
    MemoryStore,
    RedisStore,
)
from services.event_metrics import METRICS
from services.event_redaction import redact_text, redact_value

try:
    from redis.asyncio import Redis
except ImportError:  # pragma: no cover - redis необязателен для локальных запусков и тестов
    Redis = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)
STATE_VALUE = {CLOSED: 0, HALF_OPEN: 1, OPEN: 2}
_breakers: dict[tuple[str, str | None], CircuitBreaker] = {}


class FallbackStore:
    """Redis как основное хранилище, память процесса как запасное. Состояние запасного не смешивается с Redis."""

    def __init__(self, primary: Any, fallback: MemoryStore, consumer: str) -> None:
        self._primary = primary
        self._fallback = fallback
        self._consumer = consumer
        self._degraded = False

    async def _call(self, method: str, *args: Any) -> Any:
        if self._primary is not None:
            try:
                result = await getattr(self._primary, method)(*args)
                self._degraded = False
                return result
            except Exception as exc:  # noqa: BLE001 - любой сбой Redis переводит breaker на память процесса
                if not self._degraded:
                    logger.warning("Breaker store unavailable", extra={"consumer": self._consumer, "error_type": type(exc).__name__})
                    METRICS.inc("event_breaker_store_degraded_total", {"consumer": self._consumer})
                self._degraded = True
        return await getattr(self._fallback, method)(*args)

    async def add_outcome(self, timestamp: float, failed: bool) -> None:
        await self._call("add_outcome", timestamp, failed)

    async def count_window(self, since: float) -> tuple[int, int]:
        return await self._call("count_window", since)

    async def clear_window(self) -> None:
        await self._call("clear_window")

    async def get(self, field: str) -> float | None:
        return await self._call("get", field)

    async def put(self, field: str, value: float, ttl: float) -> None:
        await self._call("put", field, value, ttl)

    async def incr(self, field: str, ttl: float) -> int:
        return await self._call("incr", field, ttl)

    async def drop(self, *fields: str) -> None:
        await self._call("drop", *fields)


def _announce(consumer: str, previous: str, current: str) -> None:
    METRICS.inc("event_breaker_transitions_total", {"consumer": consumer, "to": current})
    METRICS.set("event_breaker_state", STATE_VALUE[current], {"consumer": consumer})
    logger.warning("Circuit breaker changed state", extra={"consumer": consumer, "from_state": previous, "to_state": current})


def _redis_client(url: str | None) -> Any:
    if not url or Redis is None:
        return None
    try:
        return Redis.from_url(str(url), decode_responses=True)
    except Exception:  # noqa: BLE001
        return None


def breaker_for(config: Any) -> CircuitBreaker:
    """Один breaker на потребителя и адрес Redis. Настройки берутся из конфигурации потребителя."""
    key = (config.consumer_name, config.redis_url)
    breaker = _breakers.get(key)
    if breaker is None:
        client = _redis_client(config.redis_url)
        primary = None if client is None else RedisStore(client, f"event_resilience:{config.consumer_name}:breaker",
                                                         config.breaker.window_seconds)
        store = FallbackStore(primary, MemoryStore(), config.consumer_name)
        breaker = CircuitBreaker(config.consumer_name, config.breaker, store, clock=time.time, on_transition=_announce)
        _breakers[key] = breaker
        METRICS.set("event_breaker_state", 0, {"consumer": config.consumer_name})
    return breaker


async def circuit_decision(config: Any) -> Decision:
    decision = await breaker_for(config).allow()
    METRICS.set("event_breaker_state", STATE_VALUE[decision.state], {"consumer": config.consumer_name})
    return decision


async def record_outcome(config: Any, ok: bool) -> None:
    await breaker_for(config).record(ok)


def reset_guards() -> None:
    """Забывает breaker'ы процесса. Нужна тестам: клиент Redis привязан к циклу событий."""
    _breakers.clear()


async def buffer_event(config: Any, ctx: Any, error: str | None = None) -> None:
    """Кладёт копию неудачного события (`ctx`: event_id, event_name, payload, error, metadata) в Redis на
    `buffer.ttl_seconds`. Сбой Redis событие не теряет и не поднимается."""
    client = _redis_client(config.redis_url)
    if client is None:
        METRICS.inc("event_buffer_total", {"consumer": config.consumer_name, "result": "skipped"})
        return
    try:
        key = f"event_resilience:{config.consumer_name}:buffer"
        item = {
            "event_id": ctx.event_id, "event_name": ctx.event_name, "consumer_name": config.consumer_name,
            "routing_key": config.routing_key, "error": redact_text(error if error is not None else ctx.error),
            "payload": redact_value(ctx.payload)[0], "metadata": redact_value(ctx.metadata)[0],
            "buffered_at": datetime.now(timezone.utc).isoformat(),
        }
        await client.rpush(key, json.dumps(item, ensure_ascii=False, default=str))
        await client.ltrim(key, -config.buffer.max_items, -1)
        await client.expire(key, config.buffer.ttl_seconds)
        METRICS.inc("event_buffer_total", {"consumer": config.consumer_name, "result": "stored"})
    except Exception:  # noqa: BLE001 - буфер необязателен, событие остаётся в очереди повтора/DLQ/failed_events
        METRICS.inc("event_buffer_total", {"consumer": config.consumer_name, "result": "failed"})
    finally:
        await client.aclose()
