"""Устойчивая обработка событий потребителем (ТЗ §15.1–15.2).

Первая обработка плюс до трёх повторов через 10/60/300 секунд, затем DLQ. Повторы идут через очереди с TTL,
рабочий потребитель не засыпает. Breaker (`services.event_guard`) оценивает долю ошибок в окне 5 минут: пока он
открыт, событие откладывается в очередь повтора без расхода попытки и не уходит в DLQ. Неудачи записываются
в `public.failed_events` в замаскированном виде (`services.event_failures`).
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import (
    Any,
    AsyncContextManager,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)

import aio_pika
from pamqp.commands import Basic

from services import event_guard as guard
from services.event_failures import (  # noqa: F401 - часть публичного API модуля
    EVENT_TRACKING_READINESS,
    FailureContext,
    attempt_from_headers,
    ensure_event_tracking_tables,
    ensure_event_tracking_tables_sync,
    event_params,
    json_dumps,
    record_failure,
    record_failure_sync,
)
from services.event_failures import (
    event_processed as _event_processed,
)
from services.event_failures import (
    mark_processed as _mark_processed,
)
from services.event_metrics import METRICS
from services.event_settings import (
    RETRY_DELAYS_SECONDS,
    BreakerSettings,
    BufferSettings,
)

EVENT_EXCHANGE_NAME = "seo_master.events"
EVENT_DLX_NAME = "seo_master.events.dlx"


@dataclass(frozen=True)
class ResilientConsumerConfig:
    consumer_name: str
    queue_name: str
    routing_key: str
    exchange_name: str = EVENT_EXCHANGE_NAME
    dlx_name: str = EVENT_DLX_NAME
    retry_delays_seconds: Sequence[int] = RETRY_DELAYS_SECONDS
    redis_url: str | None = None
    breaker: BreakerSettings = field(default_factory=BreakerSettings.from_env)
    buffer: BufferSettings = field(default_factory=BufferSettings.from_env)


AsyncSessionFactory = Callable[[], AsyncContextManager[Any]]
AsyncEventHandler = Callable[[dict[str, Any]], Awaitable[None]]
SyncSessionFactory = Callable[[], Any]

# Имена прежнего API: другие модули и тесты обращаются к ним через `event_resilience`.
_event_params = event_params
_buffer_event = guard.buffer_event


def decode_event_body(body: bytes) -> dict[str, Any]:
    try:
        event = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Event body must be valid UTF-8 JSON") from exc
    if not isinstance(event, dict):
        raise ValueError("Event body must be a JSON object")
    return event


def extract_event_name(event: Mapping[str, Any], headers: Mapping[str, Any] | None = None) -> str | None:
    headers = headers or {}
    event_name = event.get("event_name") or event.get("event_type") or headers.get("event_type")
    if isinstance(event_name, bytes):
        event_name = event_name.decode("utf-8", errors="replace")
    return str(event_name) if event_name else None


def extract_required_event_id(event: Mapping[str, Any], headers: Mapping[str, Any] | None, body: bytes) -> str:
    headers = headers or {}
    event_id = event.get("event_id") or headers.get("event_id")
    if isinstance(event_id, bytes):
        event_id = event_id.decode("utf-8", errors="replace")
    if event_id:
        return str(event_id)
    body_hash = hashlib.sha256(body).hexdigest()[:32]
    raise ValueError(f"event_id is required by event-bus contract; fallback_id=missing:{body_hash}")


async def _declare_retry_queues(channel: aio_pika.abc.AbstractChannel, config: ResilientConsumerConfig) -> None:
    retry_exchange = await channel.declare_exchange(
        f"{config.exchange_name}.retry", aio_pika.ExchangeType.TOPIC, durable=True,
    )
    for delay_seconds in config.retry_delays_seconds:
        retry_queue = await channel.declare_queue(
            f"{config.queue_name}.retry.{delay_seconds}s",
            durable=True,
            arguments={
                "x-message-ttl": int(delay_seconds) * 1000,
                "x-dead-letter-exchange": config.exchange_name,
                "x-dead-letter-routing-key": config.routing_key,
            },
        )
        await retry_queue.bind(retry_exchange, routing_key=f"{config.queue_name}.retry.{delay_seconds}s")


async def declare_resilient_queue(
    channel: aio_pika.abc.AbstractChannel,
    config: ResilientConsumerConfig,
) -> aio_pika.abc.AbstractQueue:
    exchange = await channel.declare_exchange(config.exchange_name, aio_pika.ExchangeType.TOPIC, durable=True)
    dlx = await channel.declare_exchange(config.dlx_name, aio_pika.ExchangeType.TOPIC, durable=True)
    dlq = await channel.declare_queue(f"{config.queue_name}.dlq", durable=True)
    await dlq.bind(dlx, routing_key=f"{config.queue_name}.dead")
    await _declare_retry_queues(channel, config)
    queue = await channel.declare_queue(
        config.queue_name,
        durable=True,
        arguments={
            "x-dead-letter-exchange": config.dlx_name,
            "x-dead-letter-routing-key": f"{config.queue_name}.dead",
        },
    )
    await queue.bind(exchange, routing_key=config.routing_key)
    return queue


def _count(config: ResilientConsumerConfig, outcome: str) -> None:
    METRICS.inc("event_processed_total", {"consumer": config.consumer_name, "outcome": outcome})


async def _admit(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig, ctx: FailureContext) -> bool:
    """Breaker пропускает обработку. Иначе событие откладывается без расхода попытки."""
    decision = await guard.circuit_decision(config)
    if decision.allowed:
        return True
    await _defer_open_circuit(msg, config, ctx, decision.retry_after)
    return False


async def _defer_open_circuit(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig,
                              ctx: FailureContext, retry_after: float) -> None:
    delays = sorted(int(item) for item in config.retry_delays_seconds)
    delay = next((item for item in delays if item >= retry_after), delays[-1])
    deferrals = attempt_from_headers({"x-retry-attempt": (msg.headers or {}).get("x-circuit-deferrals", 0)}) + 1
    if await _publish_delayed(msg, config, delay, ctx, {"x-circuit-deferrals": deferrals}):
        _count(config, "deferred")
        return
    await _record_failure_safely(config, _NO_STORE, ctx, msg.headers)
    METRICS.inc("event_dlq_total", {"consumer": config.consumer_name, "reason": "defer_failed"})
    await msg.reject(requeue=False)


async def _publish_delayed(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig,
                           delay: int, ctx: FailureContext, extra: Mapping[str, Any]) -> bool:
    """Кладёт то же сообщение в очередь с задержкой `delay`, затем подтверждает исходное. `False`, если не вышло."""
    try:
        headers = {**dict(msg.headers or {}), "event_id": ctx.event_id, "event_type": ctx.event_name,
                   "x-retry-delay-seconds": delay, "x-original-queue": config.queue_name,
                   "x-original-routing-key": config.routing_key, **extra}
        properties = Basic.Properties(content_type=getattr(msg, "content_type", None) or "application/json",
                                      delivery_mode=2, headers=headers)
        # У входящего сообщения канал aiormq: exchange повтора объявлен в declare_resilient_queue, публикуем в него.
        confirm = await msg.channel.basic_publish(
            bytes(msg.body), exchange=f"{config.exchange_name}.retry",
            routing_key=f"{config.queue_name}.retry.{delay}s", properties=properties,
        )
        if isinstance(confirm, (Basic.Nack, Basic.Reject)):
            raise RuntimeError("broker did not confirm the retry message")
        await msg.ack()
        return True
    except Exception as exc:  # noqa: BLE001 - не вышло опубликовать: событие остаётся в буфере и уйдёт в DLQ
        await _buffer_event(config, ctx, f"retry_publish_failed: {exc}")
        return False


async def _publish_retry(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig,
                         attempt: int, ctx: FailureContext) -> bool:
    """Повтор по расписанию 10/60/300 с. `False`, если повторы исчерпаны или публикация не удалась."""
    index = attempt - 1
    if index < 0 or index >= len(config.retry_delays_seconds):
        return False
    delay = int(config.retry_delays_seconds[index])
    extra = {"x-retry-attempt": attempt, "x-last-error": ctx.error[:512]}
    if not await _publish_delayed(msg, config, delay, ctx, extra):
        return False
    METRICS.inc("event_retry_total", {"consumer": config.consumer_name, "delay_seconds": str(delay)})
    return True


async def _fail(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig,
                attempt: int, ctx: FailureContext) -> None:
    """Сбой обработки: учесть в breaker, положить в буфер, повторить по расписанию или отправить в DLQ."""
    await guard.record_outcome(config, False)
    _count(config, "error")
    await _buffer_event(config, ctx)
    if await _publish_retry(msg, config, attempt, ctx):
        return
    reason = "retries_exhausted" if attempt > len(config.retry_delays_seconds) else "retry_publish_failed"
    METRICS.inc("event_dlq_total", {"consumer": config.consumer_name, "reason": reason})
    await msg.reject(requeue=False)


async def _succeeded(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig,
                     ctx: FailureContext, started: float, duplicate: bool = False) -> None:
    await guard.record_outcome(config, True)
    labels = {"consumer": config.consumer_name}
    if duplicate:
        _count(config, "duplicate")
    else:
        _count(config, "ok")
        METRICS.observe("event_processing_seconds", time.monotonic() - started, labels)
        latency = ctx.metadata.get("queue_latency_ms")
        if isinstance(latency, (int, float)):
            METRICS.observe("event_latency_seconds", latency / 1000.0, labels)
    await msg.ack()


async def _transaction(config: ResilientConsumerConfig, session_factory: AsyncSessionFactory, handler: AsyncEventHandler,
                       event: dict[str, Any], ctx: FailureContext) -> bool:
    """Выполняет handler и отмечает событие обработанным. `False`, если это уже обработанный дубль."""
    async with session_factory() as session:
        await ensure_event_tracking_tables(session)
        if await _event_processed(session, config.consumer_name, ctx.event_id):
            return False
    await handler(event)
    async with session_factory() as session:
        await ensure_event_tracking_tables(session)
        await _mark_processed(session, event_params(config.consumer_name, ctx.event_id, ctx.event_name,
                                                    config.routing_key, event, ctx.metadata))
        await session.commit()
    return True


async def process_resilient_message(
    msg: aio_pika.abc.AbstractIncomingMessage,
    *,
    config: ResilientConsumerConfig,
    session_factory: AsyncSessionFactory,
    handler: AsyncEventHandler,
    expected_event_names: Iterable[str | None] | None = None,
) -> None:
    event, event_id, event_name, metadata = _message_context(msg, config)
    ctx = FailureContext(event_id, event_name, event or {}, "", metadata)
    if event is None:
        await _record_invalid_message(msg, config, session_factory, ctx)
        return
    if expected_event_names is not None and event_name not in set(expected_event_names):
        await msg.ack()
        return
    if not await _admit(msg, config, ctx):
        return
    started = time.monotonic()
    try:
        done = await _transaction(config, session_factory, handler, event, ctx)
    except Exception as exc:  # noqa: BLE001 - любая ошибка уходит в повтор по расписанию
        failed = FailureContext(event_id, event_name, event, str(exc), metadata)
        attempt = await _record_failure_safely(config, session_factory, failed, msg.headers)
        await _fail(msg, config, attempt, failed)
        return
    await _succeeded(msg, config, ctx, started, duplicate=not done)


def _message_context(
    msg: aio_pika.abc.AbstractIncomingMessage,
    config: ResilientConsumerConfig,
) -> tuple[dict[str, Any] | None, str, str | None, dict[str, Any]]:
    body = bytes(msg.body)
    headers = dict(msg.headers or {})
    metadata = {
        "headers": _json_safe(headers),
        "queue_name": config.queue_name,
        "routing_key": getattr(msg, "routing_key", None) or config.routing_key,
        "delivery_tag": getattr(msg, "delivery_tag", None),
        "retry_policy_seconds": list(config.retry_delays_seconds),
        "received_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        event = decode_event_body(body)
        event_name = extract_event_name(event, headers)
        event_id = extract_required_event_id(event, headers, body)
        produced_at = event.get("produced_at") or event.get("occurred_at")
        latency_ms = _latency_ms(produced_at) if isinstance(produced_at, str) else None
        if latency_ms is not None:
            metadata["queue_latency_ms"] = latency_ms
        return event, event_id, event_name, metadata
    except Exception as exc:  # noqa: BLE001 - любое повреждение сообщения означает невалидное событие
        fallback_id = f"invalid:{hashlib.sha256(body).hexdigest()[:32]}"
        metadata["raw_body_sha256"] = hashlib.sha256(body).hexdigest()
        metadata["decode_error"] = str(exc)
        metadata["raw_body"] = body.decode("utf-8", errors="replace")[:4096]
        return None, fallback_id, "InvalidEvent", metadata


def _invalid_context(ctx: FailureContext) -> FailureContext:
    """Невалидное сообщение: в payload только отпечаток, исходный текст остаётся в замаскированном metadata."""
    error = str(ctx.metadata.get("decode_error", "invalid_event"))
    payload = ctx.payload or {"invalid": True, "raw_body_sha256": ctx.metadata.get("raw_body_sha256")}
    return FailureContext(ctx.event_id, ctx.event_name, payload, error, ctx.metadata)


async def _close_invalid(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig,
                         ctx: FailureContext) -> None:
    """Битое сообщение не повторяется и не влияет на breaker: оно не говорит о состоянии зависимостей."""
    _count(config, "invalid")
    await _buffer_event(config, ctx)
    METRICS.inc("event_dlq_total", {"consumer": config.consumer_name, "reason": "invalid"})
    await msg.reject(requeue=False)


async def _record_invalid_message(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig,
                                  session_factory: AsyncSessionFactory, ctx: FailureContext) -> None:
    invalid = _invalid_context(ctx)
    await _record_failure_safely(config, session_factory, invalid, msg.headers)
    await _close_invalid(msg, config, invalid)


async def _record_invalid_message_sync(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig,
                                       session_factory: SyncSessionFactory, ctx: FailureContext) -> None:
    invalid = _invalid_context(ctx)
    await _record_failure_sync_safely(config, session_factory, invalid, msg.headers)
    await _close_invalid(msg, config, invalid)


async def _record_failure_safely(config: ResilientConsumerConfig, session_factory: AsyncSessionFactory,
                                 ctx: FailureContext, headers: Any = None) -> int:
    return await record_failure(config, session_factory, ctx, headers)


async def _record_failure_sync_safely(config: ResilientConsumerConfig, session_factory: SyncSessionFactory,
                                      ctx: FailureContext, headers: Any = None) -> int:
    return await record_failure_sync(config, session_factory, ctx, headers)


class _NoStore:
    """Заглушка фабрики сеансов для записи сбоя, когда БД не нужна: запись уйдёт только в буфер."""

    def __call__(self) -> Any:
        raise RuntimeError("store not configured")


_NO_STORE = _NoStore()

def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False, default=str)
        return value
    except Exception:  # noqa: BLE001 - нечитаемое значение превращается в строку
        return str(value)


def _latency_ms(produced_at: str) -> int | None:
    try:
        produced = datetime.fromisoformat(produced_at.replace("Z", "+00:00"))
        if produced.tzinfo is None:
            produced = produced.replace(tzinfo=timezone.utc)
        return max(0, int((datetime.now(timezone.utc) - produced).total_seconds() * 1000))
    except Exception:  # noqa: BLE001 - неверная дата даёт «задержка неизвестна»
        return None
