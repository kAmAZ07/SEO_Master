"""Журнал операций отчёта (ТЗ §14.3): проекция единого журнала, а не независимый флаг «применено»."""
from __future__ import annotations

from datetime import date
from typing import Any, Mapping

from services.reporting_service.metrics.economics import parse_time
from services.reporting_service.schemas import periods
from services.reporting_service.schemas.schema_v1 import JOURNAL_COLUMNS, SCHEMA_VERSION

TEXT_LIMIT = 300
_STAGE_FIELDS = ("proposed_at", "approved_at", "sent_at")


def _text(value: object) -> str:
    if value is None:
        return ""
    text = str(value)
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT]


def _first_stage_time(entry: Mapping[str, Any]) -> str:
    for key in _STAGE_FIELDS:
        moment = parse_time(entry.get(key))
        if moment is not None:
            return moment.isoformat()
    return ""


def journal_rows(entries: object, data_mode: str, start: date, end: date) -> list[dict[str, str]]:
    """Записи периода по времени первой стадии; порядок: время, затем operation_id."""
    cutoff, first = periods.exclusive_end(end), periods.start_of(start)
    picked: list[tuple[str, str, Mapping[str, Any]]] = []
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, Mapping):
            continue
        stamp = _first_stage_time(entry)
        moment = parse_time(stamp)
        if moment is not None and first <= moment < cutoff:
            picked.append((stamp, str(entry.get("operation_id") or ""), entry))
    picked.sort(key=lambda item: (item[0], item[1]))
    return [_row(entry, data_mode) for _, _, entry in picked]


def _row(entry: Mapping[str, Any], data_mode: str) -> dict[str, str]:
    row = {column: _text(entry.get(column)) for column in JOURNAL_COLUMNS}
    attempts = entry.get("attempts")
    row["attempts"] = str(attempts) if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 0 else ""
    for column in ("proposed_at", "approved_at", "sent_at", "applied_at", "verified_at", "rolled_back_at"):
        moment = parse_time(entry.get(column))
        row[column] = "" if moment is None else moment.isoformat()
    row["schema_version"], row["data_mode"] = SCHEMA_VERSION, data_mode
    return row
