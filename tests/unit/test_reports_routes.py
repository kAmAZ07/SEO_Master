"""AL-15: маршруты отчётов API Gateway (services/api_gateway/routes/protected/reports_routes.py, ТЗ §14.1, AC-11).

Проверяется передача в reporting-сервис и права: reporting получает `project_id` только из проекта, который разрешил
доступ пользователю, а не из пути запроса. Сам reporting-сервис подменён.
"""
import os

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://user:password@localhost:5432/test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests-only-0123456789")
os.environ.setdefault("INTERNAL_API_KEY", "test-internal-key-0123456789")

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from config.database_config import get_db  # noqa: E402
from services.api_gateway.auth import get_current_user  # noqa: E402
from services.api_gateway.main import app  # noqa: E402
from services.api_gateway.routes.protected import reports_routes as routes  # noqa: E402
from shared.projects.roles import Permission  # noqa: E402

OWNED = SimpleNamespace(id="proj-owned", url="https://owned.test/")


@pytest.fixture()
def client(monkeypatch):
    seen = SimpleNamespace(owned=[], proxied=[])

    def owned(project_id, user, db, *, permission=Permission.READ, **_):
        seen.owned.append((project_id, permission))
        if project_id != "alias-of-owned":
            raise HTTPException(status_code=404, detail="Project not found")
        return OWNED

    async def proxy(service_url, method, path, *, params=None, payload=None, timeout=15.0):
        seen.proxied.append((method, path, params, payload))
        if "/export/csv/" in path:
            return SimpleNamespace(content=b'"a"\r\n', headers={"content-disposition": 'attachment; filename="r.csv"', "x-report-data-mode": "sample",
                                                                  "x-content-sha256": "abc", "set-cookie": "leak=1"})
        return SimpleNamespace(json=lambda: {"ok": True, "path": path})

    monkeypatch.setattr(routes, "_get_owned_project", owned)
    monkeypatch.setattr(routes, "_proxy_service", proxy)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="user-1")
    app.dependency_overrides[get_db] = lambda: object()
    yield TestClient(app), seen
    app.dependency_overrides.clear()


def test_create_forwards_only_the_owned_project_and_requires_manage(client):
    api, seen = client
    body = {"reportType": "weekly", "periodStart": "2026-11-09", "periodEnd": "2026-11-15", "dataMode": "sample",
            "inputs": {"cwv": {"good": 1, "needs_improvement": 0, "poor": 0}}, "sampleData": {"gsc": {"aggregate": {}}}}
    response = api.post("/api/projects/alias-of-owned/reports", json=body)
    assert response.status_code == 200
    assert seen.owned == [("alias-of-owned", Permission.MANAGE)]
    (method, path, _, payload), = seen.proxied
    assert (method, path) == ("POST", "/reporting/reports")
    assert payload == {"project_id": "proj-owned", "root_url": "https://owned.test/", "report_type": "weekly", "data_mode": "sample",
                       "period_start": "2026-11-09", "period_end": "2026-11-15", "inputs": body["inputs"], "sample_data": body["sampleData"]}


def test_create_with_defaults_sends_no_optional_fields(client):
    api, seen = client
    api.post("/api/projects/alias-of-owned/reports", json={"reportType": "monthly"})
    assert seen.proxied[0][3] == {"project_id": "proj-owned", "root_url": "https://owned.test/", "report_type": "monthly", "data_mode": "connected"}


@pytest.mark.parametrize("body", [
    {"reportType": "raw"}, {"reportType": "changelog"}, {}, {"reportType": "weekly", "dataMode": "demo"},
    {"reportType": "weekly", "project_id": "other"}, {"reportType": "weekly", "periodStart": "не дата"},
])
def test_create_rejects_unsupported_types_and_extra_fields(client, body):
    api, seen = client
    assert api.post("/api/projects/alias-of-owned/reports", json=body).status_code == 422
    assert seen.proxied == []


@pytest.mark.parametrize("method, suffix", [("post", ""), ("get", ""), ("get", "/r-1/manifest"), ("get", "/r-1/csv"), ("get", "/r-1/rows")])
def test_foreign_or_unknown_project_gets_404_and_reporting_is_not_called(client, method, suffix):
    api, seen = client
    kwargs = {"json": {"reportType": "weekly"}} if method == "post" else {}
    response = getattr(api, method)(f"/api/projects/someone-elses/reports{suffix}", **kwargs)
    assert response.status_code == 404 and seen.proxied == []


def test_manifest_and_csv_use_the_owned_project_id_and_read_permission(client):
    api, seen = client
    api.get("/api/projects/alias-of-owned/reports/r-1/manifest")
    response = api.get("/api/projects/alias-of-owned/reports/r-1/csv", params={"slice": "journal"})
    assert [p for _, p in seen.owned] == [Permission.READ, Permission.READ]
    assert seen.proxied[0][:3] == ("GET", "/reporting/reports/r-1/manifest", {"project_id": "proj-owned"})
    assert seen.proxied[1][:3] == ("GET", "/reporting/export/csv/r-1", {"project_id": "proj-owned", "slice": "journal"})
    assert response.content == b'"a"\r\n' and response.headers["content-type"] == "text/csv; charset=utf-8"


def test_only_report_headers_are_passed_to_the_browser(client):
    api, _ = client
    response = api.get("/api/projects/alias-of-owned/reports/r-1/csv")
    assert response.headers["x-report-data-mode"] == "sample" and response.headers["x-content-sha256"] == "abc"
    assert response.headers["content-disposition"] == 'attachment; filename="r.csv"' and "set-cookie" not in response.headers


@pytest.mark.parametrize("slice_name", ["aggregates", "raw_data", "../x", ""])
def test_only_report_and_journal_slices_are_exposed(client, slice_name):
    api, seen = client
    assert api.get("/api/projects/alias-of-owned/reports/r-1/csv", params={"slice": slice_name}).status_code == 422
    assert seen.proxied == []


def test_list_and_rows_use_the_owned_project_id_and_read_permission(client):
    api, seen = client
    assert api.get("/api/projects/alias-of-owned/reports", params={"limit": 20}).status_code == 200
    assert api.get("/api/projects/alias-of-owned/reports/r-1/rows", params={"slice": "journal"}).status_code == 200
    assert [p for _, p in seen.owned] == [Permission.READ, Permission.READ]
    assert seen.proxied[0][:3] == ("GET", "/reporting/reports", {"project_id": "proj-owned", "limit": 20})
    assert seen.proxied[1][:3] == ("GET", "/reporting/reports/r-1/rows", {"project_id": "proj-owned", "slice": "journal"})


@pytest.mark.parametrize("url, params", [
    ("/api/projects/alias-of-owned/reports", {"limit": 0}), ("/api/projects/alias-of-owned/reports", {"limit": 101}),
    ("/api/projects/alias-of-owned/reports/r-1/rows", {"slice": "aggregates"}), ("/api/projects/alias-of-owned/reports/r-1/rows", {"slice": "../x"}),
])
def test_list_and_rows_validate_parameters_before_any_call(client, url, params):
    api, seen = client
    assert api.get(url, params=params).status_code == 422
    assert seen.proxied == []
