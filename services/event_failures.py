"""Запись неудачных событий в `public.failed_events` (ТЗ §15.1).

Контекст сбоя хранится замаскированным: текст ошибки, заголовки, тело сообщения и payload проходят через
`services.event_redaction`. Если при этом что-то изменилось, в `metadata.redacted` пишется `true`, и такое событие
нельзя воспроизвести как исходное (см. `services.event_replay`). Номер попытки берётся из таблицы; при недоступной
БД запасным источником служит заголовок `x-retry-attempt` самого сообщения, чтобы повтор не терялся.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import text

from services.event_guard import buffer_event
from services.event_redaction import redact_text, redact_value

EVENT_TRACKING_READINESS = (
    "SELECT id,event_id,consumer_name,event_name,routing_key,payload,metadata,processed_at,created_at,updated_at FROM public.processed_events LIMIT 0",
    "SELECT id,event_id,consumer_name,event_name,routing_key,payload,error,attempt,retry_policy,next_retry_at,resolved,resolved_at,failed_at,metadata,created_at,updated_at FROM public.failed_events LIMIT 0",
)

_NEXT_ATTEMPT_SQL = "SELECT attempt FROM public.failed_events WHERE consumer_name = :consumer_name AND event_id = :event_id"
_RECORD_FAILURE_SQL = """
INSERT INTO public.failed_events (
    id, event_id, consumer_name, event_name, routing_key, payload, error, attempt,
    retry_policy, next_retry_at, resolved, resolved_at, failed_at, metadata, created_at, updated_at
)
VALUES (
    :id, :event_id, :consumer_name, :event_name, :routing_key, CAST(:payload AS JSONB),
    :error, :attempt, CAST(:retry_policy AS JSONB),
    NOW() + (:retry_delay_seconds * INTERVAL '1 second'), FALSE, NULL, NOW(),
    CAST(:metadata AS JSONB), NOW(), NOW()
)
ON CONFLICT (consumer_name, event_id)
DO UPDATE SET
    event_name = EXCLUDED.event_name,
    routing_key = EXCLUDED.routing_key,
    payload = EXCLUDED.payload,
    error = EXCLUDED.error,
    attempt = EXCLUDED.attempt,
    retry_policy = EXCLUDED.retry_policy,
    next_retry_at = EXCLUDED.next_retry_at,
    resolved = FALSE,
    resolved_at = NULL,
    failed_at = NOW(),
    metadata = EXCLUDED.metadata,
    updated_at = NOW()
"""


@dataclass(frozen=True)
class FailureContext:
    """Что известно о неудачно обработанном событии."""

    event_id: str
    event_name: str | None
    payload: dict[str, Any]
    error: str
    metadata: dict[str, Any]


async def ensure_event_tracking_tables(session: Any) -> None:
    for statement in EVENT_TRACKING_READINESS:
        await session.execute(text(statement))


def ensure_event_tracking_tables_sync(session: Any) -> None:
    for statement in EVENT_TRACKING_READINESS:
        session.execute(text(statement))


def tracking_id(consumer_name: str, event_id: str) -> str:
    raw = f"{consumer_name}:{event_id}"
    if len(raw) <= 255:
        return raw
    return f"{consumer_name}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def event_params(consumer_name: str, event_id: str, event_name: str | None, routing_key: str,
                 payload: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": tracking_id(consumer_name, event_id), "event_id": event_id, "consumer_name": consumer_name,
        "event_name": event_name, "routing_key": routing_key,
        "payload": json_dumps(payload), "metadata": json_dumps(metadata),
    }


def failure_params(config: Any, ctx: FailureContext, attempt: int) -> dict[str, Any]:
    """Параметры записи без секретов. Номер попытки определяет задержку следующего повтора."""
    payload, payload_changed = redact_value(ctx.payload)
    metadata, metadata_changed = redact_value(ctx.metadata)
    if payload_changed or metadata_changed:
        metadata = {**metadata, "redacted": True, "payload_redacted": payload_changed}
    index = attempt - 1
    delays = config.retry_delays_seconds
    delay = delays[index] if 0 <= index < len(delays) else None
    return {
        **event_params(config.consumer_name, ctx.event_id, ctx.event_name, config.routing_key, payload, metadata),
        "error": redact_text(ctx.error), "attempt": attempt,
        "retry_policy": json_dumps(list(delays)),
        "retry_delay_seconds": int(delay) if delay is not None else None,
    }


def attempt_from_headers(headers: Any) -> int:
    """Сколько повторов уже было по заголовку сообщения. Некорректное значение считается нулём."""
    try:
        value = int((headers or {}).get("x-retry-attempt", 0))
    except (TypeError, ValueError):
        return 0
    return max(0, min(value, 1000))


def _record_sync(config: Any, factory: Callable[[], Any], ctx: FailureContext) -> int:
    db = factory()
    try:
        ensure_event_tracking_tables_sync(db)
        current = db.execute(text(_NEXT_ATTEMPT_SQL), {"consumer_name": config.consumer_name, "event_id": ctx.event_id}).scalar_one_or_none()
        attempt = int(current or 0) + 1
        db.execute(text(_RECORD_FAILURE_SQL), failure_params(config, ctx, attempt))
        db.commit()
        return attempt
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


async def record_failure(config: Any, session_factory: Callable[[], Any], ctx: FailureContext, headers: Any = None) -> int:
    """Записывает сбой и возвращает номер попытки. При сбое БД возвращает попытку по заголовку, не `None`."""
    try:
        async with session_factory() as session:
            await ensure_event_tracking_tables(session)
            current = (await session.execute(text(_NEXT_ATTEMPT_SQL), {"consumer_name": config.consumer_name, "event_id": ctx.event_id})).scalar_one_or_none()
            attempt = int(current or 0) + 1
            await session.execute(text(_RECORD_FAILURE_SQL), failure_params(config, ctx, attempt))
            await session.commit()
            return attempt
    except Exception as exc:  # noqa: BLE001 - БД недоступна: повтор строится по заголовку, событие не теряется
        await buffer_event(config, ctx, f"failed_event_store_unavailable: {exc}; original_error: {ctx.error}")
        return attempt_from_headers(headers) + 1


async def record_failure_sync(config: Any, session_factory: Callable[[], Any], ctx: FailureContext, headers: Any = None) -> int:
    """Вариант для синхронной `Session`: работа с БД выполняется в потоке и не блокирует цикл событий."""
    try:
        return await asyncio.to_thread(_record_sync, config, session_factory, ctx)
    except Exception as exc:  # noqa: BLE001
        await buffer_event(config, ctx, f"failed_event_store_unavailable: {exc}; original_error: {ctx.error}")
        return attempt_from_headers(headers) + 1


_PROCESSED_SQL = """
SELECT 1 FROM public.processed_events WHERE consumer_name = :consumer_name AND event_id = :event_id LIMIT 1
"""
_MARK_PROCESSED_SQL = """
INSERT INTO public.processed_events (
    id, event_id, consumer_name, event_name, routing_key, payload, metadata, processed_at, created_at, updated_at
)
VALUES (
    :id, :event_id, :consumer_name, :event_name, :routing_key,
    CAST(:payload AS JSONB), CAST(:metadata AS JSONB), NOW(), NOW(), NOW()
)
ON CONFLICT (consumer_name, event_id)
DO UPDATE SET
    event_name = EXCLUDED.event_name,
    routing_key = EXCLUDED.routing_key,
    payload = EXCLUDED.payload,
    metadata = EXCLUDED.metadata,
    processed_at = NOW(),
    updated_at = NOW()
"""
_RESOLVE_FAILURE_SQL = """
UPDATE public.failed_events
SET resolved = TRUE, resolved_at = NOW(), updated_at = NOW()
WHERE consumer_name = :consumer_name AND event_id = :event_id
"""


async def event_processed(session: Any, consumer_name: str, event_id: str) -> bool:
    result = await session.execute(text(_PROCESSED_SQL), {"consumer_name": consumer_name, "event_id": event_id})
    return result.scalar_one_or_none() is not None


async def mark_processed(session: Any, params: dict[str, Any]) -> None:
    await session.execute(text(_MARK_PROCESSED_SQL), params)
    await session.execute(text(_RESOLVE_FAILURE_SQL), {"consumer_name": params["consumer_name"], "event_id": params["event_id"]})
