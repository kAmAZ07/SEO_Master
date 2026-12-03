"""Общие части строк отчёта: форматирование значений и контекст периода. Модуль чистый."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Mapping

from services.reporting_service.schemas.schema_v1 import (
    SCHEMA_VERSION,
    STATUS_MEASURED,
    STATUS_UNAVAILABLE,
)

_SIX_PLACES = Decimal("0.000001")


def fmt(value: Any) -> str:
    """Число без экспоненты и лишних нулей, `None` это пустая ячейка."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, Decimal)) or (isinstance(value, float) and value == value):
        number = Decimal(str(value)) if not isinstance(value, Decimal) else value
        text = format(number.quantize(_SIX_PLACES, rounding=ROUND_HALF_EVEN), "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    return str(value)


@dataclass(frozen=True)
class Context:
    report_type: str
    start: date
    end: date
    data_mode: str
    sources: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    snapshots: Mapping[str, Any] = field(default_factory=dict)

    def snapshot(self, name: str) -> Mapping[str, Any]:
        value = self.snapshots.get(name)
        return value if isinstance(value, Mapping) and value.get("snapshot_id") and value.get("captured_at") else {}


def make_row(ctx: Context, section: str, item: Mapping[str, Any], *, source: str = "",
             snapshot: Mapping[str, Any] | None = None) -> dict[str, str]:
    value = item.get("value")
    snap = snapshot or {}
    return {
        "schema_version": SCHEMA_VERSION, "report_type": ctx.report_type, "period_start": ctx.start.isoformat(),
        "period_end": ctx.end.isoformat(), "data_mode": ctx.data_mode, "section": section,
        "metric": str(item["metric"]), "dimension": str(item.get("dimension") or ""), "value": fmt(value),
        "unit": str(item.get("unit") or ""), "status": STATUS_UNAVAILABLE if value is None else STATUS_MEASURED,
        "reason": "" if value is not None else str(item.get("reason") or "unavailable"),
        "numerator": fmt(item.get("numerator")), "denominator": fmt(item.get("denominator")),
        "coverage": fmt(item.get("coverage")), "formula_version": str(item.get("formula_version") or ""),
        "source": source or str(snap.get("source") or ""), "source_snapshot_id": str(snap.get("snapshot_id") or ""),
        "source_captured_at": str(snap.get("captured_at") or ""),
    }


def source_snapshot(ctx: Context, name: str) -> dict[str, Any]:
    src = ctx.sources.get(name) or {}
    return {"source": name, "snapshot_id": src.get("snapshot_id"), "captured_at": src.get("captured_at")}

