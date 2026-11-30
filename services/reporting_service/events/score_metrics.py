"""Метрики FF-Score из события `FFScoreRecalculated` для истории отчётов. Модуль чистый.

Поле `eeat` в событии — число или `null` (алиас `eeat_score`); подробности E-E-A-T лежат в
`eeat_details`. Старые события (до версии 2) присылали в `eeat` объект: он сохраняется как
`eeat_details`, а числом не считается. Ноль — настоящее значение и не заменяется пустым объектом.
NaN, Infinity и значения вне 0..100 отвергаются: событие не попадает в историю.
"""
from __future__ import annotations

import math
from typing import Any, Mapping

SCORE_MIN = 0
SCORE_MAX = 100
STATUSES = ("complete", "insufficient_data")


class ScoreMetricsError(ValueError):
    """Недопустимое значение в событии. Текст не содержит данных события."""


def _score(value: object, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScoreMetricsError(f"{field}_not_a_number")
    if not math.isfinite(value) or not SCORE_MIN <= value <= SCORE_MAX:
        raise ScoreMetricsError(f"{field}_out_of_range")
    return float(value)


def _eeat(payload: Mapping[str, Any]) -> tuple[float | None, dict[str, Any]]:
    legacy = payload.get("eeat")
    details = payload.get("eeat_details")
    if isinstance(legacy, Mapping):
        return None, dict(legacy)
    explicit = payload.get("eeat_score") if "eeat_score" in payload else legacy
    return _score(explicit, "eeat_score"), dict(details) if isinstance(details, Mapping) else {}


def _status(payload: Mapping[str, Any], ff_score: float | None) -> str | None:
    status = payload.get("status")
    if status is None:
        return None
    if status not in STATUSES or (status == "insufficient_data") != (ff_score is None):
        raise ScoreMetricsError("status_inconsistent")
    return str(status)


def score_metrics(payload: Mapping[str, Any], event_id: str) -> dict[str, Any]:
    """Метрики для `metrics_history.metrics`. `status = None` у событий версии 1."""
    ff_score = _score(payload.get("ff_score"), "ff_score")
    eeat_score, eeat_details = _eeat(payload)
    return {
        "ff_score": ff_score,
        "status": _status(payload, ff_score),
        "formula_version": payload.get("formula_version"),
        "schema_version": payload.get("schema_version"),
        "components": payload.get("components") or {},
        "inputs": payload.get("inputs") or {},
        "eeat_score": eeat_score,
        "eeat": eeat_score,
        "eeat_details": eeat_details,
        "event_id": event_id,
        "ff_score_id": payload.get("ff_score_id"),
    }
