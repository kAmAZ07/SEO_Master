"""Общие части коннекторов источников: единая форма результата и запись здоровья (ТЗ §8.1, §8.4)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Mapping

from services.project_integrations import source_health as sh

logger = logging.getLogger(__name__)
_LEGACY_STATUS = {sh.HEALTHY: "ok", sh.NO_DATA: "no_data"}


@dataclass(frozen=True)
class Outcome:
    """Итог чтения источника. `aggregate` содержит только измеренное: без данных значения равны `None`."""

    source: str
    state: str
    aggregate: Mapping[str, Any]
    provenance: Mapping[str, Any]
    reason: str | None = None
    provider_code: str | None = None
    records: list[dict[str, Any]] = field(default_factory=list)
    extra: Mapping[str, Any] = field(default_factory=dict)


def legacy_status(state: str) -> str:
    """Прежнее поле `status`: `ok`, `no_data` или `degraded`. Новые потребители читают `state`."""
    return _LEGACY_STATUS.get(state, "degraded")


def to_result(outcome: Outcome) -> dict[str, Any]:
    return {
        "source": outcome.source,
        "available": outcome.state == sh.HEALTHY,
        "status": legacy_status(outcome.state),
        "state": outcome.state,
        "reason": outcome.reason,
        "provider_code": outcome.provider_code,
        "records": outcome.records,
        "aggregate": dict(outcome.aggregate),
        "provenance": dict(outcome.provenance),
        **outcome.extra,
    }


def period_of(start: date, end: date) -> tuple[str, str]:
    return start.isoformat(), end.isoformat()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _default_sink(project_id: str, platform: str, record: dict[str, Any]) -> None:
    from services.project_integrations.runtime import record_source_health

    record_source_health(project_id, platform, record)


health_sink: Callable[[str, str, dict[str, Any]], None] = _default_sink


def record_health(project_id: str, platform: str, state: str, reason: str | None, provider_code: str | None) -> None:
    """Запоминает результат синхронизации в `details.health` интеграции. Сбой записи чтение источника не ломает."""
    if state in (sh.NOT_CONFIGURED, sh.NOT_VERIFIED):
        return
    try:
        health_sink(project_id, platform, sh.health_record(state, reason, provider_code))
    except Exception:  # noqa: BLE001 - здоровье вторично, данные уже получены или честно недоступны
        logger.warning("source health was not recorded", extra={"platform": platform})
