"""Общий outbox событий (ТЗ §15.1): запись в транзакции бизнес-коммита и аренда строк для relay.

Модуль работает с синхронной `sqlalchemy.orm.Session` и ничего не коммитит сам: решение о коммите
принадлежит вызывающему, поэтому событие и бизнес-данные попадают в БД вместе или не попадают вовсе.
Асинхронный сервис вызывает функции через `await session.run_sync(...)`.

Состояния строки: `pending` → `leased` (relay держит аренду) → `published`. Ошибка отправки
возвращает строку в `pending` с отложенным `available_at`; тот же `event_id` и тот же конверт уходят
повторно, потребитель отбрасывает дубль по inbox. Аренда, истёкшая у упавшего relay, перехватывается.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from sqlalchemy import text
from sqlalchemy.orm import Session

from services.event_envelope import (
    EVENT_SPECS,
    EnvelopeDraft,
    EnvelopeError,
    build_envelope,
    encode_envelope,
    read_envelope,
)

LEASE_MIN_SECONDS = 30
LEASE_MAX_SECONDS = 300
LEASE_DEFAULT_SECONDS = 60
BACKOFF_CAP_SECONDS = 300
BACKOFF_MAX_EXPONENT = 9
ERROR_CODES = frozenset({"publisher_unavailable", "publisher_timeout", "publisher_rejected"})

_INSERT_SQL = text("""
    INSERT INTO public.event_outbox
        (event_id, producer, event_type, routing_key, aggregate_id, aggregate_version, project_id, envelope)
    VALUES (:event_id, :producer, :event_type, :routing_key, :aggregate_id, :aggregate_version,
            :project_id, CAST(:envelope AS jsonb))
    ON CONFLICT (event_type, aggregate_id, aggregate_version) DO NOTHING
    RETURNING event_id
""")
_EXISTING_SQL = text("""
    SELECT event_id FROM public.event_outbox
    WHERE event_type = :event_type AND aggregate_id = :aggregate_id AND aggregate_version = :aggregate_version
""")
_CLAIM_SQL = text("""
    SELECT event_id, routing_key, envelope, attempts FROM public.event_outbox
    WHERE (status = 'pending' AND available_at <= :now) OR (status = 'leased' AND lease_expires_at <= :now)
    ORDER BY created_at, event_id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
""")
_LEASE_SQL = text("""
    UPDATE public.event_outbox
    SET status = 'leased', lease_token = :token, lease_expires_at = :expires,
        attempts = attempts + 1, error_code = NULL
    WHERE event_id = :event_id
""")
_PUBLISHED_SQL = text("""
    UPDATE public.event_outbox
    SET status = 'published', published_at = :now, lease_token = NULL, lease_expires_at = NULL, error_code = NULL
    WHERE event_id = :event_id AND status = 'leased' AND lease_token = :token AND lease_expires_at > :now
""")
_RETRY_SQL = text("""
    UPDATE public.event_outbox
    SET status = 'pending', lease_token = NULL, lease_expires_at = NULL, error_code = :error_code,
        available_at = :available_at
    WHERE event_id = :event_id AND status = 'leased' AND lease_token = :token AND lease_expires_at > :now
""")


class OutboxError(ValueError):
    """Недопустимое обращение к outbox. `code` стабилен и не содержит данных события."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class OutboxEvent:
    event_id: uuid.UUID
    lease_token: uuid.UUID
    routing_key: str
    envelope: dict[str, Any]
    attempt: int


def enqueue_event(session: Session, producer: str, envelope: Mapping[str, Any]) -> uuid.UUID:
    """Кладёт готовый конверт в outbox текущей транзакции. Коммит остаётся за вызывающим.

    Конверт проверяется целиком, формат без `event_version` не принимается. Повторная запись того же
    бизнес-события (тип, агрегат, версия) не создаёт второе сообщение и возвращает идентификатор первого."""
    try:
        parsed = read_envelope(envelope)
        body = encode_envelope(envelope).decode("utf-8")
    except EnvelopeError as exc:
        raise OutboxError(f"envelope_invalid:{exc.code}") from exc
    if parsed.legacy:
        raise OutboxError("envelope_legacy_rejected")
    keys = {
        "event_type": parsed.event_type,
        "aggregate_id": parsed.aggregate_id,
        "aggregate_version": parsed.aggregate_version,
    }
    params = {
        **keys, "event_id": uuid.UUID(parsed.event_id), "producer": producer,
        "routing_key": EVENT_SPECS[parsed.event_type].routing_key, "project_id": parsed.project_id,
        "envelope": body,
    }
    inserted = session.execute(_INSERT_SQL, params).scalar_one_or_none()
    if inserted is not None:
        return uuid.UUID(str(inserted))
    return uuid.UUID(str(session.execute(_EXISTING_SQL, keys).scalar_one()))


def publish_event(session: Session, producer: str, draft: EnvelopeDraft) -> dict[str, Any]:
    """Общий вход производителя: проверить конверт и записать его в outbox этой транзакции."""
    try:
        envelope = build_envelope(draft)
    except EnvelopeError as exc:
        raise OutboxError(f"envelope_invalid:{exc.code}") from exc
    enqueue_event(session, producer, envelope)
    return envelope


def claim_event(session: Session, *, now: datetime, lease_seconds: int = LEASE_DEFAULT_SECONDS) -> OutboxEvent | None:
    """Берёт одну доступную строку в аренду. Коммит остаётся за вызывающим."""
    if now.tzinfo is None or not LEASE_MIN_SECONDS <= lease_seconds <= LEASE_MAX_SECONDS:
        raise OutboxError("lease_invalid")
    row = session.execute(_CLAIM_SQL, {"now": now}).first()
    if row is None:
        return None
    token = uuid.uuid4()
    session.execute(_LEASE_SQL, {
        "token": token, "expires": now + timedelta(seconds=lease_seconds), "event_id": row.event_id,
    })
    return OutboxEvent(uuid.UUID(str(row.event_id)), token, row.routing_key, dict(row.envelope), row.attempts + 1)


def backoff_seconds(attempt: int) -> int:
    return min(BACKOFF_CAP_SECONDS, 2 ** min(attempt, BACKOFF_MAX_EXPONENT))


def finish_event(session: Session, event: OutboxEvent, *, now: datetime, error_code: str | None = None) -> bool:
    """Отмечает результат отправки. `False` — аренда уже потеряна, строку ведёт другой relay."""
    if error_code is not None and error_code not in ERROR_CODES:
        raise OutboxError("error_code_invalid")
    base = {"event_id": event.event_id, "token": event.lease_token, "now": now}
    if error_code is None:
        result = session.execute(_PUBLISHED_SQL, base)
    else:
        retry_at = now + timedelta(seconds=backoff_seconds(event.attempt))
        result = session.execute(_RETRY_SQL, {**base, "error_code": error_code, "available_at": retry_at})
    return bool(result.rowcount)
