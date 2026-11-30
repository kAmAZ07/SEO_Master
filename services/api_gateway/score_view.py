"""Представление FF-Score для API проектов и панели. Модуль чистый: строки БД читаются, ничего не пишется.

После AL-5 полный балл бывает `null` (`status = insufficient_data`), а компоненты новой формулы
хранятся отчётами `{status, score, ...}`, не числами. Строки, записанные до AL-5 (`legacy_estimated`),
содержат плоские числа и оценки вместо недостающих данных. Недоступное значение здесь остаётся
`None`: ни `0`, ни среднее его не заменяют.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Optional

COMPONENT_NAMES = ("freshness", "familiarity", "quality")
INPUT_ORDER = (
    "freshness_days_since_update", "serp_shift", "link_velocity",
    "semantic_distance", "keyword_coverage", "eeat_score",
    "cwv_grade", "broken_links_count", "schema_errors_count",
)
COUNTED = frozenset({"measured", "provided", "derived"})
COMPLETE = "complete"
LEGACY = "legacy_estimated"


def _finite(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def component_value(raw: object) -> Optional[float]:
    """Число для плоского (legacy) значения; `score` для доступного отчёта; иначе `None`."""
    if isinstance(raw, Mapping):
        return _finite(raw.get("score")) if raw.get("status") == "available" else None
    return _finite(raw)


def input_view(name: str, raw: object) -> dict[str, Any]:
    """Один вход формулы: значение, единица, источник, момент наблюдения, доступность и причина."""
    data = raw if isinstance(raw, Mapping) else {}
    availability = data.get("availability") if isinstance(data.get("availability"), str) else "unavailable"
    return {
        "name": name,
        "value": data.get("value") if availability != "unavailable" else None,
        "unit": data.get("unit"),
        "availability": availability,
        "counted": availability in COUNTED,
        "source": data.get("source"),
        "observedAt": data.get("observed_at"),
        "reason": data.get("reason"),
    }


def component_details(raw: object) -> dict[str, Any]:
    """Состав компонента: статус, вес, входы и причины, по которым вход не вошёл в балл."""
    data = raw if isinstance(raw, Mapping) else {}
    return {
        "status": data.get("status"),
        "weight": _finite(data.get("weight")),
        "inputs": list(data.get("inputs") or []),
        "missingInputs": list(data.get("missing_inputs") or []),
        "missingReasons": dict(data.get("missing_reasons") or {}),
    }


def _transparency(row: Any, components: Mapping[str, Any], stored: Mapping[str, Any]) -> dict[str, Any]:
    readings = stored.get("readings") if isinstance(stored.get("readings"), Mapping) else {}
    return {
        "scoreId": getattr(row, "score_id", None),
        "inputs": [input_view(name, readings.get(name)) for name in INPUT_ORDER],
        "componentDetails": {name: component_details(components.get(name)) for name in COMPONENT_NAMES},
        "weights": stored.get("weights"),
        "thresholds": getattr(row, "thresholds", None),
        "mode": stored.get("mode"),
        "note": stored.get("note"),
    }


def ff_score_view(row: Any, timestamp: str) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    components = row.components if isinstance(row.components, Mapping) else {}
    stored = row.inputs if isinstance(row.inputs, Mapping) else {}
    status = row.status
    # Полный балл показывается только у строк, где он действительно есть; расхождение статуса и значения не маскируется.
    total = _finite(row.ff_score) if status in (COMPLETE, LEGACY) else None
    view: dict[str, Any] = {
        "total": total,
        "status": status,
        "formulaVersion": row.formula_version,
        "heuristic": True if status == LEGACY else bool(stored.get("heuristic", True)),
        "legacyEstimated": status == LEGACY,
        "timestamp": timestamp,
    }
    for name in COMPONENT_NAMES:
        view[name] = component_value(components.get(name))
    if status != LEGACY:
        view["partial"] = stored.get("partial")
        view["coverage"] = stored.get("coverage")
        view.update(_transparency(row, components, stored))
    return view


def average_full_score(rows: Iterable[Any]) -> tuple[Optional[float], int]:
    """Среднее только по полным баллам (`complete`). Оценочные legacy-строки и `null` не участвуют.

    Возвращает `(среднее или None, число учтённых проектов)`.
    """
    scores = [
        score for row in rows
        if row is not None and row.status == COMPLETE and (score := _finite(row.ff_score)) is not None
    ]
    return (round(sum(scores) / len(scores), 2), len(scores)) if scores else (None, 0)
