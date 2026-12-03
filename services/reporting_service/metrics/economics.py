"""Экономические метрики и HITL Execution Success v1 (DEC-05, ТЗ §14.2). Модуль чистый.

Нет затрат, нулевые затраты, неизвестная атрибуция выручки или несовместимая валюта дают `value=None`
и причину, а не фиктивный 0. Время передаётся снаружи: результат зависит только от входов.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import Any, Iterable, Mapping

from services.reporting_service.schemas import periods
from services.reporting_service.schemas.schema_v1 import (
    COMPLETED_STATES,
    FORMULA_VERSIONS,
    ROLLED_BACK_STATE,
    UNKNOWN_OUTCOME_STATE,
)

HOURS = 3600.0
DAY = 86400.0


_DETAIL_KEYS = frozenset({"reason", "numerator", "denominator", "coverage", "formula", "dimension"})


def metric(name: str, value: Any, unit: str, **detail: Any) -> dict[str, Any]:
    """Метрика отчёта. Детали: reason, numerator, denominator, coverage, formula, dimension. Без значения нужна причина."""
    unknown = set(detail) - _DETAIL_KEYS
    if unknown:
        raise TypeError(f"unknown metric detail: {sorted(unknown)}")
    return {"metric": name, "dimension": detail.get("dimension") or "", "value": value, "unit": unit,
            "reason": None if value is not None else (detail.get("reason") or "unavailable"),
            "numerator": detail.get("numerator"), "denominator": detail.get("denominator"),
            "coverage": detail.get("coverage"), "formula_version": detail.get("formula")}


def decimal_of(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _day_of(value: object) -> date | None:
    moment = parse_time(value)
    return None if moment is None else moment.date()


def summarize_costs(costs: object, start: date, end: date) -> dict[str, Any]:
    """Затраты периода по валютам. Записи вне периода и некорректные считаются отдельно и в сумму не входят."""
    totals: dict[str, Decimal] = {}
    in_period = outside = invalid = 0
    for item in costs if isinstance(costs, (list, tuple)) else ():
        amount = decimal_of(item.get("amount")) if isinstance(item, Mapping) else None
        currency = str(item.get("currency") or "").upper() if isinstance(item, Mapping) else ""
        day = _day_of(item.get("incurred_on")) if isinstance(item, Mapping) else None
        if amount is None or amount < 0 or len(currency) != 3 or day is None:
            invalid += 1
        elif not start <= day <= end:
            outside += 1
        else:
            in_period += 1
            totals[currency] = totals.get(currency, Decimal(0)) + amount
    return {"totals": totals, "in_period": in_period, "outside_period": outside, "invalid": invalid}


def _revenue_of(attributed: object) -> tuple[Decimal | None, str | None, str | None]:
    if not isinstance(attributed, Mapping):
        return None, None, "attribution_unknown"
    amount = decimal_of(attributed.get("amount"))
    currency = str(attributed.get("currency") or "").upper()
    if amount is None or amount < 0 or len(currency) != 3 or not attributed.get("method"):
        return None, None, "attribution_unknown"
    return amount, currency, None


def _blocked(costs: dict[str, Any], revenue: tuple[Decimal | None, str | None, str | None]) -> tuple[str | None, str | None]:
    """Причина, по которой отношение не считается, и валюта затрат."""
    totals = costs["totals"]
    if not totals:
        return ("recorded_cost_invalid" if costs["invalid"] else "recorded_cost_missing"), None
    if len(totals) > 1:
        return "currency_mismatch", None
    currency, total = next(iter(totals.items()))
    if total == 0:
        return "recorded_cost_zero", currency
    if revenue[2] is not None:
        return revenue[2], currency
    if revenue[1] != currency:
        return "currency_mismatch", currency
    return None, currency


def economics_metrics(costs: dict[str, Any], attributed_revenue: object) -> list[dict[str, Any]]:
    revenue = _revenue_of(attributed_revenue)
    reason, currency = _blocked(costs, revenue)
    totals = costs["totals"]
    total_cost = None if len(totals) != 1 else next(iter(totals.values()))
    cost_reason = "currency_mismatch" if totals else ("recorded_cost_invalid" if costs["invalid"] else "recorded_cost_missing")
    out = [metric("recorded_cost", total_cost, currency or "currency", reason=cost_reason)]
    cost_ef = roi = None
    if reason is None and total_cost is not None and revenue[0] is not None:
        cost_ef = revenue[0] / total_cost
        roi = (revenue[0] - total_cost) / total_cost * 100
    out.append(metric("attributed_organic_revenue", revenue[0], revenue[1] or "currency", reason=revenue[2]))
    out.append(metric("cost_efficiency", cost_ef, "ratio", reason=reason, numerator=revenue[0], denominator=total_cost,
                      formula=FORMULA_VERSIONS["cost_efficiency"]))
    out.append(metric("roi", roi, "percent", reason=reason, numerator=None if revenue[0] is None or total_cost is None else revenue[0] - total_cost,
                      denominator=total_cost, formula=FORMULA_VERSIONS["roi"]))
    return out


def _updated(item: Mapping[str, Any]) -> datetime:
    """Момент обновления строки операции; без читаемого времени строка считается самой старой."""
    return parse_time(item.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc)


def _latest_by_operation(operations: Iterable[Any]) -> tuple[dict[str, Mapping[str, Any]], int]:
    """Логические операции: повторные строки одной операции (попытки) не множат счёт."""
    latest: dict[str, Mapping[str, Any]] = {}
    repeated = 0
    for item in operations:
        if not isinstance(item, Mapping) or not item.get("operation_id"):
            continue
        key = str(item["operation_id"])
        if key in latest:
            repeated += 1
            if _updated(item) < _updated(latest[key]):
                continue
        latest[key] = item
    return latest, repeated


def _within(value: object, first: datetime, cutoff: datetime) -> bool:
    moment = parse_time(value)
    return moment is not None and first <= moment < cutoff


def hitl_metrics(operations: object, approvals: object, start: date, end: date) -> list[dict[str, Any]]:
    """HITL Execution Success v1 и сопутствующие счётчики. Когорта: операции с approval, созданные в периоде.

    Знаменатель: verified, failed, conflict, verification_failed и откатанные (`rolled_back`). Откат до границы периода убирает операцию
    из числителя, но не из знаменателя. Операции без исхода и `outcome_unknown` показываются отдельно.
    """
    cutoff = periods.exclusive_end(end)
    first = periods.start_of(start)
    logical, repeated = _latest_by_operation(operations if isinstance(operations, (list, tuple)) else ())
    cohort = [o for o in logical.values() if o.get("approval_id") and _within(o.get("created_at"), first, cutoff)]
    def state(op: Mapping[str, Any]) -> str:
        """Состояние на границе периода. Журнал помечает откатанную операцию `rolled_back` и теряет прежний исход,
        поэтому откат после границы возвращает `verified` только при `verified_at` до границы."""
        raw = str(op.get("state") or "")
        if raw != ROLLED_BACK_STATE:
            return raw
        back, verified = parse_time(op.get("rolled_back_at")), parse_time(op.get("verified_at"))
        if back is not None and back >= cutoff:
            return "verified" if verified is not None and verified < cutoff else "applied_unverified"
        return ROLLED_BACK_STATE

    def rolled(op: Mapping[str, Any]) -> bool:
        moment = parse_time(op.get("rolled_back_at"))
        return state(op) == ROLLED_BACK_STATE or (moment is not None and moment < cutoff)

    completed = [o for o in cohort if state(o) in COMPLETED_STATES or state(o) == ROLLED_BACK_STATE]
    unknown = [o for o in cohort if state(o) == UNKNOWN_OUTCOME_STATE]
    in_progress = len(cohort) - len(completed) - len(unknown)
    success = [o for o in completed if state(o) == "verified" and not rolled(o)]
    rolled_count = sum(1 for o in cohort if rolled(o))
    value = None if not completed else Decimal(len(success)) / Decimal(len(completed)) * 100
    coverage = None if not cohort else Decimal(len(completed)) / Decimal(len(cohort))
    formula = FORMULA_VERSIONS["hitl_execution_success"]
    out = [metric("hitl_execution_success", value, "percent", reason="no_completed_operations", numerator=len(success),
                  denominator=len(completed), coverage=coverage, formula=formula)]
    for name, count in (("operations_in_cohort", len(cohort)), ("operations_in_progress", in_progress),
                        ("operations_outcome_unknown", len(unknown)), ("operations_verified", sum(1 for o in cohort if state(o) == "verified")),
                        ("operations_rolled_back", rolled_count), ("operation_repeated_rows_ignored", repeated)):
        out.append(metric(name, count, "count"))
    for name in ("failed", "conflict", "verification_failed"):
        out.append(metric(f"operations_{name}", sum(1 for o in cohort if state(o) == name), "count"))
    out.extend(_approval_metrics(approvals, first, cutoff))
    out.append(metric("time_saving", None, "hours", reason="no_baseline_measurements"))
    return out


def _approval_metrics(approvals: object, first: datetime, cutoff: datetime) -> list[dict[str, Any]]:
    decided = pending = approved = rejected = 0
    review_hours: list[float] = []
    ages: list[float] = []
    for item in approvals if isinstance(approvals, (list, tuple)) else ():
        if not isinstance(item, Mapping):
            continue
        requested, answered = parse_time(item.get("requested_at")), parse_time(item.get("decided_at"))
        if requested is None or requested >= cutoff:
            continue
        if answered is not None and answered < cutoff:
            if first <= answered:
                decided += 1
                approved += item.get("decision") == "approved"
                rejected += item.get("decision") == "rejected"
                review_hours.append((answered - requested).total_seconds() / HOURS)
        else:
            pending += 1
            ages.append((cutoff - requested).total_seconds() / DAY)
    return [
        metric("approvals_approved", approved, "count"), metric("approvals_rejected", rejected, "count"),
        metric("approvals_pending", pending, "count"),
        metric("pending_age_max", None if not ages else Decimal(str(round(max(ages), 4))), "days", reason="no_pending_approvals"),
        metric("review_time_median", None if not review_hours else Decimal(str(round(median(review_hours), 4))), "hours",
               reason="no_decided_approvals"),
    ]
