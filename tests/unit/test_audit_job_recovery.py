"""AL-8: восстановление полных аудитов, токен запуска, дедлайн, идемпотентный TaskCreated (services/audit_service).

БД заменена sqlite (aiosqlite), как в test_public_audit_lifecycle.py. Проверки, которым нужен настоящий
PostgreSQL (блокировки, две реплики, роль без права менять авторизацию), лежат в
tests/integration/test_audit_job_recovery_postgres.py.
"""
import asyncio
import os
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from hashlib import md5

import pytest

pytest.importorskip("aiosqlite")
pytest.importorskip("sqlalchemy")
pytest.importorskip("pydantic_settings")
pytest.importorskip("bs4")

from sqlalchemy import event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import CreateTable

from services.audit_service import main, recovery
from services.audit_service.crawler import technical_audit
from services.audit_service.db.models import CrawlResult, PublicAuditResult
from services.audit_service.recovery import (
    LeaseLost,
    RunLease,
    run_with_lease,
    sweep_orphaned_full_audits,
)

PROJECT = "project-1"
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


@compiles(JSONB, "sqlite")
def _jsonb_as_json(_type, _compiler, **_kw):
    return "JSON"


def run(coro):
    return asyncio.run(coro)


@asynccontextmanager
async def database(monkeypatch):
    directory = tempfile.mkdtemp(prefix="audit-recovery-")
    engine = create_async_engine("sqlite+aiosqlite:///" + os.path.join(directory, "main.db"))
    schema_path = os.path.join(directory, "audit_schema.db")

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute(f"ATTACH DATABASE '{schema_path}' AS audit_schema")
        dbapi_connection.create_function(
            "md5", 1, lambda value: md5(value.encode(), usedforsecurity=False).hexdigest(), deterministic=True)

    async with engine.begin() as conn:
        await conn.run_sync(PublicAuditResult.__table__.create)
        ddl = str(CreateTable(CrawlResult.__table__).compile(dialect=conn.dialect))
        await conn.exec_driver_sql(ddl.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP"))
    maker = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)

    @asynccontextmanager
    async def get_session():
        async with maker() as session:
            yield session

    async def allowed(*_args):
        return None

    monkeypatch.setattr(main, "get_session", get_session)
    # Проверка области проекта и advisory lock работают только на PostgreSQL; здесь они не предмет теста.
    monkeypatch.setattr(main, "_lock_full_audit_authority", allowed)
    monkeypatch.setattr(main, "_full_audit_denial", allowed)
    monkeypatch.setattr(main, "enqueue_crawl_completed", lambda session, outcome: None)
    main._JOBS.clear()
    try:
        yield maker, get_session
    finally:
        for task in list(main._JOBS.values()):
            task.cancel()
        await asyncio.gather(*main._JOBS.values(), return_exceptions=True)
        await engine.dispose()


async def insert(maker, audit_id, *, status="running", updated_ago_s=0.0, options=None, mode="full"):
    async with maker() as session:
        session.add(CrawlResult(
            audit_id=audit_id, project_id=PROJECT, root_url="https://x.test/", mode=mode, status=status,
            created_at=NOW, updated_at=NOW - timedelta(seconds=updated_ago_s), summary={}, findings=[], pages=[],
            options=options if options is not None else {}))
        await session.commit()


async def row_of(maker, audit_id):
    async with maker() as session:
        return (await session.execute(select(CrawlResult).where(CrawlResult.audit_id == audit_id))).scalar_one()


def sweep(get_session, **kwargs):
    return sweep_orphaned_full_audits(get_session, lambda: NOW, **kwargs)


def result(outcome="completed"):
    return {
        "project_id": PROJECT, "mode": "full", "root_url": "https://x.test/", "outcome": outcome,
        "summary": {"coverage": {"processed": 1, "max_pages": 10}, "partial_reasons": []},
        "findings": [], "pages": [{"url": "https://x.test/", "status_code": 200, "title": "t"}],
    }


# --- sweep ------------------------------------------------------------------------------------------------------

def test_stale_running_job_is_requeued_and_counts_one_recovery(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", updated_ago_s=91, options={"trigger": "task_created", "run": {"token": "t", "attempts": 0}})
            report = await sweep(get_session)
            row = await row_of(maker, "a1")
            assert report.requeued == ["a1"] and report.failed == []
            assert row.status == "queued" and row.options["run"] == {"attempts": 1}
            assert row.options["trigger"] == "task_created", "прочие опции задания сохраняются"
            assert row.summary == {"recovery": {"reason": "heartbeat_lost", "attempts": 1}}

    run(scenario())


@pytest.mark.parametrize("ago, stale", [(89, False), (90, False), (90.001, True), (3600, True)])
def test_orphan_boundary_uses_the_injected_clock(monkeypatch, ago, stale):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", updated_ago_s=ago)
            report = await sweep(get_session)
            assert (report.requeued == ["a1"]) is stale
            assert (await row_of(maker, "a1")).status == ("queued" if stale else "running")

    run(scenario())


def test_job_out_of_attempts_is_failed_explicitly_not_requeued_forever(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", updated_ago_s=500, options={"run": {"attempts": recovery.MAX_RECOVERIES}})
            report = await sweep(get_session)
            row = await row_of(maker, "a1")
            assert report.failed == ["a1"] and report.requeued == []
            assert row.status == "failed" and row.summary["error_code"] == "interrupted"

    run(scenario())


def test_recoveries_accumulate_until_the_limit(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", updated_ago_s=500)
            outcomes = []
            for _ in range(recovery.MAX_RECOVERIES + 1):
                await sweep(get_session)
                row = await row_of(maker, "a1")
                outcomes.append(row.status)
                if row.status == "queued":  # воркер снова захватил задание и снова пропал
                    async with maker() as session:
                        stored = (await session.execute(select(CrawlResult))).scalar_one()
                        stored.status, stored.updated_at = "running", NOW - timedelta(seconds=500)
                        await session.commit()
            assert outcomes == ["queued", "queued", "failed"]

    run(scenario())


@pytest.mark.parametrize("status", ["queued", "completed", "partial", "failed", "cancelled"])
def test_only_running_jobs_are_swept(monkeypatch, status):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", status=status, updated_ago_s=9999)
            assert (await sweep(get_session)).requeued == []
            assert (await row_of(maker, "a1")).status == status

    run(scenario())


def test_sweep_is_idempotent_for_the_same_clock(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", updated_ago_s=500)
            first, second = await sweep(get_session), await sweep(get_session)
            assert first.requeued == ["a1"] and second.requeued == []
            assert (await row_of(maker, "a1")).options["run"] == {"attempts": 1}

    run(scenario())


# --- аренда ----------------------------------------------------------------------------------------------------

def lease(get_session, token="tok"):
    return RunLease("a1", token, get_session, lambda: NOW)


def test_touch_refreshes_heartbeat_only_for_the_holder(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", updated_ago_s=60, options={"run": {"token": "tok", "attempts": 0}})
            assert not await lease(get_session, "other").touch()
            assert (await row_of(maker, "a1")).updated_at.replace(tzinfo=timezone.utc) == NOW - timedelta(seconds=60)
            assert await lease(get_session).touch()
            assert (await row_of(maker, "a1")).updated_at.replace(tzinfo=timezone.utc) == NOW

    run(scenario())


@pytest.mark.parametrize("status", ["queued", "completed", "failed"])
def test_touch_does_not_revive_a_job_that_left_running(monkeypatch, status):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", status=status, options={"run": {"token": "tok"}})
            assert not await lease(get_session).touch()
            assert (await row_of(maker, "a1")).status == status

    run(scenario())


def test_release_for_restart_requeues_without_spending_attempts(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", options={"run": {"token": "tok", "attempts": 1}})
            assert not await lease(get_session, "other").release_for_restart()
            assert await lease(get_session).release_for_restart()
            row = await row_of(maker, "a1")
            assert row.status == "queued" and row.options["run"] == {"attempts": 1}
            assert not await lease(get_session).release_for_restart(), "повторный вызов ничего не меняет"

    run(scenario())


def test_run_with_lease_returns_result_and_keeps_heartbeat_alive(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", updated_ago_s=60, options={"run": {"token": "tok"}})
            beats = []
            real = RunLease.touch

            async def counting(self):
                beats.append(1)
                return await real(self)

            monkeypatch.setattr(RunLease, "touch", counting)

            async def job():
                await asyncio.sleep(0.1)
                return "done"

            assert await run_with_lease(job(), lease(get_session), interval=0.01) == "done"
            assert len(beats) >= 3

    run(scenario())


def test_lost_lease_cancels_the_job_and_raises(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", options={"run": {"token": "taken-by-someone-else"}})
            cancelled = asyncio.Event()

            async def job():
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            with pytest.raises(LeaseLost):
                await asyncio.wait_for(run_with_lease(job(), lease(get_session), interval=0.01), 3)
            assert cancelled.is_set()

    run(scenario())


def test_job_error_propagates_and_heartbeat_stops(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", options={"run": {"token": "tok"}})
            before = len(asyncio.all_tasks())

            async def job():
                raise RuntimeError("boom")

            with pytest.raises(RuntimeError):
                await run_with_lease(job(), lease(get_session), interval=0.01)
            await asyncio.sleep(0.05)
            assert len(asyncio.all_tasks()) == before, "heartbeat-задача не должна остаться висеть"

    run(scenario())


def test_database_failure_in_heartbeat_does_not_kill_the_worker(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", options={"run": {"token": "tok"}})
            calls = []

            async def flaky(self):
                calls.append(1)
                if len(calls) == 1:
                    raise ConnectionError("db restarting")
                return True

            monkeypatch.setattr(RunLease, "touch", flaky)

            async def job():
                await asyncio.sleep(0.1)
                return "done"

            assert await run_with_lease(job(), lease(get_session), interval=0.01) == "done"
            assert len(calls) >= 2

    run(scenario())


def test_cancelling_the_worker_cancels_job_and_heartbeat(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", options={"run": {"token": "tok"}})
            started = asyncio.Event()

            async def job():
                started.set()
                await asyncio.sleep(30)

            outer = asyncio.create_task(run_with_lease(job(), lease(get_session), interval=0.01))
            await started.wait()
            outer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await outer
            await asyncio.sleep(0.05)
            assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task()] == []

    run(scenario())


# --- полный аудит в воркере ----------------------------------------------------------------------------------

async def run_worker(runner, audit_id="a1", **patches):
    command = {"audit_id": audit_id, "row_cls": CrawlResult, "runner": runner}
    return await main._run_audit_background(**command)


def fast_heartbeat(monkeypatch, interval=0.01):
    monkeypatch.setattr(main, "run_with_lease", partial(run_with_lease, interval=interval))


def test_full_job_is_claimed_with_a_token_and_completes(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, _):
            await insert(maker, "a1", status="queued")
            seen = {}

            async def runner(audit_id, on_progress=None):
                seen["token"] = (await row_of(maker, audit_id)).options["run"]["token"]
                await on_progress("crawl", pages_done=1, pages_max=10)
                return result()

            await run_worker(runner)
            row = await row_of(maker, "a1")
            assert row.status == "completed" and len(seen["token"]) == 32
            assert row.summary["progress"] == {"stage": "done"}

    run(scenario())


def test_stale_worker_cannot_overwrite_the_recovered_run(monkeypatch):
    """Воркер A завис, sweep вернул задание, воркер B его взял; поздний итог A не пишется, пока B работает."""
    async def scenario():
        async with database(monkeypatch) as (maker, get_session):
            await insert(maker, "a1", status="queued")
            started = [asyncio.Event(), asyncio.Event()]
            release = [asyncio.Event(), asyncio.Event()]
            runs = []

            async def runner(audit_id, on_progress=None):
                index = len(runs)
                runs.append(index)
                started[index].set()
                await release[index].wait()
                return {**result(), "summary": {"marker": ("stale-worker", "recovered-worker")[index]}}

            monkeypatch.setattr(main, "run_with_lease", partial(run_with_lease, interval=60))  # heartbeat не мешает
            worker_a = asyncio.create_task(run_worker(runner))
            await started[0].wait()
            async with maker() as session:  # воркер A «завис»: heartbeat давно не приходил
                stuck = (await session.execute(select(CrawlResult))).scalar_one()
                stuck.updated_at = datetime.now(timezone.utc) - timedelta(seconds=600)
                await session.commit()
            assert (await sweep_orphaned_full_audits(get_session)).requeued == ["a1"]
            worker_b = asyncio.create_task(run_worker(runner))
            await started[1].wait()

            release[0].set()  # A возвращается, когда B ещё выполняет задание
            await worker_a
            row = await row_of(maker, "a1")
            assert row.status == "running" and "marker" not in row.summary

            release[1].set()
            await worker_b
            row = await row_of(maker, "a1")
            assert row.status == "completed" and row.summary["marker"] == "recovered-worker"

    run(scenario())


def test_worker_that_lost_the_job_stops_through_its_heartbeat(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, _get_session):
            await insert(maker, "a1", status="queued")
            fast_heartbeat(monkeypatch)
            started, finished_normally = asyncio.Event(), []

            async def runner(audit_id, on_progress=None):
                started.set()
                await asyncio.sleep(5)
                finished_normally.append(True)
                return result()

            worker = asyncio.create_task(run_worker(runner))
            await started.wait()
            async with maker() as session:  # другой запуск забрал задание
                row = (await session.execute(select(CrawlResult))).scalar_one()
                row.options = {"run": {"token": "someone-else", "attempts": 1}}
                await session.commit()
            await asyncio.wait_for(worker, 3)
            assert finished_normally == []
            assert (await row_of(maker, "a1")).status == "running", "чужую запись воркер не трогает"

    run(scenario())


def test_graceful_shutdown_returns_the_job_to_the_queue_and_it_is_run_again(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, _get_session):
            await insert(maker, "a1", status="queued")
            fast_heartbeat(monkeypatch)
            started = asyncio.Event()
            runs = []

            async def runner(audit_id, on_progress=None):
                runs.append(1)
                if len(runs) == 1:
                    started.set()
                    await asyncio.sleep(30)
                return result()

            first = asyncio.create_task(run_worker(runner))
            await started.wait()
            first.cancel()  # остановка сервиса
            await first
            row = await row_of(maker, "a1")
            assert row.status == "queued" and row.options["run"] == {"attempts": 0}
            await run_worker(runner)
            assert (await row_of(maker, "a1")).status == "completed" and len(runs) == 2

    run(scenario())


def test_hard_deadline_fails_the_full_job_with_a_stable_code(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, _):
            await insert(maker, "a1", status="queued")
            monkeypatch.setattr(main.settings, "full_audit_deadline_s", 0.05)

            async def runner(audit_id, on_progress=None):
                await asyncio.sleep(30)

            await run_worker(runner)
            row = await row_of(maker, "a1")
            assert row.status == "failed" and row.summary == {"error_code": "deadline_exceeded"}

    run(scenario())


def test_failure_text_is_not_exposed_for_full_jobs(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, _):
            await insert(maker, "a1", status="queued")

            async def runner(audit_id, on_progress=None):
                raise RuntimeError("postgresql://user:secret@db/internal")

            await run_worker(runner)
            row = await row_of(maker, "a1")
            assert row.status == "failed" and row.summary == {"error_code": "internal_error"}

    run(scenario())


# На Windows монотонные часы грубые: два чтения могут совпасть, и вычитание больших float даёт 112.00000000000006.
EPS = 1e-6


def test_job_budget_for_full_audits_follows_the_configured_deadline(monkeypatch):
    monkeypatch.setattr(technical_audit.settings, "full_audit_deadline_s", 1800.0)
    full = technical_audit._job_budget(public=False)
    assert 1739.0 < full.remaining() <= 1740.0 + EPS
    monkeypatch.setattr(technical_audit.settings, "full_audit_deadline_s", 60.0)
    assert technical_audit._job_budget(public=False).remaining() <= 1.0
    public = technical_audit._job_budget(public=True)
    assert 111.0 < public.remaining() <= 112.0 + EPS


# --- TaskCreated --------------------------------------------------------------------------------------------------

def test_task_created_race_returns_the_existing_audit_and_keeps_one_row(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (maker, _):
            command = {"task_id": "t-1", "project_id": PROJECT, "root_url": "https://x.test/", "task_type": "UPDATE_META"}
            first = await main.queue_full_audit_for_task_created(**command)
            real, calls = main._get_audit_row, []

            async def lagging(audit_id):  # конкурент проверил наличие до того, как первая вставка зафиксировалась
                calls.append(audit_id)
                return None if len(calls) == 1 else await real(audit_id)

            monkeypatch.setattr(main, "_get_audit_row", lagging)
            second = await main.queue_full_audit_for_task_created(**command)
            assert first.audit_id == second.audit_id == "task-t-1"
            async with maker() as session:
                assert len((await session.execute(select(CrawlResult))).scalars().all()) == 1

    run(scenario())


def test_task_created_does_not_hide_other_database_errors(monkeypatch):
    async def scenario():
        async with database(monkeypatch) as (_, _get_session):
            async def broken(**_kwargs):
                raise IntegrityError("insert", {}, Exception("not-null violation"))

            async def none(_audit_id):
                return None

            monkeypatch.setattr(main, "_enqueue_audit", broken)
            monkeypatch.setattr(main, "_get_audit_row", none)
            with pytest.raises(IntegrityError):
                await main.queue_full_audit_for_task_created(
                    task_id="t-2", project_id=PROJECT, root_url="https://x.test/", task_type="UPDATE_META")

    run(scenario())
