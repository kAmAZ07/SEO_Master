"""AL-8: устойчивость полного аудита на настоящем PostgreSQL (services/audit_service/recovery.py).

Нужна переменная TEST_PG_ADMIN_URL; каждый тест работает в своей временной БД со схемой из миграций.
Проверяется то, что юнит-тесты на sqlite показать не могут: FOR UPDATE SKIP LOCKED между репликами,
захват строки с токеном, отказ «зомби»-воркеру и ровно одно событие CrawlCompleted в outbox.
"""
import asyncio
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from services.audit_service import main
from services.audit_service.db.models import CrawlResult
from services.audit_service.events.crawl_completed import CrawlOutcome
from services.audit_service.recovery import (
    MAX_RECOVERIES,
    ORPHAN_AFTER_SECONDS,
    sweep_orphaned_full_audits,
)
from tests.integration.test_audit_evidence_postgres import (
    PROJECT_ID,
    URL,
    seed_authority,
)
from tests.integration.test_semantic_postgres import ADMIN_URL, TempDatabase

pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_PG_ADMIN_URL is not set")
STALE = timedelta(seconds=ORPHAN_AFTER_SECONDS + 60)


def run_scenario(monkeypatch, scenario, *, role=False):
    """Выполняет `scenario(maker, database)` на временной БД; `role=True` — под ролью без лишних прав."""
    with TempDatabase() as database:
        database.alembic("upgrade", "head")
        seed_authority(database)
        name = password = None
        if role:
            name, password = "al8_rec_" + uuid4().hex[:10], secrets.token_hex(32)
            database.run(f'CREATE ROLE "{name}" LOGIN PASSWORD :password NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE',
                         password=password)
            database.run(f'GRANT USAGE ON SCHEMA audit_schema, public TO "{name}"; '
                         f'GRANT SELECT, INSERT, UPDATE ON audit_schema.crawl_results TO "{name}"; '
                         f'GRANT SELECT ON audit_schema.projects, audit_schema.domain_authorizations TO "{name}"; '
                         f'GRANT SELECT, INSERT ON public.event_outbox TO "{name}"')
        url = make_url(database.async_url)
        if role:
            url = url.set(username=name, password=password)

        async def go():
            engine = create_async_engine(url, hide_parameters=True, pool_size=10)
            try:
                maker = async_sessionmaker(engine, expire_on_commit=False)

                @asynccontextmanager
                async def get_session():
                    async with maker() as session:
                        yield session

                monkeypatch.setattr(main, "get_session", get_session)
                await scenario(maker, database)
            finally:
                await engine.dispose()

        try:
            asyncio.run(go())
        finally:
            if role:
                database.run(f'DROP OWNED BY "{name}"; DROP ROLE "{name}"')


async def add_running(maker, *, token="dead-worker", attempts=0, age=STALE, audit_id=None):
    audit_id = audit_id or str(uuid4())
    seen = datetime.now(timezone.utc) - age
    async with maker() as session:
        session.add(CrawlResult(audit_id=audit_id, project_id=PROJECT_ID, root_url=URL, mode="full", status="running",
                                options={"run": {"token": token, "attempts": attempts}}, created_at=seen, updated_at=seen))
        await session.commit()
    return audit_id


async def load(maker, audit_id):
    async with maker() as session:
        return (await session.execute(select(CrawlResult).where(CrawlResult.audit_id == audit_id))).scalar_one()


def outcome(audit_id):
    return CrawlOutcome(audit_id=audit_id, project_id=PROJECT_ID, root_url=URL, mode="full",
                        summary={"ok": True}, pages=[], content_text="текст")


def events(database, audit_id):
    return database.scalar("SELECT count(*) FROM public.event_outbox WHERE event_type='CrawlCompleted' AND aggregate_id=:a",
                           a=audit_id)


def test_killed_worker_job_is_rerun_once_without_losing_or_doubling_the_result(monkeypatch):
    async def scenario(maker, database):
        audit_id = await add_running(maker)
        report = await sweep_orphaned_full_audits(main.get_session)
        assert report.requeued == [audit_id] and report.failed == []
        row = await load(maker, audit_id)
        assert row.status == "queued" and row.options["run"] == {"attempts": 1}

        assert await main._claim_queued_audit(audit_id, CrawlResult, "worker-2")
        assert (await load(maker, audit_id)).options["run"]["token"] == "worker-2"
        assert await main._finalize(audit_id, CrawlResult, "completed", {"ok": True}, event=outcome(audit_id),
                                    run_token="worker-2")
        assert (await load(maker, audit_id)).status == "completed"
        assert events(database, audit_id) == 1

    run_scenario(monkeypatch, scenario)


def test_zombie_worker_cannot_finish_or_publish_after_recovery(monkeypatch):
    async def scenario(maker, database):
        audit_id = await add_running(maker, token="zombie")
        await sweep_orphaned_full_audits(main.get_session)
        assert await main._claim_queued_audit(audit_id, CrawlResult, "fresh")

        assert not await main._finalize(audit_id, CrawlResult, "completed", {"from": "zombie"},
                                        event=outcome(audit_id), run_token="zombie")
        row = await load(maker, audit_id)
        assert row.status == "running" and row.summary != {"from": "zombie"}
        assert events(database, audit_id) == 0

        assert await main._finalize(audit_id, CrawlResult, "completed", {"from": "fresh"},
                                    event=outcome(audit_id), run_token="fresh")
        assert not await main._finalize(audit_id, CrawlResult, "completed", {"from": "zombie"},
                                        event=outcome(audit_id), run_token="zombie")
        assert (await load(maker, audit_id)).summary == {"from": "fresh"}
        assert events(database, audit_id) == 1

    run_scenario(monkeypatch, scenario)


def test_replicas_sweeping_at_once_recover_each_job_exactly_once(monkeypatch):
    async def scenario(maker, database):
        ids = [await add_running(maker) for _ in range(12)]
        reports = await asyncio.gather(*(sweep_orphaned_full_audits(main.get_session) for _ in range(6)))
        recovered = [audit_id for report in reports for audit_id in report.requeued]
        assert sorted(recovered) == sorted(ids)
        for audit_id in ids:
            row = await load(maker, audit_id)
            assert row.status == "queued" and row.options["run"] == {"attempts": 1}

    run_scenario(monkeypatch, scenario)


def test_sweep_skips_a_job_whose_worker_is_updating_it_right_now(monkeypatch):
    async def scenario(maker, database):
        audit_id = await add_running(maker)
        async with maker() as holder:
            await holder.execute(select(CrawlResult).where(CrawlResult.audit_id == audit_id).with_for_update())
            report = await asyncio.wait_for(sweep_orphaned_full_audits(main.get_session), timeout=10)
            assert report.requeued == [] and report.failed == []
        assert (await load(maker, audit_id)).status == "running"
        assert (await sweep_orphaned_full_audits(main.get_session)).requeued == [audit_id]

    run_scenario(monkeypatch, scenario)


def test_fresh_heartbeat_and_exact_boundary_are_not_orphaned(monkeypatch):
    async def scenario(maker, database):
        fresh = await add_running(maker, age=timedelta(seconds=5))
        edge = await add_running(maker, age=timedelta(seconds=ORPHAN_AFTER_SECONDS - 2))
        report = await sweep_orphaned_full_audits(main.get_session)
        assert report.requeued == [] and report.failed == []
        assert {(await load(maker, fresh)).status, (await load(maker, edge)).status} == {"running"}

    run_scenario(monkeypatch, scenario)


def test_job_that_keeps_dying_is_failed_with_a_code_and_sends_no_event(monkeypatch):
    async def scenario(maker, database):
        audit_id = await add_running(maker, attempts=MAX_RECOVERIES)
        report = await sweep_orphaned_full_audits(main.get_session)
        assert report.failed == [audit_id] and report.requeued == []
        row = await load(maker, audit_id)
        assert row.status == "failed" and row.summary["error_code"] == "interrupted"
        assert events(database, audit_id) == 0
        assert not await main._claim_queued_audit(audit_id, CrawlResult, "late")
        assert (await sweep_orphaned_full_audits(main.get_session)).failed == []

    run_scenario(monkeypatch, scenario)


def test_recovery_cycle_works_under_a_role_with_only_select_insert_update(monkeypatch):
    async def scenario(maker, database):
        audit_id = await add_running(maker)
        assert (await sweep_orphaned_full_audits(main.get_session)).requeued == [audit_id]
        assert await main._claim_queued_audit(audit_id, CrawlResult, "role-worker")
        assert await main._finalize(audit_id, CrawlResult, "completed", {"ok": True}, event=outcome(audit_id),
                                    run_token="role-worker")
        assert events(database, audit_id) == 1

    run_scenario(monkeypatch, scenario, role=True)
