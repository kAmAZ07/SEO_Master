"""AL-17 на настоящем PostgreSQL: постраничное чтение страниц и доказательств полного аудита.

Нужна переменная TEST_PG_ADMIN_URL. Проверяется то, что без БД не видно: выборка и фильтры идут в SQL,
HTML и ссылки не попадают в ответ, подделанное доказательство не считается подтверждённым.
"""
import asyncio
import copy
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from services.audit_service import main
from services.audit_service.db.models import CrawlResult, PublicAuditResult
from services.audit_service.page_evidence import attach_page_evidence
from tests.integration.test_audit_evidence_postgres import PROJECT_ID, URL, seed_authority
from tests.integration.test_semantic_postgres import ADMIN_URL, TempDatabase

pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_PG_ADMIN_URL is not set")
AUDIT = "audit-pages-1"
HTML = "<html lang='ru'><head><title>T {n}</title><meta name='description' content='D'></head><body><h1>H</h1><p>text {n}</p></body></html>"


def sample_pages(count=7):
    pages = []
    for n in range(count):
        pages.append({"url": f"{URL}/p{n}", "final_url": f"{URL}/p{n}", "status_code": 200, "title": f"T {n}",
                      "h1_count": 1, "html": HTML.format(n=n), "links": [f"{URL}/p{n + 1}"]})
    pages.append({"url": f"{URL}/gone", "final_url": f"{URL}/gone", "status_code": 404, "html": "<html>404</html>"})
    pages.append({"url": f"{URL}/broken", "status_code": None, "error": "timeout"})
    return attach_page_evidence(pages, audit_id=AUDIT, project_id=PROJECT_ID, recorded_at="2026-12-03T10:00:00+00:00")


def run_scenario(monkeypatch, scenario):
    with TempDatabase() as database:
        database.alembic("upgrade", "head")
        seed_authority(database)

        async def go():
            engine = create_async_engine(make_url(database.async_url), hide_parameters=True, pool_size=5)
            try:
                maker = async_sessionmaker(engine, expire_on_commit=False)

                @asynccontextmanager
                async def get_session():
                    async with maker() as session:
                        yield session

                monkeypatch.setattr(main, "get_session", get_session)
                now = datetime.now(timezone.utc)
                async with maker() as session:
                    session.add(CrawlResult(audit_id=AUDIT, project_id=PROJECT_ID, root_url=URL, mode="full",
                                            status="completed", pages=sample_pages(), created_at=now, updated_at=now))
                    session.add(PublicAuditResult(audit_id="public-1", root_url=URL, mode="public", status="completed",
                                                  pages=[{"url": URL, "status_code": 200}], created_at=now, updated_at=now))
                    await session.commit()
                await scenario(maker)
            finally:
                await engine.dispose()

        asyncio.run(go())


def test_lists_light_rows_without_html_or_links(monkeypatch):
    async def scenario(maker):
        result = await main.list_audit_pages(AUDIT, offset=0, limit=50, page_filter="all")
        assert (result["total"], result["pages_total"], result["project_id"]) == (9, 9, PROJECT_ID)
        body = json.dumps(result)
        assert "<html" not in body and "links" not in body and "text 0" not in body
        first = result["items"][0]
        assert first["url"] == f"{URL}/p0" and first["position"] == 1
        assert set(first["evidence"]) == {"evidence_id", "content_hash", "recorded_at", "html_hash", "text_truncated"}
        assert first["evidence"]["recorded_at"] == "2026-12-03T10:00:00+00:00"
        assert result["items"][7]["evidence"] is None and result["items"][8]["evidence"] is None

    run_scenario(monkeypatch, scenario)


def test_pagination_is_stable_and_bounded(monkeypatch):
    async def scenario(maker):
        seen = []
        for offset in (0, 4, 8):
            page = await main.list_audit_pages(AUDIT, offset=offset, limit=4, page_filter="all")
            seen += [item["url"] for item in page["items"]]
        assert seen == [f"{URL}/p{n}" for n in range(7)] + [f"{URL}/gone", f"{URL}/broken"]
        assert (await main.list_audit_pages(AUDIT, offset=100, limit=4, page_filter="all"))["items"] == []

    run_scenario(monkeypatch, scenario)


@pytest.mark.parametrize("flt,expected", [("error", {"gone", "broken"}), ("no_evidence", {"gone", "broken"}),
                                          ("with_evidence", {f"p{n}" for n in range(7)})])
def test_filters(monkeypatch, flt, expected):
    async def scenario(maker):
        result = await main.list_audit_pages(AUDIT, offset=0, limit=50, page_filter=flt)
        assert {item["url"].rsplit("/", 1)[1] for item in result["items"]} == expected
        assert result["total"] == len(expected) and result["pages_total"] == 9

    run_scenario(monkeypatch, scenario)


def test_unknown_public_and_missing_audits_are_404(monkeypatch):
    async def scenario(maker):
        for audit in ("nope", "public-1"):
            with pytest.raises(HTTPException) as caught:
                await main.list_audit_pages(audit, offset=0, limit=10, page_filter="all")
            assert caught.value.status_code == 404 and caught.value.detail == "audit_not_found"
            with pytest.raises(HTTPException) as caught:
                await main.get_page_evidence(audit, url=URL)
            assert caught.value.detail == "audit_not_found"

    run_scenario(monkeypatch, scenario)


def test_evidence_is_returned_verified_and_without_html(monkeypatch):
    async def scenario(maker):
        result = await main.get_page_evidence(AUDIT, url=f"{URL}/p2")
        assert result["verified"] is True and result["project_id"] == PROJECT_ID
        snapshot = result["evidence"]["snapshot"]
        assert snapshot["facts"]["title"] == "T 2" and "text 2" in snapshot["facts"]["text"]
        assert "html" not in json.dumps(result).replace("html_hash", "").replace("jsonld", "")
        for url, detail in ((f"{URL}/gone", "evidence_not_found"), (f"{URL}/unknown", "page_not_found")):
            with pytest.raises(HTTPException) as caught:
                await main.get_page_evidence(AUDIT, url=url)
            assert caught.value.status_code == 404 and caught.value.detail == detail

    run_scenario(monkeypatch, scenario)


def test_tampered_evidence_is_not_verified(monkeypatch):
    async def scenario(maker):
        async with maker() as session:
            row = await session.get(CrawlResult, (PROJECT_ID, AUDIT))
            pages = copy.deepcopy(row.pages)
            pages[0]["page_evidence"]["snapshot"]["facts"]["title"] = "подменено"
            row.pages = pages
            await session.commit()
        assert (await main.get_page_evidence(AUDIT, url=f"{URL}/p0"))["verified"] is False
        assert (await main.get_page_evidence(AUDIT, url=f"{URL}/p1"))["verified"] is True

    run_scenario(monkeypatch, scenario)
