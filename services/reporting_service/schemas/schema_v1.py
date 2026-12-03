"""Схема отчётов v1 (ТЗ §14.1): порядок и имена колонок, типы, единицы, правила CSV, версии.

Любое изменение колонок, правил CSV или формул требует новой версии схемы. Старые отчёты остаются
в своей версии: версия записана в манифесте и в каждой строке CSV.
"""
from __future__ import annotations

from typing import Final

from services.reporting_service.schemas import periods

SCHEMA_VERSION: Final = "report_schema_v1"
GENERATOR_VERSION: Final = "report_generator_v1"
FORMULA_VERSIONS: Final = {
    "cost_efficiency": "cost_efficiency_v1",
    "roi": "roi_v1",
    "hitl_execution_success": "hitl_execution_success_v1",
    "ctr": "ctr_clicks_over_impressions_v1",
    "position": "position_weighted_by_impressions_v1",
    "cwv_good_share": "cwv_good_share_v1",
}
DATA_MODES: Final = ("connected", "sample")
STATUS_MEASURED: Final = "measured"
STATUS_UNAVAILABLE: Final = "unavailable"

CSV_RULES: Final = {
    "encoding": "utf-8",
    "bom": False,
    "delimiter": ",",
    "quoting": "all",
    "line_terminator": "CRLF",
    "null_representation": "empty_string_with_status_unavailable_and_reason",
    "timezone": periods.TIMEZONE,
    "period_boundaries": periods.BOUNDARIES,
    "formula_like_text": "prefixed_with_apostrophe",
    "number_format": "decimal_point_no_thousands_separator",
}

REPORT_COLUMNS: Final = (
    "schema_version", "report_type", "period_start", "period_end", "data_mode", "section", "metric",
    "dimension", "value", "unit", "status", "reason", "numerator", "denominator", "coverage",
    "formula_version", "source", "source_snapshot_id", "source_captured_at",
)
REPORT_COLUMN_TYPES: Final = {
    "schema_version": "string", "report_type": "string(weekly|monthly)", "period_start": "date(YYYY-MM-DD)",
    "period_end": "date(YYYY-MM-DD)", "data_mode": "string(connected|sample)", "section": "string",
    "metric": "string", "dimension": "string|empty", "value": "decimal|string|empty", "unit": "string",
    "status": "string(measured|unavailable)", "reason": "string|empty", "numerator": "decimal|empty",
    "denominator": "decimal|empty", "coverage": "decimal(0..1)|empty", "formula_version": "string|empty",
    "source": "string|empty", "source_snapshot_id": "string|empty", "source_captured_at": "datetime(ISO 8601 UTC)|empty",
}

JOURNAL_COLUMNS: Final = (
    "schema_version", "data_mode", "operation_id", "task_id", "recommendation_version_id", "actor", "role",
    "approval_id", "target", "before_ref", "after_ref", "idempotency_key", "attempts", "state",
    "proposed_at", "approved_at", "sent_at", "applied_at", "verified_at", "rolled_back_at",
    "rollback_of", "receipt_ref", "verification_status", "error_code", "error_reason",
)
JOURNAL_STATES: Final = (
    "proposed", "approved", "queued", "sent", "applied_unverified", "verifying", "verified",
    "verification_failed", "conflict", "failed", "outcome_unknown", "rolled_back",
)
COMPLETED_STATES: Final = ("verified", "failed", "conflict", "verification_failed")
UNKNOWN_OUTCOME_STATE: Final = "outcome_unknown"
ROLLED_BACK_STATE: Final = "rolled_back"

SECTIONS_BY_TYPE: Final = {
    "weekly": ("search", "core_web_vitals", "crawl", "tasks", "hitl", "journal"),
    "monthly": ("score", "traffic", "economics", "hitl", "journal"),
}
SNAPSHOT_INPUTS: Final = ("cwv", "crawl_errors", "tasks", "ledger", "economics")
FILE_NAMES: Final = {"report": "report.csv", "journal": "journal.csv"}
