"""Versioned envelope событий SEO Master (ТЗ §15.1). Модуль чистый: без БД, сети и часов.

Конверт обязателен для TaskCreated, CrawlCompleted и FFScoreRecalculated. Поля: UUID `event_id`,
`event_type` и `event_version`, `aggregate_id` и `aggregate_version`, `project_id`, `occurred_at`,
`correlation_id`, `causation_id` и `payload_schema` вместе с `payload`.

Для потребителей, которые ещё читают прежние имена, конверт дублирует `event_name` (= `event_type`)
и `produced_at` (= `occurred_at`). Сообщения без `event_version`, уже лежащие в очередях в момент
выкладки, читает `read_envelope`: они помечаются `legacy`, но не отвергаются.

Конверт не кладёт в payload секреты и не хранит ничего, кроме переданного. Нечисловые значения
(NaN, Infinity) в payload отвергаются: JSON строится с `allow_nan=False`.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

ENVELOPE_FORMAT_VERSION = 1
INITIAL_AGGREGATE_VERSION = 1
MAX_ENVELOPE_BYTES = 8 * 1024 * 1024
ISO_UTC_SUFFIX = "Z"


class EnvelopeError(ValueError):
    """Недопустимый конверт. `code` стабилен и не содержит данных события."""

    def __init__(self, code: str, field_name: str = "") -> None:
        super().__init__(f"{code}:{field_name}" if field_name else code)
        self.code = code
        self.field_name = field_name


@dataclass(frozen=True)
class EventSpec:
    """Контракт одного типа события."""

    event_type: str
    routing_key: str
    event_version: int
    payload_schema: str
    required_payload: tuple[str, ...]


EVENT_SPECS: Mapping[str, EventSpec] = {
    "TaskCreated": EventSpec(
        "TaskCreated", "management.task.created", 1, "task_created/1",
        ("task_id", "project_id", "task_type", "url"),
    ),
    "CrawlCompleted": EventSpec(
        "CrawlCompleted", "audit.crawl.completed", 1, "crawl_completed/1",
        ("audit_id", "root_url", "mode", "summary"),
    ),
    "FFScoreRecalculated": EventSpec(
        "FFScoreRecalculated", "semantic.ffscore.recalculated", 2, "ffscore_recalculated/2",
        ("ff_score_id", "formula_version", "status", "components", "inputs"),
    ),
}


@dataclass(frozen=True)
class EnvelopeDraft:
    """Что знает производитель события. Остальное (UUID, время) назначает `build_envelope`."""

    event_type: str
    aggregate_id: str
    payload: Mapping[str, Any]
    occurred_at: datetime
    project_id: str | None = None
    aggregate_version: int = INITIAL_AGGREGATE_VERSION
    correlation_id: str | None = None
    causation_id: str | None = None
    event_id: str | None = field(default=None)


@dataclass(frozen=True)
class Envelope:
    event_id: str
    event_type: str
    event_version: int
    aggregate_id: str
    aggregate_version: int
    project_id: str | None
    occurred_at: str
    correlation_id: str | None
    causation_id: str | None
    payload_schema: str
    payload: dict[str, Any]
    legacy: bool = False


def _text(value: object, name: str, *, required: bool = True) -> str | None:
    if value is None or value == "":
        if required:
            raise EnvelopeError("field_missing", name)
        return None
    if not isinstance(value, str):
        raise EnvelopeError("field_not_text", name)
    return value


def _uuid(value: object, name: str) -> str:
    text = _text(value, name)
    try:
        return str(uuid.UUID(str(text)))
    except ValueError:
        raise EnvelopeError("uuid_invalid", name) from None


def _version(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EnvelopeError("version_invalid", name)
    return value


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise EnvelopeError("timestamp_naive", "occurred_at")
    return value.isoformat()


def _check_timestamp_text(value: object) -> str:
    text = _text(value, "occurred_at")
    try:
        parsed = datetime.fromisoformat(str(text).replace(ISO_UTC_SUFFIX, "+00:00"))
    except ValueError:
        raise EnvelopeError("timestamp_invalid", "occurred_at") from None
    if parsed.tzinfo is None:
        raise EnvelopeError("timestamp_naive", "occurred_at")
    return str(text)


def _spec(event_type: str) -> EventSpec:
    spec = EVENT_SPECS.get(event_type)
    if spec is None:
        raise EnvelopeError("event_type_unknown", event_type[:64])
    return spec


def _check_payload(spec: EventSpec, payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise EnvelopeError("payload_not_object", "payload")
    for name in spec.required_payload:
        if payload.get(name) is None:
            raise EnvelopeError("payload_field_missing", name)
    return dict(payload)


def encode_envelope(envelope: Mapping[str, Any]) -> bytes:
    """Канонический JSON тела сообщения. NaN и Infinity не допускаются."""
    try:
        body = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise EnvelopeError("payload_not_json", "payload") from None
    data = body.encode("utf-8")
    if len(data) > MAX_ENVELOPE_BYTES:
        raise EnvelopeError("envelope_too_large", "payload")
    return data


def envelope_to_dict(envelope: Envelope) -> dict[str, Any]:
    return {
        "event_id": envelope.event_id,
        "event_type": envelope.event_type,
        "event_name": envelope.event_type,
        "event_version": envelope.event_version,
        "aggregate_id": envelope.aggregate_id,
        "aggregate_version": envelope.aggregate_version,
        "project_id": envelope.project_id,
        "occurred_at": envelope.occurred_at,
        "produced_at": envelope.occurred_at,
        "correlation_id": envelope.correlation_id,
        "causation_id": envelope.causation_id,
        "payload_schema": envelope.payload_schema,
        "payload": envelope.payload,
    }


def build_envelope(draft: EnvelopeDraft) -> dict[str, Any]:
    """Собирает и проверяет конверт. Бросает `EnvelopeError`, ничего не исправляя молча."""
    spec = _spec(draft.event_type)
    envelope = Envelope(
        event_id=_uuid(draft.event_id or str(uuid.uuid4()), "event_id"),
        event_type=spec.event_type,
        event_version=spec.event_version,
        aggregate_id=str(_text(draft.aggregate_id, "aggregate_id")),
        aggregate_version=_version(draft.aggregate_version, "aggregate_version"),
        project_id=_text(draft.project_id, "project_id", required=False),
        occurred_at=_timestamp(draft.occurred_at),
        correlation_id=_text(draft.correlation_id, "correlation_id", required=False),
        causation_id=_text(draft.causation_id, "causation_id", required=False),
        payload_schema=spec.payload_schema,
        payload=_check_payload(spec, draft.payload),
    )
    result = envelope_to_dict(envelope)
    encode_envelope(result)  # проверка размера и допустимости JSON до записи в outbox
    return result


def read_envelope(raw: Mapping[str, Any]) -> Envelope:
    """Читает полученное сообщение. Прежний формат без `event_version` помечается `legacy`."""
    if not isinstance(raw, Mapping):
        raise EnvelopeError("envelope_not_object")
    event_type = _text(raw.get("event_type") or raw.get("event_name"), "event_type")
    spec = _spec(str(event_type))
    payload = raw.get("payload") if isinstance(raw.get("payload"), Mapping) else raw
    if "event_version" not in raw:
        return _legacy(raw, spec, payload)
    version = _version(raw.get("event_version"), "event_version")
    if version != spec.event_version:
        raise EnvelopeError("event_version_unsupported", spec.event_type)
    return Envelope(
        event_id=_uuid(raw.get("event_id"), "event_id"),
        event_type=spec.event_type,
        event_version=version,
        aggregate_id=str(_text(raw.get("aggregate_id"), "aggregate_id")),
        aggregate_version=_version(raw.get("aggregate_version"), "aggregate_version"),
        project_id=_text(raw.get("project_id"), "project_id", required=False),
        occurred_at=_check_timestamp_text(raw.get("occurred_at")),
        correlation_id=_text(raw.get("correlation_id"), "correlation_id", required=False),
        causation_id=_text(raw.get("causation_id"), "causation_id", required=False),
        payload_schema=str(_text(raw.get("payload_schema"), "payload_schema")),
        payload=_check_payload(spec, payload),
    )


def _legacy(raw: Mapping[str, Any], spec: EventSpec, payload: Mapping[str, Any]) -> Envelope:
    produced = raw.get("produced_at")
    return Envelope(
        event_id=str(_text(raw.get("event_id"), "event_id")),
        event_type=spec.event_type,
        event_version=0,
        aggregate_id="",
        aggregate_version=0,
        project_id=_text(payload.get("project_id"), "project_id", required=False),
        occurred_at=str(produced) if isinstance(produced, str) else "",
        correlation_id=_text(raw.get("correlation_id") or payload.get("correlation_id"), "correlation_id", required=False),
        causation_id=None,
        payload_schema="legacy",
        payload=dict(payload),
        legacy=True,
    )
