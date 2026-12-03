"""AL-15: отчёты weekly и monthly схемы v1 (services/reporting_service/report_builders, metrics/economics.py, ТЗ §14, AC-11, DEC-05).

Проверяются чистые функции на замороженных наборах: значения, порядок, null/zero, валюты, периоды,
веса, CSV, манифест и воспроизводимость. Сеть, база и часы не используются.
"""
import csv
import hashlib
import io
import random
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from services.reporting_service.metrics import economics as eco
from services.reporting_service.report_builders import compose, sections
from services.reporting_service.schemas import periods
from services.reporting_service.schemas.schema_v1 import (
    JOURNAL_COLUMNS,
    REPORT_COLUMNS,
    SCHEMA_VERSION,
)
from tests.fixtures.reports_v1 import MONTH, WEEK, fresh

NOW = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)


def table(data, name="report.csv"):
    return list(csv.DictReader(io.StringIO(compose.render_files(data)[name].decode("utf-8"), newline="")))


def project(rows):
    return [(r["section"], r["metric"], r["dimension"], r["value"], r["status"], r["reason"]) for r in rows]


def find(rows, metric, dimension=""):
    (row,) = [r for r in rows if r["metric"] == metric and r["dimension"] == dimension]
    return row


# ---------------------------------------------------------------- периоды

@pytest.mark.parametrize("kind, as_of, expected", [
    ("weekly", date(2026, 11, 18), (date(2026, 11, 9), date(2026, 11, 15))),
    ("weekly", date(2026, 11, 16), (date(2026, 11, 9), date(2026, 11, 15))),
    ("weekly", date(2026, 11, 15), (date(2026, 11, 2), date(2026, 11, 8))),
    ("weekly", date(2027, 1, 1), (date(2026, 12, 21), date(2026, 12, 27))),
    ("monthly", date(2026, 12, 3), (date(2026, 11, 1), date(2026, 11, 30))),
    ("monthly", date(2027, 1, 1), (date(2026, 12, 1), date(2026, 12, 31))),
    ("monthly", date(2024, 3, 10), (date(2024, 2, 1), date(2024, 2, 29))),
])
def test_default_period_is_the_last_complete_week_or_month(kind, as_of, expected):
    assert periods.resolve(kind, None, None, as_of) == expected


@pytest.mark.parametrize("kind, start, end, error", [
    ("weekly", date(2026, 11, 10), date(2026, 11, 16), "period_not_aligned_weekly"),
    ("weekly", date(2026, 11, 9), date(2026, 11, 14), "period_not_aligned_weekly"),
    ("weekly", date(2026, 11, 2), date(2026, 11, 15), "period_not_aligned_weekly"),
    ("monthly", date(2026, 11, 2), date(2026, 11, 30), "period_not_aligned_monthly"),
    ("monthly", date(2026, 11, 1), date(2026, 11, 29), "period_not_aligned_monthly"),
    ("monthly", date(2026, 11, 9), date(2026, 11, 15), "period_not_aligned_monthly"),
    ("weekly", date(2026, 11, 30), date(2026, 12, 6), "period_not_complete"),
    ("weekly", date(2026, 11, 9), None, "period_requires_both_dates"),
])
def test_explicit_period_must_be_aligned_and_complete(kind, start, end, error):
    with pytest.raises(ValueError, match=error):
        periods.resolve(kind, start, end, date(2026, 12, 3))


def test_period_boundaries_are_half_open_in_utc():
    assert periods.start_of(date(2026, 11, 9)) == datetime(2026, 11, 9, tzinfo=timezone.utc)
    assert periods.exclusive_end(date(2026, 11, 15)) == datetime(2026, 11, 16, tzinfo=timezone.utc)
    assert periods.TIMEZONE == "UTC"


# ---------------------------------------------------------------- экономика (DEC-05)

def costs(*items):
    return eco.summarize_costs(list(items), date(2026, 11, 1), date(2026, 11, 30))


def item(amount, currency="RUB", day="2026-11-10"):
    return {"amount": amount, "currency": currency, "incurred_on": day}


def revenue(amount, currency="RUB", method="ga4_organic"):
    return {"amount": amount, "currency": currency, "method": method}


def by_name(metrics):
    return {m["metric"]: m for m in metrics}


def test_cost_efficiency_and_roi_follow_the_definitions():
    m = by_name(eco.economics_metrics(costs(item(100), item("50.5")), revenue(301)))
    assert m["recorded_cost"]["value"] == Decimal("150.5")
    assert m["cost_efficiency"]["value"] == Decimal(301) / Decimal("150.5")
    assert m["cost_efficiency"]["numerator"] == 301 and m["cost_efficiency"]["denominator"] == Decimal("150.5")
    assert m["roi"]["value"] == (Decimal(301) - Decimal("150.5")) / Decimal("150.5") * 100
    assert (m["cost_efficiency"]["formula_version"], m["roi"]["formula_version"]) == ("cost_efficiency_v1", "roi_v1")


def test_decimal_arithmetic_has_no_float_drift():
    m = by_name(eco.economics_metrics(costs(item("0.1"), item("0.2")), revenue("0.3")))
    assert m["recorded_cost"]["value"] == Decimal("0.3") and m["cost_efficiency"]["value"] == 1
    assert m["roi"]["value"] == 0


def test_measured_zero_revenue_is_zero_not_unavailable():
    m = by_name(eco.economics_metrics(costs(item(200)), revenue(0)))
    assert m["cost_efficiency"]["value"] == 0 and m["roi"]["value"] == -100
    assert m["cost_efficiency"]["reason"] is None


@pytest.mark.parametrize("cost_items, rev, reason", [
    ([], revenue(10), "recorded_cost_missing"),
    ([item(0)], revenue(10), "recorded_cost_zero"),
    ([item(100)], None, "attribution_unknown"),
    ([item(100)], {"amount": 10, "currency": "RUB"}, "attribution_unknown"),
    ([item(100)], {"amount": -1, "currency": "RUB", "method": "x"}, "attribution_unknown"),
    ([item(100, "RUB"), item(100, "USD")], revenue(10), "currency_mismatch"),
    ([item(100, "RUB")], revenue(10, "USD"), "currency_mismatch"),
    ([item(100, day="2026-12-01")], revenue(10), "recorded_cost_missing"),
    ([{"amount": "abc", "currency": "RUB", "incurred_on": "2026-11-10"}], revenue(10), "recorded_cost_invalid"),
    ([item(-5)], revenue(10), "recorded_cost_invalid"),
    ([item(5, "RU")], revenue(10, "RU"), "recorded_cost_invalid"),
    ([item(5, "")], revenue(10), "recorded_cost_invalid"),
    ([{"amount": 5, "currency": "RUB", "incurred_on": "не дата"}], revenue(10), "recorded_cost_invalid"),
    ([item(float("nan"))], revenue(10), "recorded_cost_invalid"),
])
def test_unavailable_cases_give_null_with_reason_never_zero(cost_items, rev, reason):
    m = by_name(eco.economics_metrics(costs(*cost_items), rev))
    assert m["cost_efficiency"]["value"] is None and m["cost_efficiency"]["reason"] == reason
    assert m["roi"]["value"] is None and m["roi"]["reason"] == reason


def test_costs_outside_the_period_are_counted_but_not_summed():
    summary = costs(item(100), item(900, day="2026-10-31"), item(900, day="2026-12-01"), {"amount": 1})
    assert summary["totals"] == {"RUB": Decimal(100)}
    assert (summary["in_period"], summary["outside_period"], summary["invalid"]) == (1, 2, 1)


def test_currency_is_case_insensitive_and_must_match_exactly_one_currency():
    assert by_name(eco.economics_metrics(costs(item(10, "rub")), revenue(30, "RUB")))["cost_efficiency"]["value"] == 3


# ---------------------------------------------------------------- HITL Execution Success v1

def test_hitl_golden_cohort_matches_the_hand_calculation():
    rows = by_name(sections.ledger_metrics(WEEK["inputs"], date(2026, 11, 9), date(2026, 11, 15)))
    main = rows["hitl_execution_success"]
    assert (main["numerator"], main["denominator"]) == (2, 6)
    assert main["value"] == Decimal(2) / Decimal(6) * 100 and main["coverage"] == Decimal(6) / Decimal(8)
    counts = {k: v["value"] for k, v in rows.items() if v["unit"] == "count"}
    assert counts == {
        "operations_in_cohort": 8, "operations_in_progress": 1, "operations_outcome_unknown": 1,
        "operations_verified": 3, "operations_rolled_back": 1, "operation_repeated_rows_ignored": 1,
        "operations_failed": 1, "operations_conflict": 1, "operations_verification_failed": 1,
        "approvals_approved": 1, "approvals_rejected": 1, "approvals_pending": 2,
    }
    assert rows["pending_age_max"]["value"] == 2 and rows["review_time_median"]["value"] == 3
    assert rows["time_saving"]["value"] is None and rows["time_saving"]["reason"] == "no_baseline_measurements"


def hitl(ops, approvals=()):
    return by_name(eco.hitl_metrics(list(ops), list(approvals), date(2026, 11, 9), date(2026, 11, 15)))


def op(oid, state, **extra):
    return {"operation_id": oid, "approval_id": "a", "state": state, "created_at": "2026-11-10T00:00:00Z", **extra}


def test_rollback_before_cutoff_leaves_the_denominator_but_not_the_numerator():
    main = hitl([op("1", "verified", rolled_back_at="2026-11-15T23:59:59Z"), op("2", "verified")])["hitl_execution_success"]
    assert (main["numerator"], main["denominator"], main["value"]) == (1, 2, 50)


def test_rollback_after_cutoff_is_not_known_at_the_cutoff():
    main = hitl([op("1", "verified", rolled_back_at="2026-11-16T00:00:00Z")])["hitl_execution_success"]
    assert (main["numerator"], main["denominator"]) == (1, 1)


def test_rolled_back_state_stays_in_the_denominator_and_is_never_a_success():
    """Журнал исполнения помечает откатанную операцию состоянием `rolled_back` и теряет прежний исход."""
    ops = [
        op("1", "verified"),
        op("2", "rolled_back", rolled_back_at="2026-11-12T00:00:00Z", verified_at="2026-11-10T05:00:00Z"),
        op("3", "rolled_back", rolled_back_at="2026-11-20T00:00:00Z", verified_at="2026-11-10T06:00:00Z"),
        op("4", "rolled_back", rolled_back_at="2026-11-20T00:00:00Z"),
        op("5", "rolled_back"),
    ]
    result = hitl(ops)
    main = result["hitl_execution_success"]
    # 1 проверена; 2 и 5 откачены до границы: в знаменателе без числителя; 3 проверена до границы, откат позже;
    # 4 исход к границе неизвестен (нет verified_at): считается незавершённой.
    assert (main["numerator"], main["denominator"], main["coverage"]) == (2, 4, Decimal("0.8"))
    assert main["value"] == 50
    assert (result["operations_in_progress"]["value"], result["operations_rolled_back"]["value"]) == (1, 2)


def test_latest_row_of_an_operation_is_chosen_by_moment_not_by_text():
    """12:00+03:00 это 09:00 UTC, раньше 10:00Z; по тексту порядок был бы обратным."""
    ops = [op("1", "failed", updated_at="2026-11-10T12:00:00+03:00"),
           op("1", "verified", updated_at="2026-11-10T10:00:00Z")]
    assert hitl(ops)["hitl_execution_success"]["value"] == 100
    assert hitl(list(reversed(ops)))["hitl_execution_success"]["value"] == 100


def test_unfinished_and_unknown_operations_stay_out_of_the_denominator_but_are_reported():
    result = hitl([op("1", "verified"), op("2", "queued"), op("3", "verifying"), op("4", "outcome_unknown")])
    assert result["hitl_execution_success"]["denominator"] == 1
    assert (result["operations_in_progress"]["value"], result["operations_outcome_unknown"]["value"]) == (2, 1)
    assert result["hitl_execution_success"]["coverage"] == Decimal("0.25")


def test_logical_operations_are_counted_once_not_per_attempt():
    ops = [op("1", "failed", updated_at="2026-11-10T01:00:00Z"), op("1", "failed", updated_at="2026-11-10T02:00:00Z"),
           op("1", "verified", updated_at="2026-11-10T03:00:00Z")]
    result = hitl(ops)
    assert result["hitl_execution_success"]["denominator"] == 1 and result["hitl_execution_success"]["value"] == 100
    assert result["operation_repeated_rows_ignored"]["value"] == 2
    assert hitl(list(reversed(ops)))["hitl_execution_success"]["value"] == 100


def test_cohort_is_operations_with_approval_created_in_the_period():
    ops = [op("1", "verified", approval_id=None), op("2", "verified", created_at="2026-11-08T23:59:59Z"),
           op("3", "verified", created_at="2026-11-16T00:00:00Z"), op("4", "verified", created_at="2026-11-09T00:00:00Z")]
    assert hitl(ops)["operations_in_cohort"]["value"] == 1


def test_no_completed_operations_gives_null_not_zero_percent():
    main = hitl([op("1", "queued")])["hitl_execution_success"]
    assert main["value"] is None and main["reason"] == "no_completed_operations"
    assert hitl([])["hitl_execution_success"]["value"] is None


def test_approval_metrics_use_the_cutoff_for_pending_age_and_review_time():
    approvals = [
        {"approval_id": "1", "decision": "approved", "requested_at": "2026-11-09T00:00:00Z", "decided_at": "2026-11-09T01:00:00Z"},
        {"approval_id": "2", "decision": "approved", "requested_at": "2026-11-09T00:00:00Z", "decided_at": "2026-11-09T05:00:00Z"},
        {"approval_id": "3", "decision": "rejected", "requested_at": "2026-11-09T00:00:00Z", "decided_at": "2026-11-09T09:00:00Z"},
        {"approval_id": "4", "decision": "pending", "requested_at": "2026-11-15T12:00:00Z"},
        {"approval_id": "5", "decision": "pending", "requested_at": "2026-11-16T12:00:00Z"},
    ]
    result = hitl([], approvals)
    assert result["review_time_median"]["value"] == 5
    assert (result["approvals_approved"]["value"], result["approvals_rejected"]["value"], result["approvals_pending"]["value"]) == (2, 1, 1)
    assert result["pending_age_max"]["value"] == Decimal("0.5")


# ---------------------------------------------------------------- секции

def gsc_rows():
    return WEEK["raw"]["gsc"]


def groups():
    return WEEK["inputs"]["query_groups"]


def search(records=None, groups_=None, source=None, impressions=4000):
    return {(m["dimension"], m["metric"]): m for m in sections.search_groups(
        gsc_rows() if records is None else records, groups() if groups_ is None else groups_,
        source or {"state": "healthy", "detail_coverage": "limited"}, date(2026, 11, 9), date(2026, 11, 15), impressions)}


def test_query_groups_use_weighted_position_and_ctr_from_sums():
    m = search()
    assert m[("commercial", "query_group_position")]["value"] == Decimal("4.5")
    assert m[("commercial", "query_group_position")]["denominator"] == 400
    assert m[("commercial", "query_group_ctr")]["value"] == Decimal(17) / Decimal(500)
    assert m[("commercial", "query_group_clicks")]["value"] == 17
    assert m[("commercial", "query_group_clicks")]["coverage"] == Decimal(750) / Decimal(4000)


def test_one_query_on_two_pages_is_summed_once_and_rows_outside_the_period_are_ignored():
    m = search()
    assert m[("commercial", "query_group_impressions")]["value"] == 500
    assert sum(m[(g, "query_group_impressions")]["value"] for g in ("commercial", "informational", "__ungrouped__")) == 750


def test_ctr_is_not_an_average_of_row_ctrs():
    records = [{"date": "2026-11-09", "query": "купить а", "clicks": 1, "impressions": 2, "position": 1.0, "ctr": 0.5},
               {"date": "2026-11-10", "query": "купить б", "clicks": 9, "impressions": 998, "position": 1.0, "ctr": 0.009}]
    assert search(records)[("commercial", "query_group_ctr")]["value"] == Decimal("0.01")


def test_first_matching_group_wins_and_the_rest_is_ungrouped():
    records = [{"date": "2026-11-09", "query": "как купить", "clicks": 1, "impressions": 10, "position": 2.0}]
    m = search(records)
    assert m[("commercial", "query_group_clicks")]["value"] == 1 and m[("informational", "query_group_clicks")]["value"] is None


def test_exact_match_group_does_not_match_substrings():
    g = [{"name": "brand", "terms": ["Окна Плюс"], "match": "exact"}]
    records = [{"date": "2026-11-09", "query": "окна плюс", "clicks": 1, "impressions": 10, "position": 2.0},
               {"date": "2026-11-09", "query": "окна плюс цена", "clicks": 1, "impressions": 10, "position": 2.0}]
    m = search(records, g)
    assert m[("brand", "query_group_clicks")]["value"] == 1 and m[("__ungrouped__", "query_group_clicks")]["value"] == 1


def test_empty_group_is_unavailable_not_zero():
    m = search([{"date": "2026-11-09", "query": "ремонт", "clicks": 1, "impressions": 10, "position": 2.0}])
    assert m[("commercial", "query_group_clicks")]["value"] is None
    assert m[("commercial", "query_group_clicks")]["reason"] == "no_rows_for_group"


def test_group_with_zero_impressions_has_no_ctr_and_no_position():
    m = search([{"date": "2026-11-09", "query": "купить", "clicks": 0, "impressions": 0, "position": 3.0}])
    assert m[("commercial", "query_group_clicks")]["value"] == 0
    assert m[("commercial", "query_group_ctr")]["value"] is None and m[("commercial", "query_group_ctr")]["reason"] == "no_impressions"
    assert m[("commercial", "query_group_position")]["reason"] == "no_position_weight"


@pytest.mark.parametrize("groups_, source, reason", [
    (None, {"state": "healthy"}, "query_groups_not_defined"),
    ([], {"state": "healthy"}, "query_groups_not_defined"),
    (WEEK["inputs"]["query_groups"], {"state": "error", "reason": "gsc_failed"}, "gsc_failed"),
    (WEEK["inputs"]["query_groups"], {"state": "healthy", "detail_coverage": "unavailable"}, "healthy"),
])
def test_groups_are_unavailable_without_definitions_or_detail_rows(groups_, source, reason):
    (only,) = sections.search_groups(gsc_rows(), groups_, source, date(2026, 11, 9), date(2026, 11, 15), 4000)
    assert only["value"] is None and only["reason"] == reason


def test_group_coverage_is_empty_when_property_impressions_are_unknown():
    assert search(impressions=None)[("commercial", "query_group_clicks")]["coverage"] is None


@pytest.mark.parametrize("block, value, reason", [
    ({"good": 0, "needs_improvement": 0, "poor": 0, "unknown": 5}, None, "no_measured_pages"),
    ({"good": 1, "needs_improvement": 0, "poor": 0}, Decimal(100), None),
    ({"good": -1, "needs_improvement": 0, "poor": 0}, None, "cwv_counts_invalid"),
    ({"good": 1.5, "needs_improvement": 0, "poor": 0}, None, "cwv_counts_invalid"),
    ({"good": True, "needs_improvement": 0, "poor": 0}, None, "cwv_counts_invalid"),
    ({"good": 1, "needs_improvement": 0}, None, "cwv_counts_invalid"),
    (None, None, "cwv_not_provided"),
    ("не объект", None, "cwv_not_provided"),
])
def test_cwv_share_has_numerator_denominator_and_honest_unavailability(block, value, reason):
    first = sections.web_vitals(block)[0]
    assert first["value"] == value and first["reason"] == reason


def test_cwv_unknown_pages_reduce_coverage_without_entering_the_share():
    first, unknown = sections.web_vitals({"good": 30, "needs_improvement": 10, "poor": 10, "unknown": 50})
    assert (first["value"], first["coverage"], unknown["value"]) == (Decimal(60), Decimal("0.5"), 50)
    assert sections.web_vitals({"good": 1, "needs_improvement": 0, "poor": 0})[1]["value"] is None


def test_crawl_and_task_counts_are_validated():
    ok = {m["dimension"] or m["metric"]: m["value"] for m in sections.crawl_errors({"pages_crawled": 10, "by_class": {"4xx": 1, "5xx": 1}})}
    assert ok["crawl_errors_total"] == 2 and ok["crawl_error_rate"] == 20
    assert sections.crawl_errors({"pages_crawled": 0, "by_class": {"4xx": 0}})[2]["reason"] == "no_pages_crawled"
    assert sections.crawl_errors({"pages_crawled": 5, "by_class": {"4xx": -1}})[0]["reason"] == "crawl_counts_invalid"
    assert sections.crawl_errors({"pages_crawled": 5, "by_class": {}})[0]["reason"] == "crawl_counts_invalid"
    assert sections.task_statuses({"by_status": {"A": 1, "B": "x"}})[0]["reason"] == "task_counts_invalid"
    assert sections.task_statuses(None)[0]["reason"] == "tasks_not_provided"


def test_zero_errors_is_a_measured_zero():
    total = sections.crawl_errors({"pages_crawled": 10, "by_class": {"4xx": 0}})[1]
    assert total["value"] == 0 and total["reason"] is None


# ---------------------------------------------------------------- золотые отчёты

WEEK_GOLDEN = [
    ("search", "gsc_clicks", "property_total", "120", "measured", ""),
    ("search", "gsc_impressions", "property_total", "4000", "measured", ""),
    ("search", "gsc_ctr", "property_total", "0.03", "measured", ""),
    ("search", "gsc_position", "property_total", "7.5", "measured", ""),
    ("search", "query_group_clicks", "commercial", "17", "measured", ""),
    ("search", "query_group_impressions", "commercial", "500", "measured", ""),
    ("search", "query_group_ctr", "commercial", "0.034", "measured", ""),
    ("search", "query_group_position", "commercial", "4.5", "measured", ""),
    ("search", "query_group_clicks", "informational", "1", "measured", ""),
    ("search", "query_group_impressions", "informational", "200", "measured", ""),
    ("search", "query_group_ctr", "informational", "0.005", "measured", ""),
    ("search", "query_group_position", "informational", "10", "measured", ""),
    ("search", "query_group_clicks", "__ungrouped__", "0", "measured", ""),
    ("search", "query_group_impressions", "__ungrouped__", "50", "measured", ""),
    ("search", "query_group_ctr", "__ungrouped__", "0", "measured", ""),
    ("search", "query_group_position", "__ungrouped__", "20", "measured", ""),
    ("core_web_vitals", "cwv_good_share", "", "60", "measured", ""),
    ("core_web_vitals", "cwv_pages_unknown", "", "100", "measured", ""),
    ("crawl", "crawl_pages_crawled", "", "500", "measured", ""),
    ("crawl", "crawl_errors_total", "", "20", "measured", ""),
    ("crawl", "crawl_error_rate", "", "4", "measured", ""),
    ("crawl", "crawl_errors_by_class", "4xx", "12", "measured", ""),
    ("crawl", "crawl_errors_by_class", "5xx", "3", "measured", ""),
    ("crawl", "crawl_errors_by_class", "timeout", "5", "measured", ""),
    ("tasks", "tasks_total", "", "15", "measured", ""),
    ("tasks", "tasks_by_status", "COMPLETED", "10", "measured", ""),
    ("tasks", "tasks_by_status", "FAILED", "1", "measured", ""),
    ("tasks", "tasks_by_status", "PENDING", "4", "measured", ""),
    ("hitl", "hitl_execution_success", "", "33.333333", "measured", ""),
    ("hitl", "operations_in_cohort", "", "8", "measured", ""),
    ("hitl", "operations_in_progress", "", "1", "measured", ""),
    ("hitl", "operations_outcome_unknown", "", "1", "measured", ""),
    ("hitl", "operations_verified", "", "3", "measured", ""),
    ("hitl", "operations_rolled_back", "", "1", "measured", ""),
    ("hitl", "operation_repeated_rows_ignored", "", "1", "measured", ""),
    ("hitl", "operations_failed", "", "1", "measured", ""),
    ("hitl", "operations_conflict", "", "1", "measured", ""),
    ("hitl", "operations_verification_failed", "", "1", "measured", ""),
    ("hitl", "approvals_approved", "", "1", "measured", ""),
    ("hitl", "approvals_rejected", "", "1", "measured", ""),
    ("hitl", "approvals_pending", "", "2", "measured", ""),
    ("hitl", "pending_age_max", "", "2", "measured", ""),
    ("hitl", "review_time_median", "", "3", "measured", ""),
    ("hitl", "time_saving", "", "", "unavailable", "no_baseline_measurements"),
    ("journal", "journal_entries", "", "", "unavailable", "journal_not_provided"),
]


def test_weekly_golden_report_matches_hand_calculated_rows():
    assert project(table(WEEK)) == WEEK_GOLDEN


MONTH_GOLDEN = [
    ("score", "ff_score_latest", "", "74.5", "measured", ""),
    ("score", "ff_score_delta", "", "4.5", "measured", ""),
    ("score", "ff_score_insufficient_data_events", "", "1", "measured", ""),
    ("score", "eeat_score_latest", "", "60", "measured", ""),
    ("traffic", "ga4_sessions_all_channels", "", "1200", "measured", ""),
    ("traffic", "ga4_users_all_channels", "", "900", "measured", ""),
    ("traffic", "ga4_key_events_all_channels", "", "0", "measured", ""),
    ("traffic", "ga4_revenue_all_channels", "", "45000.5", "measured", ""),
    ("traffic", "organic_sessions", "", "", "unavailable", "organic_channel_filter_not_applied"),
    ("traffic", "yandex_shows", "", "3000", "measured", ""),
    ("traffic", "yandex_clicks", "", "150", "measured", ""),
    ("economics", "recorded_cost", "", "15000.25", "measured", ""),
    ("economics", "attributed_organic_revenue", "", "45000.5", "measured", ""),
    ("economics", "cost_efficiency", "", "2.999983", "measured", ""),
    ("economics", "roi", "", "199.998333", "measured", ""),
    ("economics", "cost_items_in_period", "", "2", "measured", ""),
    ("economics", "cost_items_outside_period", "", "1", "measured", ""),
    ("economics", "cost_items_invalid", "", "0", "measured", ""),
    ("hitl", "hitl_execution_success", "", "", "unavailable", "no_completed_operations"),
    ("hitl", "operations_in_cohort", "", "0", "measured", ""),
    ("hitl", "operations_in_progress", "", "0", "measured", ""),
    ("hitl", "operations_outcome_unknown", "", "0", "measured", ""),
    ("hitl", "operations_verified", "", "0", "measured", ""),
    ("hitl", "operations_rolled_back", "", "0", "measured", ""),
    ("hitl", "operation_repeated_rows_ignored", "", "0", "measured", ""),
    ("hitl", "operations_failed", "", "0", "measured", ""),
    ("hitl", "operations_conflict", "", "0", "measured", ""),
    ("hitl", "operations_verification_failed", "", "0", "measured", ""),
    ("hitl", "approvals_approved", "", "0", "measured", ""),
    ("hitl", "approvals_rejected", "", "0", "measured", ""),
    ("hitl", "approvals_pending", "", "0", "measured", ""),
    ("hitl", "pending_age_max", "", "", "unavailable", "no_pending_approvals"),
    ("hitl", "review_time_median", "", "", "unavailable", "no_decided_approvals"),
    ("hitl", "time_saving", "", "", "unavailable", "no_baseline_measurements"),
    ("journal", "journal_entries", "", "2", "measured", ""),
]


def test_monthly_golden_report_matches_hand_calculated_rows():
    assert project(table(MONTH)) == MONTH_GOLDEN


def test_monthly_cost_efficiency_value_is_checked_against_exact_division():
    row = find(table(MONTH), "cost_efficiency")
    assert Decimal(row["value"]) == (Decimal("45000.5") / Decimal("15000.25")).quantize(Decimal("0.000001"))
    assert (row["numerator"], row["denominator"], row["formula_version"]) == ("45000.5", "15000.25", "cost_efficiency_v1")


def test_every_row_has_schema_version_period_and_data_mode():
    for data in (WEEK, MONTH):
        for row in table(data):
            assert row["schema_version"] == SCHEMA_VERSION and row["data_mode"] == "connected"
            assert (row["period_start"], row["period_end"]) == (data["period"]["start"], data["period"]["end"])
            assert (row["status"] == "unavailable") == (row["value"] == "") and (row["status"] == "unavailable") == bool(row["reason"])


def test_columns_are_fixed_in_name_and_order():
    first_line = compose.render_files(WEEK)["report.csv"].decode("utf-8").split("\r\n")[0]
    assert first_line == ",".join(f'"{c}"' for c in REPORT_COLUMNS)
    assert REPORT_COLUMNS[:5] == ("schema_version", "report_type", "period_start", "period_end", "data_mode")
    journal_line = compose.render_files(MONTH)["journal.csv"].decode("utf-8").split("\r\n")[0]
    assert journal_line == ",".join(f'"{c}"' for c in JOURNAL_COLUMNS)


def test_source_timestamps_and_snapshot_ids_are_carried_into_rows():
    rows = table(WEEK)
    clicks = find(rows, "gsc_clicks", "property_total")
    assert (clicks["source"], clicks["source_snapshot_id"], clicks["source_captured_at"]) == ("gsc", "gsc-1", "2026-11-16T01:00:00+00:00")
    cwv = find(rows, "cwv_good_share")
    assert (cwv["source_snapshot_id"], cwv["source_captured_at"], cwv["numerator"], cwv["denominator"], cwv["coverage"]) == (
        "cwv-1", "2026-11-16T02:00:00+00:00", "60", "100", "0.5")


def test_missing_source_gives_unavailable_with_reason_not_a_fabricated_zero():
    data = fresh(MONTH)
    data["sources"][1].update(state="no_data", reason="no_rows_for_period")
    data["aggregates"]["ga4"] = {"sessions": None, "users": None, "conversions": None, "revenue": None}
    rows = table(data)
    for name in ("ga4_sessions_all_channels", "ga4_key_events_all_channels", "ga4_revenue_all_channels"):
        row = find(rows, name)
        assert (row["value"], row["status"], row["reason"]) == ("", "unavailable", "no_rows_for_period")


def test_organic_sessions_stay_unavailable_even_when_ga4_is_present():
    row = find(table(MONTH), "organic_sessions")
    assert row["status"] == "unavailable" and row["reason"] == "organic_channel_filter_not_applied"
    assert find(table(MONTH), "ga4_key_events_all_channels")["value"] == "0"


def test_score_provenance_comes_from_the_latest_history_entry():
    row = find(table(MONTH), "ff_score_latest")
    assert (row["source_snapshot_id"], row["source_captured_at"], row["formula_version"]) == ("m2", "2026-11-25T10:00:00+00:00", "ff_score_v2")
    empty = fresh(MONTH)
    empty["aggregates"]["ff_score"] = {"count": 0, "insufficient_count": 2, "delta": None, "history": []}
    assert find(table(empty), "ff_score_latest")["reason"] == "insufficient_data"


# ---------------------------------------------------------------- воспроизводимость и манифест

def test_same_frozen_data_gives_identical_bytes_and_order():
    assert compose.render_files(WEEK) == compose.render_files(fresh(WEEK))
    assert compose.render_files(MONTH) == compose.render_files(fresh(MONTH))


def test_input_order_does_not_change_values_or_row_order():
    shuffled = fresh(WEEK)
    rng = random.Random(7)
    for key in ("operations", "approvals"):
        rng.shuffle(shuffled["inputs"][key])
    rng.shuffle(shuffled["raw"]["gsc"])
    assert compose.render_files(shuffled) == compose.render_files(WEEK)
    month = fresh(MONTH)
    month["inputs"]["journal"].reverse()
    assert compose.render_files(month) == compose.render_files(MONTH)


def test_generation_time_is_in_the_manifest_only():
    files = compose.render_files(WEEK)
    first = compose.build_manifest(WEEK, files, report_id="weekly-a", generated_at=NOW)
    second = compose.build_manifest(WEEK, files, report_id="weekly-b", generated_at=NOW.replace(day=4))
    assert first["content_hash"] == second["content_hash"] and first["files"] == second["files"]
    assert first["generated_at"] != second["generated_at"]
    assert b"2026-12-03" not in files["report.csv"]


def test_manifest_lists_hashes_periods_snapshots_versions_and_rules():
    files = compose.render_files(MONTH)
    manifest = compose.build_manifest(MONTH, files, report_id="monthly-x", generated_at=NOW)
    assert (manifest["report_id"], manifest["report_version"], manifest["report_type"]) == ("monthly-x", 1, "monthly")
    assert manifest["period"] == {"start": "2026-11-01", "end": "2026-11-30", "timezone": "UTC",
                                  "boundaries": "start 00:00:00 inclusive, end+1 day 00:00:00 exclusive"}
    assert {f["name"]: f["sha256"] for f in manifest["files"]} == {n: hashlib.sha256(b).hexdigest() for n, b in files.items()}
    assert [f["rows"] for f in manifest["files"]] == [2, len(MONTH_GOLDEN)]
    by_source = {s["source"]: s for s in manifest["source_snapshots"]}
    assert by_source["ga4"]["snapshot_id"] == "ga4-m" and by_source["ga4"]["captured_at"] == "2026-12-01T01:00:05+00:00"
    assert by_source["cwv"]["state"] == "not_provided" and by_source["ledger"]["state"] == "provided"
    assert manifest["formula_versions"]["cost_efficiency"] == "cost_efficiency_v1"
    assert manifest["csv_rules"]["encoding"] == "utf-8" and manifest["csv_rules"]["null_representation"].startswith("empty_string")
    assert manifest["data_mode"] == "connected" and manifest["sample_data_notice"] is None


def test_manifest_verification_detects_changed_data():
    files = compose.render_files(WEEK)
    manifest = compose.build_manifest(WEEK, files, report_id="weekly-a", generated_at=NOW)
    assert compose.verify_manifest(WEEK, manifest) == {"reproducible": True, "reason": None}
    changed = fresh(WEEK)
    changed["inputs"]["cwv"]["good"] = 61
    assert compose.verify_manifest(changed, manifest) == {"reproducible": False, "reason": "hash_mismatch"}
    assert compose.verify_manifest(WEEK, {**manifest, "generator_version": "old"})["reproducible"] is None


def test_journal_file_is_absent_not_empty_when_the_journal_is_not_provided():
    assert list(compose.render_files(WEEK)) == ["report.csv"]
    manifest = compose.build_manifest(WEEK, compose.render_files(WEEK), report_id="w", generated_at=NOW)
    assert manifest["unavailable_files"] == [{"name": "journal.csv", "reason": "journal_not_provided"}]


# ---------------------------------------------------------------- sample, снимки

def test_sample_mode_is_marked_in_rows_manifest_and_notice():
    sample = fresh(WEEK)
    sample["data_mode"] = "sample"
    assert {r["data_mode"] for r in table(sample)} == {"sample"}
    manifest = compose.build_manifest(sample, compose.render_files(sample), report_id="w", generated_at=NOW)
    assert manifest["data_mode"] == "sample" and manifest["sample_data_notice"] == "sample_data_not_measured_values"
    sample_month = fresh(MONTH)
    sample_month["data_mode"] = "sample"
    assert {r["data_mode"] for r in table(sample_month, "journal.csv")} == {"sample"}


@pytest.mark.parametrize("block, metric, section", [
    ("cwv", "cwv_good_share", "core_web_vitals"), ("crawl_errors", "crawl_errors_total", "crawl"),
    ("tasks", "tasks_total", "tasks"), ("ledger", "hitl_execution_success", "hitl"),
])
def test_input_block_without_a_snapshot_is_rejected_as_unverifiable(block, metric, section):
    data = fresh(WEEK)
    del data["inputs"]["snapshots"][block]
    rows = table(data)
    row = find(rows, metric)
    assert (row["status"], row["reason"], row["source_snapshot_id"], row["section"]) == ("unavailable", "snapshot_missing", "", section)
    assert [r for r in rows if r["section"] == section] == [row]


def test_snapshot_without_time_is_not_a_snapshot():
    data = fresh(WEEK)
    data["inputs"]["snapshots"]["cwv"] = {"snapshot_id": "x", "captured_at": ""}
    assert find(table(data), "cwv_good_share")["reason"] == "snapshot_missing"


def test_economics_and_journal_need_their_snapshots_too():
    data = fresh(MONTH)
    data["inputs"]["snapshots"] = {}
    rows = table(data)
    assert find(rows, "cost_efficiency")["reason"] == "snapshot_missing"
    assert find(rows, "journal_entries")["reason"] == "snapshot_missing"
    assert list(compose.render_files(data)) == ["report.csv"]
    manifest = compose.build_manifest(data, compose.render_files(data), report_id="m", generated_at=NOW)
    assert manifest["unavailable_files"] == [{"name": "journal.csv", "reason": "snapshot_missing"}]


def test_unsupported_or_legacy_data_is_rejected():
    for data in ({"report_type": "weekly", "period": {"start": "2026-11-09", "end": "2026-11-15"}},
                 {**WEEK, "report_type": "raw"}, {**WEEK, "schema_version": "report_schema_v0"}):
        with pytest.raises(compose.ReportSchemaUnsupported):
            compose.render_files(data)


# ---------------------------------------------------------------- журнал

def test_journal_keeps_proposed_approved_sent_applied_verified_and_rollback_apart():
    rows = table(MONTH, "journal.csv")
    assert [r["operation_id"] for r in rows] == ["o1", "o2"]
    first, second = rows
    assert (first["state"], first["proposed_at"], first["rolled_back_at"], first["verified_at"], first["applied_at"]) == (
        "rolled_back", "2026-11-02T09:00:00+00:00", "2026-11-03T09:00:00+00:00", "", "")
    assert (second["state"], second["verified_at"], second["applied_at"], second["sent_at"]) == ("verified", "2026-11-10T09:05:00+00:00", "", "")
    assert (second["attempts"], second["actor"], second["role"]) == ("1", "u1", "owner")


def test_journal_period_filter_uses_the_first_stage_time_and_is_half_open():
    entries = [{"operation_id": "a", "state": "x", "proposed_at": "2026-11-30T23:59:59Z"},
               {"operation_id": "b", "state": "x", "proposed_at": "2026-12-01T00:00:00Z"},
               {"operation_id": "c", "state": "x", "approved_at": "2026-11-01T00:00:00Z"},
               {"operation_id": "d", "state": "x"}]
    data = fresh(MONTH)
    data["inputs"]["journal"] = entries
    assert [r["operation_id"] for r in table(data, "journal.csv")] == ["c", "a"]


def test_journal_truncates_long_text_and_keeps_only_known_columns():
    data = fresh(MONTH)
    data["inputs"]["journal"] = [{"operation_id": "a", "state": "failed", "proposed_at": "2026-11-02T00:00:00Z",
                                  "error_reason": "x" * 1000, "authorization": "Bearer secret", "raw_html": "<p>x</p>", "attempts": -1}]
    (row,) = table(data, "journal.csv")
    assert len(row["error_reason"]) == 300 and row["attempts"] == "" and set(row) == set(JOURNAL_COLUMNS)
    assert b"secret" not in compose.render_files(data)["journal.csv"]


# ---------------------------------------------------------------- CSV

@pytest.mark.parametrize("text", ["=1+1", "+1", "-1+2", "@SUM(A1)", "\t=1", "＝1", "\r=1", "\ufeff=1", "'=1"])
def test_formula_like_text_is_neutralised_in_every_text_column(text):
    data = fresh(WEEK)
    data["inputs"]["query_groups"] = [{"name": text, "terms": ["купить"], "match": "contains"}]
    data["inputs"]["crawl_errors"]["by_class"] = {text: 1}
    data["inputs"]["tasks"]["by_status"] = {text: 2}
    dimensions = {r["dimension"] for r in table(data)}
    assert "'" + text in dimensions and text not in dimensions
    month = fresh(MONTH)
    month["inputs"]["journal"] = [{"operation_id": text, "state": text, "target": text, "proposed_at": "2026-11-02T00:00:00Z"}]
    (row,) = table(month, "journal.csv")
    assert (row["operation_id"], row["state"], row["target"]) == ("'" + text,) * 3


def test_negative_numbers_are_not_mangled_but_negative_text_is():
    month = fresh(MONTH)
    month["aggregates"]["ff_score"]["delta"] = -2.5
    assert find(table(month), "ff_score_delta")["value"] == "-2.5"
    week = fresh(WEEK)
    week["inputs"]["tasks"]["by_status"] = {"-2.5x": 1}
    assert find(table(week), "tasks_by_status", "'-2.5x")["value"] == "1"


def test_csv_encoding_quoting_and_line_endings_follow_the_rules():
    raw = compose.render_files(WEEK)["report.csv"]
    assert not raw.startswith(b"\xef\xbb\xbf") and raw.endswith(b"\r\n")
    text = raw.decode("utf-8")
    assert all(line.startswith('"') and line.endswith('"') for line in text.split("\r\n")[:-1])
    data = fresh(WEEK)
    data["inputs"]["query_groups"][0]["name"] = 'группа, "с" кавычкой\nи строкой'
    assert find(table(data), "query_group_clicks", 'группа, "с" кавычкой\nи строкой')["value"] == "17"


def test_cyrillic_text_survives_the_round_trip():
    data = fresh(WEEK)
    data["inputs"]["query_groups"][0]["name"] = "Коммерческие запросы"
    assert find(table(data), "query_group_clicks", "Коммерческие запросы")["value"] == "17"


def test_numbers_use_a_decimal_point_without_exponent_or_trailing_zeros():
    assert [__import__("services.reporting_service.report_builders.rows", fromlist=["fmt"]).fmt(v) for v in
            (Decimal("1E+3"), Decimal("0.100000"), 5, 2.5, Decimal("1.0000005"), Decimal("1.0000015"), None, Decimal("0E-10"))] == [
        "1000", "0.1", "5", "2.5", "1", "1.000002", "", "0"]


def test_manifest_row_count_ignores_line_breaks_inside_quoted_cells():
    data = fresh(WEEK)
    data["inputs"]["journal"] = [{"operation_id": "o1", "proposed_at": "2026-11-10T10:00:00Z", "state": "failed",
                                  "error_reason": "line1\r\nline2\r\nline3"}]
    files = compose.render_files(data)
    manifest = compose.build_manifest(data, files, report_id="w", generated_at=NOW)
    counted = {item["name"]: item["rows"] for item in manifest["files"]}
    assert counted["journal.csv"] == 1
    assert counted["report.csv"] == len(table(data))


@pytest.mark.parametrize("bad", [{"clicks": "abc"}, {"impressions": -1}, {"impressions": 1.5}, {"position": "x"}])
def test_invalid_gsc_row_is_a_controlled_error_not_a_python_message(bad):
    row = {"date": "2026-11-10", "query": "a", "clicks": 1, "impressions": 5, "position": 2, **bad}
    with pytest.raises(ValueError, match="^gsc_row_invalid$"):
        sections.search_groups([row], [{"name": "g", "terms": ["a"], "match": "contains"}], {"state": "healthy"},
                               date(2026, 11, 9), date(2026, 11, 15), 10)
