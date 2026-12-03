"""Секции отчёта v1: чистые функции «замороженные данные → метрики». Времени и сети здесь нет."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Mapping

from services.reporting_service.metrics.economics import (
    decimal_of,
    economics_metrics,
    hitl_metrics,
    metric,
    summarize_costs,
)
from services.reporting_service.schemas.schema_v1 import FORMULA_VERSIONS

MAX_QUERY_GROUPS = 20
UNGROUPED = "__ungrouped__"
CRAWL_COUNT_LIMIT = 10_000_000


def _reason(source: Mapping[str, Any]) -> str:
    return str(source.get("reason") or source.get("state") or "source_unavailable")


def _count(value: object) -> int | None:
    number = decimal_of(value)
    if number is None or number < 0 or number != number.to_integral_value() or number > CRAWL_COUNT_LIMIT:
        return None
    return int(number)


def gsc_property_totals(aggregate: Mapping[str, Any], source: Mapping[str, Any]) -> list[dict[str, Any]]:
    reason = _reason(source)
    units = {"clicks": "count", "impressions": "count", "ctr": "ratio", "avg_position": "rank"}
    names = {"clicks": "gsc_clicks", "impressions": "gsc_impressions", "ctr": "gsc_ctr", "avg_position": "gsc_position"}
    return [metric(names[key], aggregate.get(key), unit, reason=reason, dimension="property_total") for key, unit in units.items()]


def _group_of(query: str, groups: list[Mapping[str, Any]]) -> str:
    """Первая подходящая группа по порядку определения; остальное попадает в `__ungrouped__`."""
    text = query.casefold()
    for group in groups:
        terms = [str(term).casefold() for term in group.get("terms") or [] if str(term).strip()]
        if group.get("match") == "exact":
            hit = text in terms
        else:
            hit = any(term in text for term in terms)
        if hit:
            return str(group["name"])
    return UNGROUPED


def _whole(value: object) -> int:
    """Целое из строки GSC; нечисловое значение это неверные входные данные, а не ноль."""
    if value is None or value == "":
        return 0
    number = decimal_of(value)
    if number is None or number < 0 or number != number.to_integral_value():
        raise ValueError("gsc_row_invalid")
    return int(number)


def _position(value: object) -> Decimal:
    number = decimal_of(value)
    if number is None or number < 0:
        raise ValueError("gsc_row_invalid")
    return number


def _group_metrics(name: str, rows: list[Mapping[str, Any]], coverage: Decimal | None) -> list[dict[str, Any]]:
    clicks = sum(_whole(r.get("clicks")) for r in rows)
    shows = sum(_whole(r.get("impressions")) for r in rows)
    weighted = [(_position(r["position"]), _whole(r.get("impressions"))) for r in rows
                if r.get("position") is not None and _whole(r.get("impressions")) > 0]
    weight = sum(w for _, w in weighted)
    position = None if not weight else sum(p * w for p, w in weighted) / weight
    ctr = None if not shows else Decimal(clicks) / Decimal(shows)
    if not rows:
        empty = "no_rows_for_group"
        return [metric(n, None, u, reason=empty, dimension=name) for n, u in
                (("query_group_clicks", "count"), ("query_group_impressions", "count"), ("query_group_ctr", "ratio"),
                 ("query_group_position", "rank"))]
    return [
        metric("query_group_clicks", clicks, "count", coverage=coverage, dimension=name),
        metric("query_group_impressions", shows, "count", coverage=coverage, dimension=name),
        metric("query_group_ctr", ctr, "ratio", reason="no_impressions", numerator=clicks, denominator=shows,
               formula=FORMULA_VERSIONS["ctr"], dimension=name),
        metric("query_group_position", position, "rank", reason="no_position_weight", denominator=weight,
               formula=FORMULA_VERSIONS["position"], dimension=name),
    ]


def search_groups(records: list[Mapping[str, Any]], groups: object, source: Mapping[str, Any], start: date, end: date,
                  property_impressions: object) -> list[dict[str, Any]]:
    if not isinstance(groups, list) or not groups:
        return [metric("query_group_clicks", None, "count", reason="query_groups_not_defined")]
    if source.get("detail_coverage") == "unavailable" or source.get("state") not in (None, "healthy", "sample"):
        return [metric("query_group_clicks", None, "count", reason=_reason(source))]
    valid = [g for g in groups[:MAX_QUERY_GROUPS] if isinstance(g, Mapping) and str(g.get("name") or "").strip()]
    in_period = [r for r in records if _in_period(r.get("date"), start, end)]
    total = decimal_of(property_impressions)
    detail = sum(_whole(r.get("impressions")) for r in in_period)
    coverage = None if not total else min(Decimal(1), Decimal(detail) / total)
    buckets: dict[str, list[Mapping[str, Any]]] = {str(g["name"]): [] for g in valid} | {UNGROUPED: []}
    for row in in_period:
        buckets[_group_of(str(row.get("query") or ""), valid)].append(row)
    out: list[dict[str, Any]] = []
    for name, rows in buckets.items():
        out.extend(_group_metrics(name, rows, coverage))
    return out


def _in_period(value: object, start: date, end: date) -> bool:
    try:
        return start <= date.fromisoformat(str(value)[:10]) <= end
    except ValueError:
        return False


def web_vitals(block: object) -> list[dict[str, Any]]:
    if not isinstance(block, Mapping):
        return [metric("cwv_good_share", None, "percent", reason="cwv_not_provided", formula=FORMULA_VERSIONS["cwv_good_share"])]
    good, middle, poor, unknown = (_count(block.get(k)) for k in ("good", "needs_improvement", "poor", "unknown"))
    if good is None or middle is None or poor is None or (block.get("unknown") is not None and unknown is None):
        return [metric("cwv_good_share", None, "percent", reason="cwv_counts_invalid", formula=FORMULA_VERSIONS["cwv_good_share"])]
    measured = good + middle + poor
    total = measured + (unknown or 0)
    share = None if not measured else Decimal(good) / Decimal(measured) * 100
    return [
        metric("cwv_good_share", share, "percent", reason="no_measured_pages", numerator=good, denominator=measured,
               coverage=None if not total else Decimal(measured) / Decimal(total), formula=FORMULA_VERSIONS["cwv_good_share"]),
        metric("cwv_pages_unknown", unknown, "count", reason="cwv_unknown_not_provided"),
    ]


def crawl_errors(block: object) -> list[dict[str, Any]]:
    if not isinstance(block, Mapping):
        return [metric("crawl_errors_total", None, "count", reason="crawl_not_provided")]
    pages = _count(block.get("pages_crawled"))
    by_class = block.get("by_class") if isinstance(block.get("by_class"), Mapping) else {}
    counts = {str(k): _count(v) for k, v in by_class.items()}
    if pages is None or not counts or None in counts.values():
        return [metric("crawl_errors_total", None, "count", reason="crawl_counts_invalid")]
    total = sum(v for v in counts.values() if v is not None)
    rate = None if not pages else Decimal(total) / Decimal(pages) * 100
    out = [metric("crawl_pages_crawled", pages, "count"),
           metric("crawl_errors_total", total, "count"),
           metric("crawl_error_rate", rate, "percent", reason="no_pages_crawled", numerator=total, denominator=pages)]
    out.extend(metric("crawl_errors_by_class", v, "count", dimension=k) for k, v in sorted(counts.items()))
    return out


def task_statuses(block: object) -> list[dict[str, Any]]:
    by_status = block.get("by_status") if isinstance(block, Mapping) else None
    if not isinstance(by_status, Mapping) or not by_status:
        return [metric("tasks_total", None, "count", reason="tasks_not_provided")]
    counts = {str(k): _count(v) for k, v in by_status.items()}
    if None in counts.values():
        return [metric("tasks_total", None, "count", reason="task_counts_invalid")]
    out = [metric("tasks_total", sum(v for v in counts.values() if v is not None), "count")]
    out.extend(metric("tasks_by_status", v, "count", dimension=k) for k, v in sorted(counts.items()))
    return out


def ledger_metrics(inputs: Mapping[str, Any], start: date, end: date) -> list[dict[str, Any]]:
    if not isinstance(inputs.get("operations"), list):
        return [metric("hitl_execution_success", None, "percent", reason="ledger_not_provided",
                       formula=FORMULA_VERSIONS["hitl_execution_success"])]
    return hitl_metrics(inputs["operations"], inputs.get("approvals"), start, end)


def score_metrics(history: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries = history.get("history") if isinstance(history.get("history"), list) else []
    latest = entries[-1] if entries else None
    reason = "insufficient_data" if history.get("insufficient_count") else "no_ff_score_in_period"
    eeat = next((e.get("eeat_score") for e in reversed(entries) if e.get("eeat_score") is not None), None)
    formula = None if latest is None else latest.get("formula_version")
    return [
        metric("ff_score_latest", None if latest is None else latest.get("ff_score"), "score", reason=reason, formula=formula),
        metric("ff_score_delta", history.get("delta"), "score", reason="fewer_than_two_scores", denominator=history.get("count")),
        metric("ff_score_insufficient_data_events", history.get("insufficient_count"), "count"),
        metric("eeat_score_latest", eeat, "score", reason="no_eeat_in_period"),
    ]


def traffic(aggregates: Mapping[str, Mapping[str, Any]], sources: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    ga4, yandex = aggregates.get("ga4") or {}, aggregates.get("yandex") or {}
    reason_ga4, reason_yandex = _reason(sources.get("ga4") or {}), _reason(sources.get("yandex") or {})
    currency = ((sources.get("ga4") or {}).get("units") or {}).get("revenue") or "currency"
    return [
        metric("ga4_sessions_all_channels", ga4.get("sessions"), "count", reason=reason_ga4),
        metric("ga4_users_all_channels", ga4.get("users"), "count", reason=reason_ga4),
        metric("ga4_key_events_all_channels", ga4.get("conversions"), "count", reason=reason_ga4),
        metric("ga4_revenue_all_channels", ga4.get("revenue"), currency, reason=reason_ga4),
        metric("organic_sessions", None, "count", reason="organic_channel_filter_not_applied"),
        metric("yandex_shows", yandex.get("shows"), "count", reason=reason_yandex),
        metric("yandex_clicks", yandex.get("clicks"), "count", reason=reason_yandex),
    ]


def economics(inputs: Mapping[str, Any], start: date, end: date) -> list[dict[str, Any]]:
    costs = summarize_costs(inputs.get("costs"), start, end)
    out = economics_metrics(costs, inputs.get("attributed_revenue"))
    out.append(metric("cost_items_in_period", costs["in_period"], "count"))
    out.append(metric("cost_items_outside_period", costs["outside_period"], "count"))
    out.append(metric("cost_items_invalid", costs["invalid"], "count"))
    return out
