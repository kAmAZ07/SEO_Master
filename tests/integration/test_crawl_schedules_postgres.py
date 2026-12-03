"""AL-12 на настоящем PostgreSQL: расписание плановых обходов (services/audit_service/schedule_runner.py).

Нужна переменная TEST_PG_ADMIN_URL; каждый тест работает в своей временной БД со схемой из миграций.
Проверяется то, что юнит-тесты не показывают: миграция и откат, блокировка строки расписания между
экземплярами сервиса, уникальность запуска по ключу `crawl_results`, запрет наложения и проверка авторизации.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from services.audit_service import main, schedule_runner, scheduling
from services.audit_service.db.models import CrawlResult, CrawlSchedule
from services.audit_service.schemas.audit import ScheduleRequest
from tests.integration.test_audit_evidence_postgres import PROJECT_ID, URL, seed_authority
from tests.integration.test_semantic_postgres import ADMIN_URL, TempDatabase

pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_PG_ADMIN_URL is not set")
DAY = timedelta(days=1)


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def run_scenario(monkeypatch, scenario, *, seed=True):
    with TempDatabase() as database:
        database.alembic("upgrade", "head")
        if seed:
            seed_authority(database)

        async def go():
            engine = create_async_engine(make_url(database.async_url), hide_parameters=True, pool_size=10)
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

        asyncio.run(go())


async def put(cron="0 2 * * *", zone="UTC", enabled=True, catch_up="skip", now="2026-11-02T10:00", project=PROJECT_ID):
    return await schedule_runner.put_schedule(
        main.get_session, project, cron=cron, timezone_name=zone, enabled=enabled, catch_up=catch_up, now=at(now))


async def tick(now):
    return await schedule_runner.run_due_schedules(main.get_session, main._full_audit_denial, at(now))


async def crawls(maker, project=PROJECT_ID):
    async with maker() as session:
        return (await session.execute(
            select(CrawlResult).where(CrawlResult.project_id == project).order_by(CrawlResult.audit_id))).scalars().all()


async def schedule(maker, project=PROJECT_ID):
    async with maker() as session:
        return (await session.execute(select(CrawlSchedule).where(CrawlSchedule.project_id == project))).scalar_one()


SLOT = "sched-" + PROJECT_ID + "-20261103T020000Z"


# ------------------------------------------------------------------ миграция

def test_migration_creates_the_table_and_rolls_back_cleanly():
    with TempDatabase() as database:
        database.alembic("upgrade", "head")
        columns = {r[0]: r[1] for r in database.rows(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema='audit_schema' AND table_name='crawl_schedules'")}
        assert set(columns) == {"project_id", "cron", "timezone", "enabled", "catch_up", "next_fire_at", "last_slot",
                                "last_outcome", "last_audit_id", "created_at", "updated_at"}
        assert columns["next_fire_at"] == "timestamp with time zone"
        seed_authority(database)
        database.run("INSERT INTO audit_schema.crawl_schedules (project_id, cron, next_fire_at) "
                     "VALUES (:p, '0 2 * * *', now())", p=PROJECT_ID)
        row = database.rows("SELECT timezone, enabled, catch_up FROM audit_schema.crawl_schedules")[0]
        assert tuple(row) == ("UTC", True, "skip")
        with pytest.raises(Exception, match="ck_crawl_schedules_catch_up"):
            database.run("UPDATE audit_schema.crawl_schedules SET catch_up = 'all'")
        with pytest.raises(Exception, match="fk_crawl_schedules_project"):
            database.run("INSERT INTO audit_schema.crawl_schedules (project_id, cron, next_fire_at) "
                         "VALUES ('missing', '0 2 * * *', now())")
        database.run("DELETE FROM audit_schema.projects WHERE id = :p", p=PROJECT_ID)
        assert database.scalar("SELECT count(*) FROM audit_schema.crawl_schedules") == 0  # каскад

        database.alembic("downgrade", "20261130_001_event_outbox")
        assert database.scalar("SELECT to_regclass('audit_schema.crawl_schedules')") is None
        database.alembic("upgrade", "head")
        assert database.scalar("SELECT to_regclass('audit_schema.crawl_schedules')") is not None


# ------------------------------------------------------------------ задание расписания

def test_put_get_replace_and_delete_a_schedule(monkeypatch):
    async def scenario(maker, database):
        row = await put(cron="0 2 * * *", zone="Europe/Moscow")
        assert (row.cron, row.timezone, row.enabled, row.catch_up) == ("0 2 * * *", "Europe/Moscow", True, "skip")
        assert row.next_fire_at == at("2026-11-02T23:00")  # 02:00 МСК = 23:00 UTC предыдущих суток

        replaced = await put(cron="30 4 * * 1", zone="UTC", catch_up="run_once", now="2026-11-02T10:00")
        assert (replaced.cron, replaced.catch_up, replaced.next_fire_at) == ("30 4 * * 1", "run_once", at("2026-11-09T04:30"))
        assert (await schedule_runner.get_schedule(main.get_session, PROJECT_ID)).cron == "30 4 * * 1"
        assert await schedule_runner.delete_schedule(main.get_session, PROJECT_ID)
        assert await schedule_runner.get_schedule(main.get_session, PROJECT_ID) is None
        assert not await schedule_runner.delete_schedule(main.get_session, PROJECT_ID)

    run_scenario(monkeypatch, scenario)


def test_invalid_schedules_and_unknown_projects_are_rejected_and_not_stored(monkeypatch):
    async def scenario(maker, database):
        for kwargs, code in (({"cron": "*/5 * * * *"}, "interval_too_short"), ({"zone": "Mars/Base"}, "timezone_unknown"),
                             ({"catch_up": "all"}, "catch_up_invalid"), ({"cron": "x"}, "cron_invalid"),
                             ({"project": "missing"}, "project_not_found")):
            with pytest.raises(scheduling.ScheduleError, match=f"^{code}$"):
                await put(**kwargs)
        assert await schedule_runner.get_schedule(main.get_session, PROJECT_ID) is None

    run_scenario(monkeypatch, scenario)


def test_http_handlers_map_errors_to_status_codes(monkeypatch):
    async def scenario(maker, database):
        body = ScheduleRequest(cron="0 2 * * *", timezone="Europe/Moscow", catch_up="run_once")
        created = await main.put_crawl_schedule(PROJECT_ID, body)
        assert created["cron"] == "0 2 * * *" and created["catch_up"] == "run_once" and created["last_outcome"] is None
        assert (await main.get_crawl_schedule(PROJECT_ID))["timezone"] == "Europe/Moscow"
        for project, payload, status, detail in (
            ("missing", body, 404, "project_not_found"),
            (PROJECT_ID, ScheduleRequest(cron="*/5 * * * *"), 422, "interval_too_short"),
        ):
            with pytest.raises(HTTPException) as error:
                await main.put_crawl_schedule(project, payload)
            assert (error.value.status_code, error.value.detail) == (status, detail)
        assert (await main.delete_crawl_schedule(PROJECT_ID))["deleted"] is True
        for call in (main.get_crawl_schedule, main.delete_crawl_schedule):
            with pytest.raises(HTTPException) as error:
                await call(PROJECT_ID)
            assert (error.value.status_code, error.value.detail) == (404, "schedule_not_found")

    run_scenario(monkeypatch, scenario)


# ------------------------------------------------------------------ тик

def test_due_schedule_enqueues_exactly_one_full_crawl_with_the_budget_of_the_spec(monkeypatch):
    async def scenario(maker, database):
        await put()  # ближайший момент 2026-11-03 02:00
        assert (await tick("2026-11-03T01:59")).enqueued == []
        report = await tick("2026-11-03T02:01")
        assert report.enqueued == [SLOT] and report.skipped == {}
        (crawl,) = await crawls(maker)
        assert (crawl.audit_id, crawl.status, crawl.mode, crawl.root_url) == (SLOT, "queued", "full", URL)
        assert (crawl.options["max_pages"], crawl.options["max_depth"], crawl.options["timeout"]) == (1000, 4, 30.0)
        assert crawl.options["trigger"] == "schedule" and crawl.options["scheduled_for"] == "2026-11-03T02:00:00+00:00"
        row = await schedule(maker)
        assert (row.next_fire_at, row.last_slot, row.last_outcome, row.last_audit_id) == (
            at("2026-11-04T02:00"), at("2026-11-03T02:00"), "enqueued", SLOT)
        # Повторный тик в тот же момент ничего не создаёт.
        assert (await tick("2026-11-03T02:02")).enqueued == []
        assert len(await crawls(maker)) == 1

    run_scenario(monkeypatch, scenario)


def test_two_replicas_ticking_at_once_create_one_crawl(monkeypatch):
    async def scenario(maker, database):
        await put()
        reports = await asyncio.gather(*(tick("2026-11-03T02:01") for _ in range(6)))
        assert sum(len(r.enqueued) for r in reports) == 1
        assert len(await crawls(maker)) == 1

    run_scenario(monkeypatch, scenario)


def test_an_already_created_slot_is_not_duplicated_after_a_crash(monkeypatch):
    async def scenario(maker, database):
        await put()
        now = at("2026-11-03T02:01")
        async with maker() as session:  # обход создан, а сдвинуть расписание не успели
            session.add(CrawlResult(audit_id=SLOT, project_id=PROJECT_ID, root_url=URL, mode="full", status="completed",
                                    created_at=now, updated_at=now))
            await session.commit()
        report = await tick("2026-11-03T02:01")
        assert report.enqueued == [] and report.skipped == {PROJECT_ID: "already_created"}
        assert len(await crawls(maker)) == 1
        assert (await schedule(maker)).next_fire_at == at("2026-11-04T02:00")

    run_scenario(monkeypatch, scenario)


@pytest.mark.parametrize("state", ["queued", "running"])
def test_no_overlap_with_an_active_full_crawl(monkeypatch, state):
    async def scenario(maker, database):
        await put()
        now = at("2026-11-02T10:00")
        async with maker() as session:
            session.add(CrawlResult(audit_id=str(uuid4()), project_id=PROJECT_ID, root_url=URL, mode="full", status=state,
                                    created_at=now, updated_at=now))
            await session.commit()
        report = await tick("2026-11-03T02:01")
        assert report.enqueued == [] and report.skipped == {PROJECT_ID: "skipped_overlap"}
        assert len(await crawls(maker)) == 1
        row = await schedule(maker)
        assert (row.last_outcome, row.next_fire_at) == ("skipped_overlap", at("2026-11-04T02:00"))

    run_scenario(monkeypatch, scenario)


def test_finished_crawls_do_not_block_the_next_one(monkeypatch):
    async def scenario(maker, database):
        await put()
        now = at("2026-11-02T10:00")
        async with maker() as session:
            for status in ("completed", "failed", "cancelled"):
                session.add(CrawlResult(audit_id=str(uuid4()), project_id=PROJECT_ID, root_url=URL, mode="full",
                                        status=status, created_at=now, updated_at=now))
            await session.commit()
        assert (await tick("2026-11-03T02:01")).enqueued == [SLOT]

    run_scenario(monkeypatch, scenario)


def test_disabled_schedule_is_never_run(monkeypatch):
    async def scenario(maker, database):
        await put(enabled=False)
        assert (await tick("2026-11-03T02:01")).enqueued == []
        assert await crawls(maker) == []
        assert (await schedule(maker)).next_fire_at == at("2026-11-03T02:00")  # не двигается, пока выключено

    run_scenario(monkeypatch, scenario)


@pytest.mark.parametrize("breakage, outcome", [
    ("UPDATE audit_schema.domain_authorizations SET status = 'revoked', revoked_at = now()",
     "skipped_project_authorization_required"),
    ("UPDATE audit_schema.domain_authorizations SET verified_at = now() - interval '400 day'",
     "skipped_project_authorization_required"),
    ("UPDATE audit_schema.projects SET status = 'archived'", "skipped_project_authorization_required"),
    ("UPDATE audit_schema.projects SET path_prefix = '/other', url = 'https://example.com/other'",
     "skipped_project_authorization_required"),
])
def test_projects_without_a_fresh_authorization_are_not_crawled(monkeypatch, breakage, outcome):
    async def scenario(maker, database):
        await put()
        database.run(breakage)
        report = await tick("2026-11-03T02:01")
        assert report.enqueued == [] and report.skipped == {PROJECT_ID: outcome}
        assert await crawls(maker) == []
        assert (await schedule(maker)).last_outcome == outcome

    run_scenario(monkeypatch, scenario)


def test_stale_slots_are_skipped_or_collapsed_into_one_run_by_the_policy(monkeypatch):
    async def scenario(maker, database):
        await put()
        report = await tick("2026-11-06T12:00")  # слоты 3, 4, 5, 6 ноября пропущены, самый поздний старше 10 минут
        assert report.enqueued == [] and report.skipped == {PROJECT_ID: "skipped_misfire"}
        assert await crawls(maker) == []
        assert (await schedule(maker)).next_fire_at == at("2026-11-07T02:00")

        await put(catch_up="run_once", now="2026-11-02T10:00")
        report = await tick("2026-11-06T12:00")
        assert report.enqueued == ["sched-" + PROJECT_ID + "-20261106T020000Z"]
        (crawl,) = await crawls(maker)
        assert crawl.options["missed_slots_skipped"] == 3
        assert (await schedule(maker)).next_fire_at == at("2026-11-07T02:00")

    run_scenario(monkeypatch, scenario)


def test_unreadable_persisted_schedule_is_disabled_instead_of_spinning(monkeypatch):
    async def scenario(maker, database):
        await put()
        database.run("UPDATE audit_schema.crawl_schedules SET cron = 'broken', next_fire_at = '2026-11-03T02:00Z'")
        report = await tick("2026-11-03T02:01")
        assert report.skipped == {PROJECT_ID: "disabled_cron_invalid"} and report.enqueued == []
        row = await schedule(maker)
        assert (row.enabled, row.last_outcome) == (False, "disabled_cron_invalid")
        assert (await tick("2026-11-03T02:02")).skipped == {}  # выключенное расписание больше не обрабатывается

    run_scenario(monkeypatch, scenario)


def test_one_failing_project_does_not_stop_the_others(monkeypatch):
    async def scenario(maker, database):
        other = "22222222-2222-4222-8222-222222222222"
        database.run("""
            INSERT INTO audit_schema.projects (id, name, url, owner_id, workspace_id, origin, path_prefix, status)
            VALUES ('22222222-2222-4222-8222-222222222222', 'Second', 'https://example.org/', 'fixture-user',
                    'fixture-workspace', 'https://example.org', '/', 'active');
            INSERT INTO audit_schema.domain_authorizations
                (id, project_id, workspace_id, status, scope_origin, scope_path_prefix,
                 challenge_hash, subject_user_id, issued_at, expires_at, verified_at)
            VALUES ('second-authorization', '22222222-2222-4222-8222-222222222222', 'fixture-workspace',
                    'verified', 'https://example.org', '/', repeat('b', 64), 'fixture-user',
                    now() - interval '1 hour', now() + interval '1 hour', now());
        """)
        await put()
        await put(project=other)
        calls = []

        async def flaky(session, project_id, root_url):
            calls.append(project_id)
            if project_id == PROJECT_ID:
                raise RuntimeError("boom")
            return await main._full_audit_denial(session, project_id, root_url)

        report = await schedule_runner.run_due_schedules(main.get_session, flaky, at("2026-11-03T02:01"))
        assert sorted(calls) == sorted([PROJECT_ID, other])
        assert report.skipped == {PROJECT_ID: "error"} and len(report.enqueued) == 1
        assert [c.project_id for c in await crawls(maker, other)] == [other]
        assert await crawls(maker) == []
        # Сбойный проект не потерял расписание и будет обработан при следующем тике.
        assert (await schedule(maker)).next_fire_at == at("2026-11-03T02:00")

    run_scenario(monkeypatch, scenario)


def test_scheduled_crawl_is_picked_up_by_the_existing_dispatcher_claim(monkeypatch):
    async def scenario(maker, database):
        await put()
        await tick("2026-11-03T02:01")
        assert await main._claim_queued_audit(SLOT, CrawlResult, "worker-1")
        (crawl,) = await crawls(maker)
        assert crawl.status == "running" and crawl.options["run"]["token"] == "worker-1"

    run_scenario(monkeypatch, scenario)
