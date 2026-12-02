"""Relay outbox → RabbitMQ: аренда строки, отправка с подтверждением брокера, отметка результата.

Гарантия — at-least-once: если брокер подтвердил отправку, а отметка `published` не записалась, событие
уйдёт ещё раз с тем же `event_id`, и потребитель отбросит дубль по inbox. Отправка идёт вне транзакции БД:
аренда строки короткая, сеть не удерживает блокировки. Недоступность брокера или БД не завершает relay:
он ждёт и пробует снова без ручного перезапуска.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from time import monotonic
from typing import Any, AsyncContextManager, Awaitable, Callable, TypeVar

import aio_pika
from pamqp.commands import Basic
from sqlalchemy.orm import Session

from services.event_envelope import encode_envelope
from services.event_outbox import OutboxEvent, claim_event, finish_event

T = TypeVar("T")
RunDb = Callable[[Callable[[Session], T]], Awaitable[T]]

EVENT_EXCHANGE_NAME = "seo_master.events"
CONNECT_TIMEOUT_SECONDS = 5
PUBLISH_TIMEOUT_SECONDS = 15
DRAIN_DEADLINE_SECONDS = 15
DRAIN_MAX_EVENTS = 20
POLL_SECONDS = 1.0
FAILURE_PAUSE_SECONDS = 5.0

logger = logging.getLogger(__name__)


def async_db_runner(session_factory: Callable[[], AsyncContextManager[Any]]) -> RunDb:
    """Выполняет синхронную функцию над `AsyncSession` и коммитит результат."""

    async def run(function: Callable[[Session], T]) -> T:
        async with session_factory() as session:
            result = await session.run_sync(function)
            await session.commit()
            return result

    return run


def sync_db_runner(session_factory: Callable[[], Session]) -> RunDb:
    """То же для синхронной `Session`: работа уходит в поток, чтобы не блокировать цикл событий."""

    def execute(function: Callable[[Session], T]) -> T:
        with session_factory() as session:
            try:
                result = function(session)
                session.commit()
                return result
            except BaseException:
                session.rollback()
                raise

    async def run(function: Callable[[Session], T]) -> T:
        return await asyncio.to_thread(execute, function)

    return run


class BrokerPublisher:
    """Одно долгоживущее соединение с publisher confirms и mandatory-маршрутизацией."""

    def __init__(self, url: str, exchange_name: str = EVENT_EXCHANGE_NAME) -> None:
        self._url = url
        self._exchange_name = exchange_name
        self._connection: Any = None
        self._exchange: Any = None

    async def _ensure(self) -> Any:
        if self._exchange is not None and not self._connection.is_closed:
            return self._exchange
        await self.close()
        self._connection = await aio_pika.connect_robust(self._url, timeout=CONNECT_TIMEOUT_SECONDS)
        channel = await self._connection.channel(publisher_confirms=True, on_return_raises=True)
        self._exchange = await channel.declare_exchange(self._exchange_name, aio_pika.ExchangeType.TOPIC, durable=True)
        return self._exchange

    async def publish(self, event: OutboxEvent) -> None:
        exchange = await self._ensure()
        message = aio_pika.Message(
            body=encode_envelope(event.envelope), message_id=str(event.event_id),
            content_type="application/json", delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            headers={"event_id": str(event.event_id), "event_type": event.envelope["event_type"]},
        )
        confirmation = await exchange.publish(message, routing_key=event.routing_key, mandatory=True)
        if not isinstance(confirmation, Basic.Ack):
            raise aio_pika.exceptions.DeliveryError(None, None)

    async def close(self) -> None:
        connection, self._connection, self._exchange = self._connection, None, None
        if connection is not None and not connection.is_closed:
            await connection.close()


def error_code_for(exc: BaseException) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "publisher_timeout"
    if isinstance(exc, aio_pika.exceptions.DeliveryError):
        return "publisher_rejected"
    return "publisher_unavailable"


@dataclass(frozen=True)
class DrainLimits:
    max_events: int = DRAIN_MAX_EVENTS
    deadline_seconds: float = DRAIN_DEADLINE_SECONDS
    publish_timeout_seconds: float = PUBLISH_TIMEOUT_SECONDS


async def _publish_one(event: OutboxEvent, publish: Callable[[OutboxEvent], Awaitable[None]], timeout: float) -> str | None:
    try:
        await asyncio.wait_for(publish(event), timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - любая ошибка отправки возвращает событие в очередь
        logger.warning("outbox publish failed", extra={"event_id": str(event.event_id), "attempt": event.attempt,
                                                          "error_type": type(exc).__name__})
        return error_code_for(exc)
    return None


def _finish(event: OutboxEvent, now: Callable[[], datetime], error: str | None, session: Session) -> bool:
    return finish_event(session, event, now=now(), error_code=error)


async def drain_outbox(
    run_db: RunDb,
    publish: Callable[[OutboxEvent], Awaitable[None]],
    *,
    clock: Callable[[], datetime] | None = None,
    limits: DrainLimits | None = None,
) -> dict[str, int]:
    """Отправляет до `max_events` готовых событий. Возвращает счётчики для логов и метрик."""
    now = clock or (lambda: datetime.now(timezone.utc))
    limits = limits or DrainLimits()
    counts = {"published": 0, "failed": 0, "stale_lease": 0}
    deadline = monotonic() + limits.deadline_seconds
    while sum(counts.values()) < limits.max_events and monotonic() < deadline:
        event = await run_db(lambda s: claim_event(s, now=now()))
        if event is None:
            break
        error = await _publish_one(event, publish, limits.publish_timeout_seconds)
        recorded = await run_db(partial(_finish, event, now, error))
        counts["stale_lease" if not recorded else "failed" if error else "published"] += 1
    return counts


async def run_relay(
    run_db: RunDb,
    publisher: BrokerPublisher,
    stop: asyncio.Event,
    *,
    poll_seconds: float = POLL_SECONDS,
) -> None:
    """Постоянный цикл relay. Выходит только по сигналу `stop`."""
    try:
        while not stop.is_set():
            pause = poll_seconds
            try:
                counts = await drain_outbox(run_db, publisher.publish)
                pause = 0.0 if counts["published"] or counts["failed"] else poll_seconds
            except Exception as exc:  # noqa: BLE001 - БД недоступна: ждём и повторяем
                logger.error("outbox relay iteration failed", extra={"error_type": type(exc).__name__})
                pause = FAILURE_PAUSE_SECONDS
            try:
                await asyncio.wait_for(stop.wait(), timeout=pause)
            except asyncio.TimeoutError:
                continue
    finally:
        await publisher.close()


def start_relay(run_db: RunDb, rabbitmq_url: str | None) -> tuple[asyncio.Task[None] | None, asyncio.Event]:
    """Запускает relay фоновой задачей. Без адреса брокера события копятся в outbox и не теряются."""
    stop = asyncio.Event()
    if not rabbitmq_url:
        logger.warning("RabbitMQ URL is not configured; outbox events stay pending")
        return None, stop
    task = asyncio.create_task(run_relay(run_db, BrokerPublisher(rabbitmq_url), stop))
    return task, stop


async def stop_relay(task: asyncio.Task[None] | None, stop: asyncio.Event | None) -> None:
    """Просит relay остановиться и ждёт завершения текущего события."""
    if stop is not None:
        stop.set()
    if task is not None:
        await task
