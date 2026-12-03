"""Сборка отчёта v1 из сохранённых данных: строки, CSV-файлы и манифест. Функции чистые.

Из одних и тех же сохранённых данных и одной версии генератора файлы совпадают по байтам. Время генерации
записано только в манифесте и в содержимое файлов не входит.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import date, datetime
from typing import Any, Mapping

from services.reporting_service.exporters.report_csv import render_table
from services.reporting_service.report_builders import journal, sections
from services.reporting_service.report_builders.rows import (
    Context,
    make_row,
    source_snapshot,
)
from services.reporting_service.schemas import periods
from services.reporting_service.schemas.schema_v1 import (
    CSV_RULES,
    FILE_NAMES,
    FORMULA_VERSIONS,
    GENERATOR_VERSION,
    JOURNAL_COLUMNS,
    REPORT_COLUMN_TYPES,
    REPORT_COLUMNS,
    SCHEMA_VERSION,
    SECTIONS_BY_TYPE,
    SNAPSHOT_INPUTS,
)

MANIFEST_VERSION = "report_manifest_v1"
SAMPLE_NOTICE = "sample_data_not_measured_values"
SUPPORTED_TYPES = tuple(SECTIONS_BY_TYPE)


class ReportSchemaUnsupported(ValueError):
    """Сохранённый отчёт создан до схемы v1 или не содержит нужных полей."""


def is_v1(data: Mapping[str, Any]) -> bool:
    return data.get("schema_version") == SCHEMA_VERSION and data.get("report_type") in SUPPORTED_TYPES


def _context(data: Mapping[str, Any]) -> Context:
    if not is_v1(data):
        raise ReportSchemaUnsupported("report_schema_unsupported")
    period = data["period"]
    sources = {str(s.get("source")): s for s in data.get("sources") or [] if isinstance(s, Mapping)}
    inputs = data.get("inputs") if isinstance(data.get("inputs"), Mapping) else {}
    return Context(data["report_type"], date.fromisoformat(period["start"]), date.fromisoformat(period["end"]),
                   data.get("data_mode", "connected"), sources, inputs.get("snapshots") or {})


def _with_snapshot(ctx: Context, name: str, build: Any, block: object) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Метрики блока входа. Без снимка (id и время) блок не принимается: значения нельзя проверить."""
    snap = ctx.snapshot(name)
    if block is not None and not snap:
        items = build(None)
        return [({**item, "value": None, "reason": "snapshot_missing", "numerator": None, "denominator": None,
                  "coverage": None}, {}) for item in items[:1]]
    return [(item, snap) for item in build(block)]


def _search_rows(ctx: Context, data: Mapping[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any], str]]:
    gsc = ctx.sources.get("gsc") or {}
    aggregate = (data.get("aggregates") or {}).get("gsc") or {}
    snap = source_snapshot(ctx, "gsc")
    out = [(m, snap, "gsc") for m in sections.gsc_property_totals(aggregate, gsc)]
    groups = (data.get("inputs") or {}).get("query_groups")
    records = (data.get("raw") or {}).get("gsc") or []
    out.extend((m, snap, "gsc") for m in sections.search_groups(records, groups, gsc, ctx.start, ctx.end, aggregate.get("impressions")))
    return out


def _metric_rows(ctx: Context, data: Mapping[str, Any]) -> list[dict[str, str]]:
    inputs = data.get("inputs") if isinstance(data.get("inputs"), Mapping) else {}
    aggregates = data.get("aggregates") or {}
    plan: dict[str, list[tuple[dict[str, Any], dict[str, Any], str]]] = {
        "search": _search_rows(ctx, data),
        "core_web_vitals": [(m, s, "") for m, s in _with_snapshot(ctx, "cwv", sections.web_vitals, inputs.get("cwv"))],
        "crawl": [(m, s, "") for m, s in _with_snapshot(ctx, "crawl_errors", sections.crawl_errors, inputs.get("crawl_errors"))],
        "tasks": [(m, s, "") for m, s in _with_snapshot(ctx, "tasks", sections.task_statuses, inputs.get("tasks"))],
        "hitl": _guarded(ctx, "ledger", inputs.get("operations"), "hitl_execution_success",
                         lambda: sections.ledger_metrics(inputs, ctx.start, ctx.end)),
        "score": [(m, _score_snapshot(aggregates.get("ff_score") or {}), "ff_score_history")
                  for m in sections.score_metrics(aggregates.get("ff_score") or {})],
        "traffic": _traffic_rows(ctx, aggregates),
        "economics": _guarded(ctx, "economics", inputs.get("costs") or inputs.get("attributed_revenue"), "cost_efficiency",
                              lambda: sections.economics(inputs, ctx.start, ctx.end)),
        "journal": _guarded(ctx, "ledger", inputs.get("journal"), "journal_entries", lambda: _journal_summary(ctx, inputs)),
    }
    rows: list[dict[str, str]] = []
    for name in SECTIONS_BY_TYPE[ctx.report_type]:
        rows.extend(make_row(ctx, name, item, source=src, snapshot=snap) for item, snap, src in plan[name])
    return rows


def _guarded(ctx: Context, snapshot: str, block: object, metric_name: str, build: Any) -> list[tuple[dict[str, Any], dict[str, Any], str]]:
    """Предоставленный блок без снимка (id и время) не принимается: значения нельзя проверить."""
    snap = ctx.snapshot(snapshot)
    if block is not None and not snap:
        return [(sections.metric(metric_name, None, "count", reason="snapshot_missing"), {}, "")]
    return [(m, snap, "") for m in build()]


def _score_snapshot(history: Mapping[str, Any]) -> dict[str, Any]:
    entries = history.get("history") if isinstance(history.get("history"), list) else []
    latest = entries[-1] if entries else None
    if not isinstance(latest, Mapping) or not latest.get("metric_id") or not latest.get("created_at"):
        return {}
    return {"snapshot_id": latest["metric_id"], "captured_at": latest["created_at"], "source": "ff_score_history"}


def _traffic_rows(ctx: Context, aggregates: Mapping[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any], str]]:
    out: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    for item in sections.traffic(aggregates, ctx.sources):
        name = "yandex" if item["metric"].startswith("yandex") else "ga4"
        out.append((item, source_snapshot(ctx, name), name))
    return out


def _journal_summary(ctx: Context, inputs: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries = inputs.get("journal")
    if not isinstance(entries, list):
        return [sections.metric("journal_entries", None, "count", reason="journal_not_provided")]
    return [sections.metric("journal_entries", len(journal.journal_rows(entries, ctx.data_mode, ctx.start, ctx.end)), "count")]


def render_files(data: Mapping[str, Any]) -> dict[str, bytes]:
    """CSV-файлы отчёта. Журнал создаётся только если он передан; иначе его нет, а не пустой файл."""
    ctx = _context(data)
    files = {FILE_NAMES["report"]: render_table(REPORT_COLUMNS, _metric_rows(ctx, data))}
    entries = (data.get("inputs") or {}).get("journal")
    if isinstance(entries, list) and ctx.snapshot("ledger"):
        files[FILE_NAMES["journal"]] = render_table(JOURNAL_COLUMNS, journal.journal_rows(entries, ctx.data_mode, ctx.start, ctx.end))
    return files


def _snapshots(ctx: Context, data: Mapping[str, Any]) -> list[dict[str, Any]]:
    out = []
    for name in sorted(ctx.sources):
        src = ctx.sources[name]
        out.append({"source": name, "snapshot_id": src.get("snapshot_id"), "captured_at": src.get("captured_at"),
                    "state": src.get("state"), "reason": src.get("reason"), "detail_coverage": src.get("detail_coverage")})
    for name in SNAPSHOT_INPUTS:
        snap = ctx.snapshot(name)
        provided = (data.get("inputs") or {}).get({"ledger": "operations", "economics": "costs"}.get(name, name)) is not None
        out.append({"source": name, "snapshot_id": snap.get("snapshot_id"), "captured_at": snap.get("captured_at"),
                    "state": "provided" if provided and snap else ("snapshot_missing" if provided else "not_provided"),
                    "reason": None if snap or not provided else "snapshot_missing", "detail_coverage": None})
    return out


def _journal_reason(data: Mapping[str, Any]) -> str:
    return "snapshot_missing" if isinstance((data.get("inputs") or {}).get("journal"), list) else "journal_not_provided"


def content_hash(files: Mapping[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(files[name]).digest())
    return digest.hexdigest()


def _data_rows(raw: bytes) -> int:
    """Строки данных без заголовка. Переводы строк внутри ячеек в кавычках строкой не считаются."""
    return max(0, sum(1 for _ in csv.reader(io.StringIO(raw.decode("utf-8"), newline=""))) - 1)


def build_manifest(data: Mapping[str, Any], files: Mapping[str, bytes], *, report_id: str, generated_at: datetime) -> dict[str, Any]:
    ctx = _context(data)
    sample = ctx.data_mode == "sample"
    return {
        "manifest_version": MANIFEST_VERSION, "report_id": report_id, "report_version": 1,
        "schema_version": SCHEMA_VERSION, "generator_version": GENERATOR_VERSION, "formula_versions": dict(FORMULA_VERSIONS),
        "report_type": ctx.report_type, "project_id": data.get("project_id"),
        "period": {"start": ctx.start.isoformat(), "end": ctx.end.isoformat(), "timezone": periods.TIMEZONE,
                   "boundaries": periods.BOUNDARIES},
        "generated_at": generated_at.isoformat(), "data_mode": ctx.data_mode,
        "sample_data_notice": SAMPLE_NOTICE if sample else None,
        "source_snapshots": _snapshots(ctx, data),
        "files": [{"name": name, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
                   "rows": _data_rows(raw)} for name, raw in sorted(files.items())],
        "unavailable_files": [] if "journal.csv" in files else [{"name": "journal.csv", "reason": _journal_reason(data)}],
        "content_hash": content_hash(files), "csv_rules": dict(CSV_RULES),
        "columns": {"report": [{"name": c, "type": REPORT_COLUMN_TYPES[c]} for c in REPORT_COLUMNS], "journal": list(JOURNAL_COLUMNS)},
    }


def verify_manifest(data: Mapping[str, Any], manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Пересобирает файлы из сохранённых данных и сравнивает хеши с манифестом."""
    if manifest.get("generator_version") != GENERATOR_VERSION or manifest.get("schema_version") != SCHEMA_VERSION:
        return {"reproducible": None, "reason": "generator_version_differs"}
    files = render_files(data)
    recorded = {f["name"]: f["sha256"] for f in manifest.get("files", [])}
    actual = {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}
    return {"reproducible": actual == recorded, "reason": None if actual == recorded else "hash_mismatch"}


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
