"""AL-17: маршруты страниц и доказательств полного аудита в API Gateway (routes/protected/audit_routes.py, ТЗ §14.4).

Audit-сервис подменён. Проверяются права (чужой и несуществующий аудит неотличимы), передача только допустимых
параметров и то, что сырой HTML, ссылки и снимок доказательства не попадают в статус аудита.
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
from services.api_gateway.routes.protected import audit_routes as routes  # noqa: E402

PAGE = {"url": "https://a.test/p", "final_url": "https://a.test/p", "status_code": 200, "title": "T", "description": "D", "h1": "H",
        "error": None, "html": "<html>SECRET-HTML</html>", "links": ["https://a.test/x"],
        "page_evidence": {"evidence_id": "e", "content_hash": "h", "snapshot": {"facts": {"text": "SECRET-TEXT"}}}}


@pytest.fixture()
def client(monkeypatch):
    seen = SimpleNamespace(owned=[], proxied=[])

    def owned(project_id, user, db, **kw):
        seen.owned.append((project_id, kw.get("not_found_detail")))
        if project_id != "proj-owned":
            raise HTTPException(status_code=404, detail=kw.get("not_found_detail", "Project not found"))
        return SimpleNamespace(id="proj-owned")

    async def proxy(service_url, method, path, *, params=None, payload=None, timeout=15.0):
        seen.proxied.append((method, path, params))
        audit = path.split("/")[2]
        if audit == "missing":
            raise HTTPException(status_code=404, detail="audit_not_found")
        project = "proj-foreign" if audit == "foreign" else "proj-owned"
        if path.endswith("/pages"):
            return SimpleNamespace(json=lambda: {"project_id": project, "items": [], "total": 0})
        if path.endswith("/evidence"):
            if params["url"].endswith("/nope"):
                raise HTTPException(status_code=404, detail="evidence_not_found")
            return SimpleNamespace(json=lambda: {"project_id": project, "verified": True, "evidence": {}})
        return SimpleNamespace(json=lambda: {"audit_id": audit, "project_id": project, "status": "completed", "pages": [PAGE], "findings": [], "summary": {}})

    monkeypatch.setattr(routes, "_get_owned_project", owned)
    monkeypatch.setattr(routes, "_proxy_service", proxy)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="user-1")
    app.dependency_overrides[get_db] = lambda: object()
    yield TestClient(app), seen
    app.dependency_overrides.clear()


def test_status_pages_carry_no_html_links_or_evidence(client):
    api, _ = client
    body = api.get("/api/audit/status/own-1").json()
    page, = body["results"]["pages"]
    assert page == {"url": "https://a.test/p", "final_url": "https://a.test/p", "status_code": 200, "title": "T", "description": "D", "h1": "H", "error": None}
    for secret in ("SECRET-HTML", "SECRET-TEXT", "page_evidence", "links"):
        assert secret not in str(body)


def test_pages_forward_only_validated_paging(client):
    api, seen = client
    assert api.get("/api/audit/own-1/pages?offset=10&limit=20&filter=error").status_code == 200
    assert seen.proxied == [("GET", "/audit/own-1/pages", {"offset": 10, "limit": 20, "filter": "error"})]
    assert seen.owned == [("proj-owned", "audit_not_found")]


@pytest.mark.parametrize("query", ["limit=101", "limit=0", "offset=-1", "filter=all;drop", "offset=abc"])
def test_pages_reject_bad_paging_before_any_service_call(client, query):
    api, seen = client
    assert api.get(f"/api/audit/own-1/pages?{query}").status_code == 422
    assert seen.proxied == []


@pytest.mark.parametrize("path", ["/api/audit/foreign/pages", "/api/audit/missing/pages",
                                  "/api/audit/foreign/evidence?url=https://a.test/p", "/api/audit/missing/evidence?url=https://a.test/p"])
def test_foreign_and_missing_audits_look_the_same(client, path):
    api, _ = client
    response = api.get(path)
    assert response.status_code == 404 and response.json()["error"]["message"] == "audit_not_found"


def test_evidence_is_authorised_before_the_page_is_looked_up(client):
    api, seen = client
    response = api.get("/api/audit/foreign/evidence?url=https://a.test/nope")
    # чужой аудит не должен различать «страницы нет» и «аудита нет»
    assert response.json()["error"]["message"] == "audit_not_found"
    assert [p[1] for p in seen.proxied] == ["/audit/foreign/pages"]
    own = api.get("/api/audit/own-1/evidence?url=https://a.test/nope")
    assert own.status_code == 404 and own.json()["error"]["message"] == "evidence_not_found"
    assert api.get("/api/audit/own-1/evidence?url=https://a.test/p").json()["verified"] is True


def test_evidence_requires_a_url(client):
    api, seen = client
    assert api.get("/api/audit/own-1/evidence").status_code == 422
    assert api.get("/api/audit/own-1/evidence?url=").status_code == 422
    assert seen.proxied == []
