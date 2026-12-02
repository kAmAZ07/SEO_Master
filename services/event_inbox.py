"""Inbox потребителя (ТЗ §15.1): запись о доставке, бизнес-эффект и следующий outbox в одной транзакции.

Прежняя схема «проверить processed → выполнить handler → отдельно отметить processed» не защищает
от двух одновременных доставок одного события и от падения между эффектом и отметкой. Здесь сначала
вставляется строка inbox (`INSERT ... ON CONFLICT DO NOTHING`), и только её вставивший выполняет эффект:
повторная или параллельная доставка ждёт коммита первой и затем видит конфликт. Откат транзакции
уничтожает и строку inbox, и эффект, поэтому повтор после сбоя выполнится заново целиком.

Сообщение подтверждается брокеру (`ack`) только после коммита. Повторы, `failed_events`, DLQ и breaker
остаются в `services.event_resilience`; этот модуль использует те же вспомогательные функции.
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Iterable

import aio_pika
from sqlalchemy import text
from sqlalchemy.orm import Session

from services import event_resilience as resilience
from services.event_envelope import EnvelopeError, read_envelope
from services.event_resilience import ResilientConsumerConfig

_CLAIM_SQL = text("""
    INSERT INTO public.processed_events
        (id, event_id, consumer_name, event_name, routing_key, payload, metadata, processed_at, created_at, updated_at)
    VALUES (:id, :event_id, :consumer_name, :event_name, :routing_key,
            CAST(:payload AS JSONB), CAST(:metadata AS JSONB), NOW(), NOW(), NOW())
    ON CONFLICT (consumer_name, event_id) DO NOTHING
    RETURNING id
""")
_RESOLVE_SQL = text("""
    UPDATE public.failed_events SET resolved = TRUE, resolved_at = NOW(), updated_at = NOW()
    WHERE consumer_name = :consumer_name AND event_id = :event_id AND resolved = FALSE
""")

AsyncHandler = Callable[[Any, dict[str, Any]], Awaitable[None]]
SyncHandler = Callable[[Session, dict[str, Any]], None]


def claim_inbox(session: Session, config: ResilientConsumerConfig, event_id: str,
                event_name: str | None, event: dict[str, Any], metadata: dict[str, Any]) -> bool:
    """`True`, если это первая доставка и вызывающий обязан выполнить эффект. Коммит за вызывающим."""
    params = resilience._event_params(config.consumer_name, event_id, event_name, config.routing_key, event, metadata)
    claimed = session.execute(_CLAIM_SQL, params).scalar_one_or_none() is not None
    if claimed:
        session.execute(_RESOLVE_SQL, {"consumer_name": config.consumer_name, "event_id": event_id})
    return claimed


def _is_valid(event: dict[str, Any], event_name: str | None) -> bool:
    """Конверт корректен. Тип берётся и из заголовка сообщения, если в теле его нет (прежний формат)."""
    try:
        read_envelope({**event, "event_type": event.get("event_type") or event.get("event_name") or event_name})
    except EnvelopeError:
        return False
    return True


async def _precheck(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig,
                    expected: Iterable[str | None] | None, record_invalid: Callable[..., Awaitable[None]],
                    ) -> tuple[dict[str, Any], str, str | None, dict[str, Any]] | None:
    """Общая подготовка: декодирование, фильтр по типу, проверка конверта, breaker. `None` — сообщение закрыто."""
    event, event_id, event_name, metadata = resilience._message_context(msg, config)
    if event is not None and expected is not None and event_name not in set(expected):
        await msg.ack()
        return None
    if event is None or not _is_valid(event, event_name):
        metadata.setdefault("decode_error", "envelope_invalid")
        await record_invalid(msg, config, event_id, event_name, metadata)
        return None
    if await resilience._is_circuit_open(config):
        await resilience._buffer_event(config, event_id, event_name, event, "circuit_open", metadata)
        await msg.reject(requeue=False)
        return None
    return event, event_id, event_name, metadata


async def _failed(msg: aio_pika.abc.AbstractIncomingMessage, config: ResilientConsumerConfig, attempt: int | None,
                  context: tuple[str, str | None, dict[str, Any], str, dict[str, Any]]) -> None:
    event_id, event_name, event, error, metadata = context
    await resilience._record_circuit_failure(config)
    await resilience._buffer_event(config, event_id, event_name, event, error, metadata)
    if attempt and await resilience._publish_retry(msg, config, attempt, event_id, event_name, event, error, metadata):
        return
    await msg.reject(requeue=False)


async def process_inbox_message(
    msg: aio_pika.abc.AbstractIncomingMessage,
    *,
    config: ResilientConsumerConfig,
    session_factory: Callable[[], Any],
    handler: AsyncHandler,
    expected_event_names: Iterable[str | None] | None = None,
) -> None:
    """Асинхронный потребитель: `handler(session, event)` работает в транзакции inbox."""

    async def record_invalid(m: Any, c: ResilientConsumerConfig, eid: str, name: str | None, meta: dict[str, Any]) -> None:
        await resilience._record_invalid_message(m, c, session_factory, eid, name, meta)

    ready = await _precheck(msg, config, expected_event_names, record_invalid)
    if ready is None:
        return
    event, event_id, event_name, metadata = ready
    try:
        async with session_factory() as session:
            claimed = await session.run_sync(claim_inbox, config, event_id, event_name, event, metadata)
            if claimed:
                await handler(session, event)
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - любая ошибка откатывает транзакцию и уходит в retry
        attempt = await resilience._record_failure_safely(config, session_factory, event_id, event_name, event, str(exc), metadata)
        await _failed(msg, config, attempt, (event_id, event_name, event, str(exc), metadata))
        return
    await resilience._reset_circuit(config)
    await msg.ack()


def _run_sync_transaction(session_factory: Callable[[], Session], handler: SyncHandler, config: ResilientConsumerConfig,
                          event: dict[str, Any], identity: tuple[str, str | None, dict[str, Any]]) -> bool:
    event_id, event_name, metadata = identity
    with session_factory() as db:
        try:
            claimed = claim_inbox(db, config, event_id, event_name, event, metadata)
            if claimed:
                handler(db, event)
            db.commit()
            return claimed
        except BaseException:
            db.rollback()
            raise


async def process_inbox_message_sync(
    msg: aio_pika.abc.AbstractIncomingMessage,
    *,
    config: ResilientConsumerConfig,
    session_factory: Callable[[], Session],
    handler: SyncHandler,
    expected_event_names: Iterable[str | None] | None = None,
) -> None:
    """Потребитель на синхронной `Session`: транзакция выполняется в потоке, цикл событий не блокируется."""

    async def record_invalid(m: Any, c: ResilientConsumerConfig, eid: str, name: str | None, meta: dict[str, Any]) -> None:
        await resilience._record_invalid_message_sync(m, c, session_factory, eid, name, meta)

    ready = await _precheck(msg, config, expected_event_names, record_invalid)
    if ready is None:
        return
    event, event_id, event_name, metadata = ready
    try:
        await asyncio.to_thread(_run_sync_transaction, session_factory, handler, config, event, (event_id, event_name, metadata))
    except Exception as exc:  # noqa: BLE001
        attempt = await resilience._record_failure_sync_safely(config, session_factory, event_id, event_name, event, str(exc), metadata)
        await _failed(msg, config, attempt, (event_id, event_name, event, str(exc), metadata))
        return
    await resilience._reset_circuit(config)
    await msg.ack()
