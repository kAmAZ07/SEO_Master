"""AL-17 на настоящем PostgreSQL: список отчётов проекта (services/reporting_service/main.py, `GET /reporting/reports`).

Нужна переменная TEST_PG_ADMIN_URL. Проверяются JSONB-выражения запроса: только отчёты схемы v1, только своего
проекта, новые сверху, лимит; содержимое отчётов в список не попадает.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from services.reporting_service import main
from services.reporting_service.db.models import ReportRow
from tests.integration.test_semantic_postgres import ADMIN_URL, TempDatabase

pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_PG_ADMIN_URL is not set")
BASE = datetime(2026, 11, 20, tzinfo=timezone.utc)


def v1(report_type, mode="connected"):
    return {"schema_version": "report_schema_v1", "report_type": report_type, "data_mode": mode,
            "period": {"start": "2026-11-09", "end": "2026-11-15"}, "secret_payload": "HIDDEN"}


def run_scenario(monkeypatch, rows, scenario):
    with TempDatabase() as database:
        database.alembic("upgrade", "head")

        async def go():
            engine = create_async_engine(make_url(database.async_url), hide_parameters=True)
            try:
                maker = async_sessionmaker(engine, expire_on_commit=False)

                @asynccontextmanager
                async def get_session():
                    async with maker() as session:
                        yield session

                monkeypatch.setattr(main, "get_session", get_session)
                async with maker() as session:
                    for index, (report_id, project, data) in enumerate(rows):
                        session.add(ReportRow(report_id=report_id, project_id=project, root_url="https://e.test/", data=data,
                                              created_at=BASE + timedelta(minutes=index)))
                    await session.commit()
                await scenario()
            finally:
                await engine.dispose()

        asyncio.run(go())


ROWS = [("old", "p1", v1("weekly")), ("legacy", "p1", {"report_type": "weekly", "aggregates": {}}),
        ("new", "p1", v1("monthly", "sample")), ("other", "p2", v1("weekly"))]


def test_list_is_scoped_v1_only_newest_first_and_metadata_only(monkeypatch):
    async def scenario():
        result = await main.list_reports(project_id="p1", limit=50)
        assert [item["report_id"] for item in result["items"]] == ["new", "old"]
        first = result["items"][0]
        assert (first["report_type"], first["data_mode"], first["schema_version"]) == ("monthly", "sample", "report_schema_v1")
        assert first["period"] == {"start": "2026-11-09", "end": "2026-11-15"} and first["created_at"] == BASE + timedelta(minutes=2)
        assert "HIDDEN" not in str(result)
        assert (await main.list_reports(project_id="nobody", limit=50))["items"] == []

    run_scenario(monkeypatch, ROWS, scenario)


def test_list_honours_the_limit(monkeypatch):
    async def scenario():
        assert [i["report_id"] for i in (await main.list_reports(project_id="p1", limit=1))["items"]] == ["new"]

    run_scenario(monkeypatch, ROWS, scenario)
