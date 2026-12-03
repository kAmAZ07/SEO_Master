"""Замороженные наборы для проверки отчётов v1 (AL-15): weekly 9–15 ноября 2026 и monthly за ноябрь 2026.

Значения рассчитаны вручную, ожидаемые строки записаны в tests/unit/test_report_v1.py.
"""
import copy

WEEK = {
    "schema_version": "report_schema_v1", "report_type": "weekly", "data_mode": "connected", "project_id": "p1",
    "period": {"start": "2026-11-09", "end": "2026-11-15"},
    "sources": [
        {"source": "gsc", "state": "healthy", "reason": None, "snapshot_id": "gsc-1", "captured_at": "2026-11-16T01:00:00+00:00", "detail_coverage": "limited"},
        {"source": "ga4", "state": "no_data", "reason": "no_rows_for_period", "snapshot_id": "ga4-1", "captured_at": "2026-11-16T01:00:05+00:00"},
        {"source": "yandex", "state": "not_configured", "reason": "yandex_not_configured", "snapshot_id": "ya-1", "captured_at": None},
    ],
    "raw": {"gsc": [
        {"date": "2026-11-09", "query": "купить окна", "page": "/a", "clicks": 10, "impressions": 100, "position": 3.0},
        {"date": "2026-11-10", "query": "купить окна", "page": "/b", "clicks": 5, "impressions": 300, "position": 5.0},
        {"date": "2026-11-11", "query": "окна цена", "page": "/a", "clicks": 2, "impressions": 100, "position": None},
        {"date": "2026-11-12", "query": "как выбрать окна", "page": "/c", "clicks": 1, "impressions": 200, "position": 10.0},
        {"date": "2026-11-13", "query": "ремонт", "page": "/d", "clicks": 0, "impressions": 50, "position": 20.0},
        {"date": "2026-11-20", "query": "купить окна", "page": "/a", "clicks": 99, "impressions": 999, "position": 1.0},
    ], "ga4": [], "yandex": []},
    "aggregates": {"gsc": {"clicks": 120, "impressions": 4000, "ctr": 0.03, "avg_position": 7.5},
                   "ga4": {"sessions": None, "users": None, "conversions": None, "revenue": None},
                   "yandex": {"shows": None, "clicks": None}, "ff_score": {}, "changelog": {}},
    "inputs": {
        "snapshots": {n: {"snapshot_id": f"{n}-1", "captured_at": "2026-11-16T02:00:00+00:00", "source": f"{n}_src"}
                      for n in ("cwv", "crawl_errors", "tasks", "ledger", "economics")},
        "query_groups": [{"name": "commercial", "terms": ["купить", "цена"], "match": "contains"},
                         {"name": "informational", "terms": ["как", "что"], "match": "contains"}],
        "cwv": {"good": 60, "needs_improvement": 25, "poor": 15, "unknown": 100},
        "crawl_errors": {"pages_crawled": 500, "by_class": {"4xx": 12, "5xx": 3, "timeout": 5}},
        "tasks": {"by_status": {"PENDING": 4, "COMPLETED": 10, "FAILED": 1}},
        "operations": [
            {"operation_id": "o1", "approval_id": "a1", "state": "verified", "created_at": "2026-11-09T09:00:00Z", "updated_at": "2026-11-09T10:00:00Z"},
            {"operation_id": "o1", "approval_id": "a1", "state": "failed", "created_at": "2026-11-09T09:00:00Z", "updated_at": "2026-11-09T09:30:00Z"},
            {"operation_id": "o2", "approval_id": "a2", "state": "verified", "created_at": "2026-11-10T09:00:00Z", "rolled_back_at": "2026-11-12T09:00:00Z"},
            {"operation_id": "o3", "approval_id": "a3", "state": "verified", "created_at": "2026-11-10T10:00:00Z", "rolled_back_at": "2026-11-20T09:00:00Z"},
            {"operation_id": "o4", "approval_id": "a4", "state": "failed", "created_at": "2026-11-11T09:00:00Z"},
            {"operation_id": "o5", "approval_id": "a5", "state": "conflict", "created_at": "2026-11-11T10:00:00Z"},
            {"operation_id": "o6", "approval_id": "a6", "state": "verification_failed", "created_at": "2026-11-12T10:00:00Z"},
            {"operation_id": "o7", "approval_id": "a7", "state": "outcome_unknown", "created_at": "2026-11-13T10:00:00Z"},
            {"operation_id": "o8", "approval_id": "a8", "state": "applied_unverified", "created_at": "2026-11-14T10:00:00Z"},
            {"operation_id": "o9", "approval_id": "a9", "state": "verified", "created_at": "2026-11-02T10:00:00Z"},
            {"operation_id": "o10", "approval_id": None, "state": "verified", "created_at": "2026-11-12T10:00:00Z"},
        ],
        "approvals": [
            {"approval_id": "a1", "decision": "approved", "requested_at": "2026-11-09T08:00:00Z", "decided_at": "2026-11-09T10:00:00Z"},
            {"approval_id": "a2", "decision": "rejected", "requested_at": "2026-11-10T00:00:00Z", "decided_at": "2026-11-10T04:00:00Z"},
            {"approval_id": "a3", "decision": "pending", "requested_at": "2026-11-14T00:00:00Z"},
            {"approval_id": "a4", "decision": "approved", "requested_at": "2026-11-15T00:00:00Z", "decided_at": "2026-11-17T00:00:00Z"},
        ],
    },
}

MONTH = {
    "schema_version": "report_schema_v1", "report_type": "monthly", "data_mode": "connected", "project_id": "p1",
    "period": {"start": "2026-11-01", "end": "2026-11-30"},
    "sources": [
        {"source": "gsc", "state": "healthy", "snapshot_id": "gsc-m", "captured_at": "2026-12-01T01:00:00+00:00"},
        {"source": "ga4", "state": "healthy", "snapshot_id": "ga4-m", "captured_at": "2026-12-01T01:00:05+00:00", "units": {"revenue": "RUB"}},
        {"source": "yandex", "state": "healthy", "snapshot_id": "ya-m", "captured_at": "2026-12-01T01:00:09+00:00"},
    ],
    "raw": {"gsc": [], "ga4": [], "yandex": []},
    "aggregates": {
        "gsc": {}, "ga4": {"sessions": 1200, "users": 900, "conversions": 0, "revenue": 45000.5},
        "yandex": {"shows": 3000, "clicks": 150},
        "ff_score": {"count": 2, "insufficient_count": 1, "delta": 4.5, "history": [
            {"metric_id": "m1", "created_at": "2026-11-05T10:00:00+00:00", "ff_score": 70.0, "eeat_score": 60.0, "formula_version": "ff_score_v2"},
            {"metric_id": "m2", "created_at": "2026-11-25T10:00:00+00:00", "ff_score": 74.5, "eeat_score": None, "formula_version": "ff_score_v2"}]},
    },
    "inputs": {
        "snapshots": {"ledger": {"snapshot_id": "led-m", "captured_at": "2026-12-01T02:00:00+00:00", "source": "management"},
                      "economics": {"snapshot_id": "eco-m", "captured_at": "2026-12-01T02:00:00+00:00", "source": "user_import"}},
        "costs": [{"amount": 10000.25, "currency": "RUB", "incurred_on": "2026-11-03"},
                  {"amount": 5000, "currency": "rub", "incurred_on": "2026-11-20"},
                  {"amount": 700, "currency": "RUB", "incurred_on": "2026-12-02"}],
        "attributed_revenue": {"amount": 45000.5, "currency": "RUB", "method": "ga4_key_events_organic"},
        "operations": [], "approvals": [],
        "journal": [
            {"operation_id": "o2", "state": "verified", "proposed_at": "2026-11-10T09:00:00Z", "verified_at": "2026-11-10T09:05:00Z", "attempts": 1, "actor": "u1", "role": "owner", "target": "post:12"},
            {"operation_id": "o1", "state": "rolled_back", "proposed_at": "2026-11-02T09:00:00Z", "rolled_back_at": "2026-11-03T09:00:00Z", "attempts": 2, "target": "post:7", "error_reason": "=cmd|' /C calc'!A0"},
            {"operation_id": "o0", "state": "verified", "proposed_at": "2026-10-30T09:00:00Z"},
        ],
    },
}


def fresh(data: dict) -> dict:
    return copy.deepcopy(data)
