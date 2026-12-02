"""Воспроизведение неудачных событий из `failed_events` (ТЗ §15.1: «replay только по авторизации»).

Права: только роли `owner` и `admin`. Событие публикуется в основной exchange с тем же `event_id`, поэтому
inbox потребителя отсекает дубль, если эффект уже был. Каждая попытка (и разрешённая, и отказанная по
существу) дописывается в `metadata.replay_audit` — журнал только растёт. Схема БД не меняется.
Событие с замаскированным payload не воспроизводится: исходных данных в таблице уже нет.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy import text

ALLOWED_ROLES = frozenset({"owner", "admin"})

Publisher = Callable[[str, bytes, dict[str, Any]], Awaitable[None]]


class ReplayError(Exception):
    """Воспроизведение невозможно. `code` — машинное имя причины."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_SELECT_SQL = """
SELECT payload, routing_key, event_name, resolved, metadata
FROM public.failed_events WHERE consumer_name = :consumer_name AND event_id = :event_id FOR UPDATE
"""
_AUDIT_SQL = """
UPDATE public.failed_events
SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{replay_audit}',
        COALESCE(metadata -> 'replay_audit', '[]'::jsonb) || CAST(:entry AS JSONB)),
    updated_at = NOW()
WHERE consumer_name = :consumer_name AND event_id = :event_id
"""


def authorize(actor_id: str | None, role: str | None) -> None:
    if not actor_id or str(role or "").lower() not in ALLOWED_ROLES:
        raise ReplayError("forbidden", "replay разрешён только ролям owner и admin")


def _check_replayable(row: Any) -> None:
    if row is None:
        raise ReplayError("not_found", "событие не найдено")
    if row.resolved:
        raise ReplayError("already_resolved", "событие уже обработано")
    metadata = row.metadata if isinstance(row.metadata, dict) else {}
    payload = row.payload if isinstance(row.payload, dict) else {}
    if metadata.get("redacted") or metadata.get("payload_redacted") or not payload:
        raise ReplayError("redacted", "payload замаскирован или отсутствует: исходное событие восстановить нельзя")


def _entry(actor_id: str, role: str, outcome: str) -> str:
    entry = {"actor": actor_id, "role": str(role).lower(), "outcome": outcome,
             "at": datetime.now(timezone.utc).isoformat()}
    return json.dumps(entry, ensure_ascii=False)


@dataclass(frozen=True)
class Actor:
    """Кто просит воспроизвести событие: идентификатор и роль из проверенного токена."""

    id: str | None
    role: str | None


async def replay_failed_event(session_factory: Callable[[], Any], publish: Publisher, *, consumer_name: str,
                              event_id: str, actor: Actor) -> dict[str, Any]:
    """Публикует событие повторно. Возвращает краткий итог; при отказе поднимает `ReplayError`."""
    authorize(actor.id, actor.role)
    actor_id, role = str(actor.id), str(actor.role)
    key = {"consumer_name": consumer_name, "event_id": event_id}
    async with session_factory() as session:
        row = (await session.execute(text(_SELECT_SQL), key)).first()
        try:
            _check_replayable(row)
        except ReplayError as exc:
            await session.execute(text(_AUDIT_SQL), {**key, "entry": _entry(actor_id, role, exc.code)})
            await session.commit()
            raise
        headers = {"event_id": event_id, "event_type": row.event_name, "x-replayed-by": actor_id}
        await publish(row.routing_key, json.dumps(row.payload, ensure_ascii=False).encode("utf-8"), headers)
        await session.execute(text(_AUDIT_SQL), {**key, "entry": _entry(actor_id, role, "published")})
        await session.commit()
    return {"event_id": event_id, "routing_key": row.routing_key, "outcome": "published"}
