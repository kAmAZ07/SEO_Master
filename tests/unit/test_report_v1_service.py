"""AL-15: сборка отчётов v1 в reporting_service: коннекторы → сохранение → CSV и манифест, API и проверка прав (ТЗ §14.1, AC-11).

Провайдеры подменены на уровне клиента Google (как в test_source_connectors.py), база заменена записью в список.
Файл исполняется в профиле services/reporting_service.
"""
import asyncio
import hashlib
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from services.reporting_service import main
from services.reporting_service.connectors import common, ga4_connector, gsc_connector
from services.reporting_service.db.models import MetricsHistoryRow, ReportRow
from services.reporting_service.report_builders import builder, compose
from services.reporting_service.schemas.report import ReportGenerationRequest
from tests.fixtures.reports_v1 import MONTH, WEEK, fresh

AS_OF = date(2026, 11, 18)
SNAP = {"snapshot_id": "s", "captured_at": "2026-11-16T02:00:00+00:00", "source": "t"}


class FakeSession:
    def __init__(self):
        self.added = []
        self.commit = AsyncMock()
        self.refresh = AsyncMock()

    def add(self, row):
        self.added.append(row)


@pytest.fixture(autouse=True)
def silent_health(monkeypatch):
    monkeypatch.setattr(common, "health_sink", lambda *_: None)


@pytest.fixture()
def storage(monkeypatch):
    calls = SimpleNamespace(persist=[], history=0, changelog=0)

    async def persist(*args):
        calls.persist.append(args)

    async def history(*_):
        calls.history += 1
        return {"count": 1, "insufficient_count": 0, "delta": None, "history": [
            {"metric_id": "m9", "created_at": "2026-11-12T00:00:00+00:00", "ff_score": 71.0, "eeat_score": 55.0, "formula_version": "ff_score_v2"}]}

    async def changelog(*_):
        calls.changelog += 1
        return {"summary": {"changes_count": 1, "applied_count": 1, "avg_impact_score": None}, "events": []}

    monkeypatch.setattr(builder, "_persist_raw_rows", persist)
    monkeypatch.setattr(builder, "_load_ffscore_history", history)
    monkeypatch.setattr(builder, "_load_changelog", changelog)
    return calls


def google_providers(monkeypatch, gsc_rows=None, total_impressions=4000):
    """Настоящие fetch_gsc_rows и fetch_ga4_rows над подменённым клиентом Google."""
    monkeypatch.setattr(gsc_connector, "_resolve_property_url", Mock(return_value=({}, "https://e.test/")))
    monkeypatch.setattr(gsc_connector, "_load_credentials", Mock(return_value=object()))
    rows = gsc_rows if gsc_rows is not None else [
        {"keys": ["2026-11-09", "купить окна", "/a"], "clicks": 10, "impressions": 100, "position": 3.0},
        {"keys": ["2026-11-10", "купить окна", "/b"], "clicks": 5, "impressions": 300, "position": 5.0},
        {"keys": ["2026-11-12", "как выбрать окна", "/c"], "clicks": 1, "impressions": 200, "position": 10.0},
    ]

    def gsc_query(*, siteUrl, body):
        if "dimensions" in body:
            return Mock(execute=lambda: {"rows": rows})
        return Mock(execute=lambda: {"rows": [{"clicks": 120, "impressions": total_impressions, "ctr": 0.03, "position": 7.5}]})

    gsc = Mock()
    gsc.searchanalytics.return_value.query.side_effect = gsc_query
    monkeypatch.setattr(gsc_connector, "build", Mock(return_value=gsc))
    monkeypatch.setattr(ga4_connector, "_load_integration", Mock(return_value={"property_id": "123"}))
    monkeypatch.setattr(ga4_connector, "_load_credentials", Mock(return_value=object()))
    ga4 = Mock()
    ga4.properties.return_value.runReport.side_effect = lambda **kw: Mock(execute=lambda: {
        "rows": [{"metricValues": [{"value": str(v)} for v in (100, 70, 300, 42.5, 0.4, 5, 1234.5)]}],
        "metadata": {"currencyCode": "RUB", "timeZone": "Europe/Moscow"}})
    monkeypatch.setattr(ga4_connector, "build", Mock(return_value=ga4))
    monkeypatch.setattr(ga4_connector, "_records", Mock(return_value=[]))


def request(**extra):
    return ReportGenerationRequest(project_id="p1", root_url="https://e.test/", report_type="weekly", as_of=AS_OF,
                                   include_sources=["gsc", "ga4"], **extra)


def build(req, session=None):
    session = session or FakeSession()
    return asyncio.run(builder.build_report(session, req)), session


def csv_rows(report, name="report.csv"):
    import csv
    import io
    return list(csv.DictReader(io.StringIO(compose.render_files(report.data)[name].decode("utf-8"), newline="")))


# ---------------------------------------------------------------- connected: контракт источников

def test_connected_weekly_report_is_built_from_provider_responses(monkeypatch, storage):
    google_providers(monkeypatch)
    groups = [{"name": "commercial", "terms": ["купить"]}, {"name": "informational", "terms": ["как"]}]
    report, session = build(request(inputs={"query_groups": groups}))
    assert report.data["schema_version"] == "report_schema_v1" and report.data["period"] == {"start": "2026-11-09", "end": "2026-11-15"}
    rows = {(r["metric"], r["dimension"]): r for r in csv_rows(report)}
    assert rows[("gsc_clicks", "property_total")]["value"] == "120" and rows[("gsc_position", "property_total")]["value"] == "7.5"
    assert rows[("query_group_position", "commercial")]["value"] == "4.5"
    assert rows[("query_group_clicks", "commercial")]["coverage"] == "0.15"
    assert rows[("gsc_clicks", "property_total")]["source_captured_at"] == report.data["sources"][0]["captured_at"] != ""
    assert rows[("gsc_clicks", "property_total")]["source_snapshot_id"] == report.data["sources"][0]["snapshot_id"]
    assert len(storage.persist) == 1 and storage.persist[0][2] == date(2026, 11, 15)
    assert sum(isinstance(r, MetricsHistoryRow) for r in session.added) == 1 and sum(isinstance(r, ReportRow) for r in session.added) == 1


def test_requested_but_unconfigured_source_stays_unavailable_not_zero(monkeypatch, storage):
    google_providers(monkeypatch)
    monkeypatch.setattr(ga4_connector, "_load_integration", Mock(return_value={"property_id": ""}))
    not_configured = common.to_result(common.Outcome("yandex", "not_configured", {"shows": None, "clicks": None}, {}, "yandex_not_configured"))
    monkeypatch.setattr(builder, "fetch_yandex_rows", Mock(return_value=not_configured))
    report, _ = build(ReportGenerationRequest(project_id="p1", root_url="https://e.test/", report_type="monthly", as_of=AS_OF,
                                              include_sources=["gsc", "ga4", "yandex"]))
    rows = {r["metric"]: r for r in csv_rows(report)}
    for name in ("ga4_sessions_all_channels", "ga4_users_all_channels", "ga4_revenue_all_channels", "yandex_shows"):
        assert (rows[name]["value"], rows[name]["status"]) == ("", "unavailable") and rows[name]["reason"]
    assert rows["ga4_sessions_all_channels"]["reason"] == "ga4_property_id_missing"
    assert rows["yandex_shows"]["reason"] == "yandex_not_configured"


def test_each_run_gets_its_own_report_id_and_a_reproducible_manifest(monkeypatch, storage):
    google_providers(monkeypatch)
    first, _ = build(request())
    second, _ = build(request())
    assert first.report_id != second.report_id
    for report in (first, second):
        assert report.data["manifest"]["report_id"] == report.report_id
        assert compose.verify_manifest(report.data, report.data["manifest"]) == {"reproducible": True, "reason": None}


def test_stored_report_is_regenerated_byte_for_byte_from_its_own_data(monkeypatch, storage):
    google_providers(monkeypatch)
    report, _ = build(request(inputs={"snapshots": {"cwv": SNAP}, "cwv": {"good": 3, "needs_improvement": 1, "poor": 0}}))
    stored = {name: hashlib.sha256(raw).hexdigest() for name, raw in compose.render_files(report.data).items()}
    assert stored == {f["name"]: f["sha256"] for f in report.data["manifest"]["files"]}
    assert report.data["manifest"]["generated_at"] and "generated_at" not in report.data["manifest"]["files"][0]


def test_gsc_detail_rows_are_limited_so_group_coverage_is_below_one(monkeypatch, storage):
    google_providers(monkeypatch, total_impressions=1_000_000)
    report, _ = build(request(inputs={"query_groups": [{"name": "g", "terms": ["купить"]}]}))
    coverage = next(r for r in csv_rows(report) if r["metric"] == "query_group_clicks" and r["dimension"] == "g")["coverage"]
    assert coverage == "0.0006"  # 600 показов в строках запросов из 1 000 000 по свойству


def test_ff_score_provenance_and_legacy_changelog_flag_are_stored(monkeypatch, storage):
    google_providers(monkeypatch)
    report, _ = build(ReportGenerationRequest(project_id="p1", root_url="https://e.test/", report_type="monthly", as_of=AS_OF,
                                              include_sources=["gsc"]))
    row = next(r for r in csv_rows(report) if r["metric"] == "ff_score_latest")
    assert (row["value"], row["source_snapshot_id"], row["formula_version"]) == ("71", "m9", "ff_score_v2")
    summary = report.data["changelog"]["summary"]
    assert summary["authoritative"] is False and summary["note"] == "legacy_applied_flag_is_not_verification"


def test_legacy_report_types_keep_the_old_path_and_shape(monkeypatch, storage):
    google_providers(monkeypatch)
    report, _ = build(ReportGenerationRequest(project_id="p1", root_url="https://e.test/", report_type="raw", period_end=date(2026, 11, 10)))
    assert "schema_version" not in report.data and "manifest" not in report.data
    assert set(report.data) >= {"raw", "aggregates", "changelog", "report_snapshot", "sources"}


# ---------------------------------------------------------------- sample

def test_sample_mode_never_calls_providers_or_pollutes_storage(monkeypatch, storage):
    for module in (gsc_connector, ga4_connector):
        monkeypatch.setattr(module, "build", Mock(side_effect=AssertionError("provider called in sample mode")))
    sample = {"gsc": {"aggregate": {"clicks": 5, "impressions": 50, "ctr": 0.1, "avg_position": 4.0}, "records": []},
              "ga4": {"aggregate": {"sessions": 9, "users": 8, "conversions": 1, "revenue": 10.0}}}
    report, session = build(request(data_mode="sample", sample_data=sample))
    assert storage.persist == [] and storage.history == 0 and storage.changelog == 0
    assert not any(isinstance(r, MetricsHistoryRow) for r in session.added)
    assert {r["data_mode"] for r in csv_rows(report)} == {"sample"}
    manifest = report.data["manifest"]
    assert manifest["data_mode"] == "sample" and manifest["sample_data_notice"] == "sample_data_not_measured_values"
    assert report.data["sources"][2]["reason"] == "not_provided_in_sample"
    assert next(r for r in csv_rows(report) if r["metric"] == "gsc_clicks")["value"] == "5"


def test_sample_mode_does_not_invent_values_for_sources_it_was_not_given():
    report, _ = build(request(data_mode="sample"))
    row = next(r for r in csv_rows(report) if r["metric"] == "gsc_clicks")
    assert (row["value"], row["status"]) == ("", "unavailable")


def test_sample_data_requires_sample_mode():
    with pytest.raises(ValidationError, match="sample_data_requires_sample_mode"):
        request(sample_data={"gsc": {"aggregate": {}}})


# ---------------------------------------------------------------- запрос

@pytest.mark.parametrize("inputs", [
    {"costs": [{"amount": -1, "currency": "RUB", "incurred_on": "2026-11-10"}]},
    {"costs": [{"amount": float("nan"), "currency": "RUB", "incurred_on": "2026-11-10"}]},
    {"costs": [{"amount": 1, "currency": "RUBL", "incurred_on": "2026-11-10"}]},
    {"attributed_revenue": {"amount": 1, "currency": "RUB", "method": ""}},
    {"cwv": {"good": -1, "needs_improvement": 0, "poor": 0}},
    {"query_groups": [{"name": "g", "terms": [" "]}]},
    {"query_groups": [{"name": "", "terms": ["a"]}]},
    {"snapshots": {"unknown_block": {"snapshot_id": "a", "captured_at": "2026-11-16T00:00:00Z", "source": "x"}}},
    {"snapshots": {"cwv": {"snapshot_id": "", "captured_at": "2026-11-16T00:00:00Z", "source": "x"}}},
    {"unexpected": 1},
    {"operations": [{"operation_id": "a", "state": "x"}]},
    {"approvals": [{"approval_id": "a", "decision": "maybe", "requested_at": "2026-11-16T00:00:00Z"}]},
    {"crawl_errors": {"pages_crawled": 1, "by_class": {}}},
])
def test_invalid_inputs_are_rejected_at_the_boundary(inputs):
    with pytest.raises(ValidationError):
        request(inputs=inputs)


def test_input_lists_are_bounded():
    ops = [{"operation_id": str(i), "state": "verified", "created_at": "2026-11-10T00:00:00Z"} for i in range(5001)]
    with pytest.raises(ValidationError):
        request(inputs={"operations": ops})


@pytest.mark.parametrize("start, end, error", [
    (date(2026, 11, 10), date(2026, 11, 16), "period_not_aligned_weekly"),
    (date(2026, 11, 30), date(2026, 12, 6), "period_not_complete"),
])
def test_misaligned_period_is_refused_before_any_source_is_read(monkeypatch, storage, start, end, error):
    monkeypatch.setattr(builder, "_fetch_source_results", AsyncMock(side_effect=AssertionError("sources read")))
    with pytest.raises(ValueError, match=error):
        build(request(period_start=start, period_end=end))
    assert storage.persist == []


# ---------------------------------------------------------------- API и права

def make_row(report_id, project_id, data):
    return SimpleNamespace(report_id=report_id, project_id=project_id, root_url="https://e.test/", created_at=datetime(2026, 11, 16, tzinfo=timezone.utc), data=data)


@pytest.fixture()
def api(monkeypatch):
    data = fresh(MONTH)
    data["manifest"] = compose.build_manifest(data, compose.render_files(data), report_id="monthly-1", generated_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    sample = fresh(WEEK)
    sample["data_mode"] = "sample"
    legacy = {"report_type": "weekly", "aggregates": {"x": 1}, "raw": {}, "report_snapshot": {"a": 1}}
    store = {"monthly-1": make_row("monthly-1", "p1", data), "legacy-1": make_row("legacy-1", "p1", legacy),
             "sample-1": make_row("sample-1", "p1", sample), "weekly-1": make_row("weekly-1", "p1", fresh(WEEK))}

    @asynccontextmanager
    async def session():
        async def execute(stmt):
            wanted = next(iter(stmt.compile().params.values()))
            return Mock(scalar_one_or_none=Mock(return_value=store.get(wanted)))

        yield Mock(execute=execute)

    monkeypatch.setattr(main, "get_session", session)
    return TestClient(main.app)


def get_csv(api, report_id, project="p1", **params):
    return api.get(f"/reporting/export/csv/{report_id}", params={"project_id": project, **params})


def test_download_returns_the_generated_csv_with_hash_and_mode_headers(api):
    response = get_csv(api, "monthly-1", slice="report")
    assert response.status_code == 200 and response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.content == compose.render_files(MONTH)["report.csv"]
    assert response.headers["x-content-sha256"] == hashlib.sha256(response.content).hexdigest()
    assert (response.headers["x-report-data-mode"], response.headers["x-report-schema-version"]) == ("connected", "report_schema_v1")
    assert response.headers["content-disposition"] == 'attachment; filename="monthly-1-report.csv"'


def test_journal_download_and_missing_journal(api):
    assert get_csv(api, "monthly-1", slice="journal").content == compose.render_files(MONTH)["journal.csv"]
    missing = get_csv(api, "weekly-1", slice="journal")
    assert missing.status_code == 404 and missing.json()["detail"] == "journal_not_provided"


def test_sample_download_is_marked_in_header_and_file_name(api):
    response = get_csv(api, "sample-1", slice="report")
    assert response.headers["x-report-data-mode"] == "sample"
    assert response.headers["content-disposition"] == 'attachment; filename="sample-1-report-sample.csv"'
    assert b'"sample"' in response.content


@pytest.mark.parametrize("url", [
    "/reporting/export/csv/monthly-1", "/reporting/reports/monthly-1", "/reporting/reports/monthly-1/manifest",
])
def test_other_projects_report_is_indistinguishable_from_a_missing_one(api, url):
    foreign = api.get(url, params={"project_id": "p2"})
    missing = api.get(url.replace("monthly-1", "no-such"), params={"project_id": "p2"})
    assert (foreign.status_code, foreign.json()) == (404, {"detail": "report_not_found"}) == (missing.status_code, missing.json())
    assert api.get(url).status_code == 422


def test_foreign_project_gets_no_bytes_for_any_slice(api):
    for slice_name in ("report", "journal", "aggregates", "raw_data", "changelog", "report_snapshot"):
        assert get_csv(api, "monthly-1", project="p2", slice=slice_name).status_code == 404


def test_manifest_endpoint_returns_manifest_and_reproducibility_check(api):
    body = api.get("/reporting/reports/monthly-1/manifest", params={"project_id": "p1"}).json()
    assert body["report_id"] == "monthly-1" and body["verification"] == {"reproducible": True, "reason": None}
    assert body["content_hash"] == compose.content_hash(compose.render_files(MONTH))


def test_manifest_and_v1_slices_are_refused_for_reports_made_before_schema_v1(api):
    assert api.get("/reporting/reports/legacy-1/manifest", params={"project_id": "p1"}).status_code == 409
    response = get_csv(api, "legacy-1", slice="report")
    assert response.status_code == 409 and response.json()["detail"] == "report_schema_unsupported"
    legacy = get_csv(api, "legacy-1", slice="aggregates")
    assert legacy.status_code == 200 and "X-Content-SHA256" not in legacy.headers and legacy.headers["x-report-data-mode"] == "legacy"


def test_default_slice_stays_the_old_snapshot_and_unknown_slice_is_rejected(api):
    assert get_csv(api, "legacy-1").status_code == 200
    assert get_csv(api, "monthly-1", slice="../etc/passwd").status_code == 422


def test_report_json_requires_the_project_too(api):
    body = api.get("/reporting/reports/monthly-1", params={"project_id": "p1"}).json()
    assert body["project_id"] == "p1" and body["data"]["schema_version"] == "report_schema_v1"


def test_metrics_endpoint_no_longer_returns_zero_for_missing_cost():
    from services.reporting_service.metrics.roi_calculator import calculate_roi_metrics

    missing = calculate_roi_metrics(cost=None, revenue=10.0, hitl_actions=0, automated_actions=0)
    assert missing["cost_efficiency"] is None and missing["roi_percent"] is None and missing["unavailable_reason"] == "recorded_cost_missing"
    assert missing["automation_share_percent"] is None and "hitl_efficiency_percent" not in missing
    zero = calculate_roi_metrics(cost=0.0, revenue=10.0, hitl_actions=1, automated_actions=1)
    assert zero["cost_efficiency"] is None and zero["unavailable_reason"] == "recorded_cost_zero"
    assert calculate_roi_metrics(cost=-1.0, revenue=1.0, hitl_actions=0, automated_actions=0)["unavailable_reason"] == "recorded_cost_invalid"
    assert calculate_roi_metrics(cost=10.0, revenue=None, hitl_actions=0, automated_actions=0)["unavailable_reason"] == "revenue_missing"
    ok = calculate_roi_metrics(cost=100.0, revenue=0.0, hitl_actions=3, automated_actions=1, currency="RUB")
    assert (ok["cost_efficiency"], ok["roi_percent"], ok["automation_share_percent"]) == (0.0, -100.0, 25.0)


# ---------------------------------------------------------------- строки отчёта (AL-17)

def get_rows(api, report_id, project="p1", **params):
    return api.get(f"/reporting/reports/{report_id}/rows", params={"project_id": project, **params})


def test_rows_are_the_same_table_as_the_downloadable_csv(api):
    import csv
    import io

    body = get_rows(api, "monthly-1").json()
    expected = list(csv.reader(io.StringIO(compose.render_files(MONTH)["report.csv"].decode(), newline="")))
    assert body["columns"] == expected[0] and body["rows"] == expected[1:] and body["row_count"] == len(expected) - 1
    assert body["truncated"] is False and body["slice"] == "report"
    assert "metric" in body["columns"] and "status" in body["columns"] and "reason" in body["columns"]


def test_journal_rows_and_missing_journal(api):
    assert get_rows(api, "monthly-1", slice="journal").json()["slice"] == "journal"
    missing = get_rows(api, "weekly-1", slice="journal")
    assert missing.status_code == 404 and missing.json()["detail"] == "journal_not_provided"


def test_rows_are_capped_and_say_so(api, monkeypatch):
    monkeypatch.setattr(main, "MAX_ROWS", 3)
    body = get_rows(api, "monthly-1").json()
    assert len(body["rows"]) == 3 and body["truncated"] is True and body["row_count"] > 3


def test_rows_refuse_foreign_missing_legacy_and_unsupported_slices(api):
    foreign, missing = get_rows(api, "monthly-1", project="p2"), get_rows(api, "no-such", project="p2")
    assert (foreign.status_code, foreign.json()) == (404, {"detail": "report_not_found"}) == (missing.status_code, missing.json())
    assert get_rows(api, "legacy-1").status_code == 409
    for slice_name in ("aggregates", "raw_data", "changelog", "report_snapshot"):
        assert get_rows(api, "monthly-1", slice=slice_name).status_code == 422
    assert api.get("/reporting/reports/monthly-1/rows").status_code == 422


def test_sample_rows_keep_the_sample_marker(api):
    body = get_rows(api, "sample-1").json()
    column = body["columns"].index("data_mode")
    assert {row[column] for row in body["rows"]} == {"sample"}
