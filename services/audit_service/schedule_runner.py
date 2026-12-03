"""Плановый запуск полных обходов по расписанию (ТЗ §7.2, AL-12).

Тик берёт созревшие расписания пачкой с `FOR UPDATE SKIP LOCKED`: строка расписания это замок проекта, поэтому
несколько экземпляров сервиса не обрабатывают один проект одновременно. Создание обхода и сдвиг следующего
момента происходят в одной транзакции. Запуск уникален по `audit_id` (проект и момент расписания): повтор тика
после сбоя не создаёт второй обход, а `INSERT ... ON CONFLICT DO NOTHING` отличает «уже создан» от ошибки.

Обход не ставится в очередь, если у проекта уже есть полный обход в состоянии `queued` или `running`
(без наложения), если проект отключён или не прошёл ту же проверку авторизации и области, что и диспетчер
(`denial_check`), и если расписание выключено. Каждое такое решение записывается в `last_outcome`.

Пока обход идёт, ежедневный пересчёт FF-Score живёт отдельно (management, Celery beat) и расписанием обхода
не управляется.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncContextManager
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from config.logging_config import get_logger
from services.audit_service import scheduling
from services.audit_service.db.models import CrawlResult, CrawlSchedule
from services.audit_service.schemas.audit import FullAuditRequest

logger = get_logger(__name__)

SessionFactory = Callable[[], AsyncContextManager[AsyncSession]]
DenialCheck = Callable[[AsyncSession, str, str], Awaitable[str | None]]
TICK_BATCH = 20
SCHEDULED_BY = "schedule"


@dataclass
class TickReport:
    enqueued: list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)  # project_id -> причина


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def public_view(row: CrawlSchedule) -> dict[str, Any]:
    return {
        "project_id": row.project_id, "cron": row.cron, "timezone": row.timezone, "enabled": row.enabled,
        "catch_up": row.catch_up, "next_fire_at": row.next_fire_at.isoformat(),
        "last_slot": row.last_slot.isoformat() if row.last_slot else None,
        "last_outcome": row.last_outcome, "last_audit_id": row.last_audit_id,
    }


async def get_schedule(open_session: SessionFactory, project_id: str) -> CrawlSchedule | None:
    async with open_session() as session:
        return (await session.execute(
            select(CrawlSchedule).where(CrawlSchedule.project_id == project_id))).scalar_one_or_none()


async def put_schedule(
    open_session: SessionFactory, project_id: str, *, cron: object, timezone_name: object, enabled: bool,
    catch_up: object, now: datetime | None = None, resolver: scheduling.ZoneResolver = ZoneInfo,
) -> CrawlSchedule:
    """Создаёт или заменяет расписание проекта. Следующий момент считается от `now`, а не от прежнего расписания."""
    now = now or _utc_now()
    spec, zone = scheduling.validate_schedule(cron, timezone_name, catch_up, now, resolver)
    upcoming = scheduling.next_fire(spec, zone, now)
    async with open_session() as session:
        known = (await session.execute(
            text("SELECT 1 FROM audit_schema.projects WHERE id = :id"), {"id": project_id})).scalar()
        if known is None:
            raise scheduling.ScheduleError("project_not_found")
        row = (await session.execute(
            select(CrawlSchedule).where(CrawlSchedule.project_id == project_id).with_for_update())).scalar_one_or_none()
        if row is None:
            row = CrawlSchedule(project_id=project_id, created_at=now)
            session.add(row)
        row.cron, row.timezone, row.enabled, row.catch_up = str(cron), str(timezone_name), enabled, str(catch_up)
        row.next_fire_at, row.updated_at = upcoming, now
        await session.commit()
        await session.refresh(row)
        return row


async def delete_schedule(open_session: SessionFactory, project_id: str) -> bool:
    async with open_session() as session:
        row = (await session.execute(
            select(CrawlSchedule).where(CrawlSchedule.project_id == project_id).with_for_update())).scalar_one_or_none()
        if row is None:
            return False
        await session.delete(row)
        await session.commit()
        return True


async def _active_full_audit(session: AsyncSession, project_id: str) -> bool:
    return (await session.execute(text(
        "SELECT 1 FROM audit_schema.crawl_results WHERE project_id = :p AND mode = 'full' "
        "AND status IN ('queued', 'running') LIMIT 1"), {"p": project_id})).scalar() is not None


async def _enqueue(session: AsyncSession, project_id: str, root_url: str, slot: datetime, row: CrawlSchedule,
                   skipped: int, now: datetime) -> str | None:
    """Создаёт обход. `None`, если обход этого момента уже создан раньше."""
    request = FullAuditRequest(project_id=project_id, root_url=root_url)
    audit_id = scheduling.slot_audit_id(project_id, slot)
    options = {**request.options.model_dump(), "trigger": SCHEDULED_BY, "scheduled_for": slot.isoformat(),
               "schedule_cron": row.cron, "schedule_timezone": row.timezone, "missed_slots_skipped": skipped}
    statement = pg_insert(CrawlResult).values(
        audit_id=audit_id, project_id=project_id, root_url=root_url, mode="full", site_type_hint="unknown",
        platform="generic", seeds=[], status="queued", created_at=now, updated_at=now, summary={}, findings=[],
        pages=[], options=options, crawled_at=now,
    ).on_conflict_do_nothing(index_elements=["project_id", "audit_id"])
    created = (await session.execute(statement)).rowcount
    return audit_id if created else None


async def _process(session: AsyncSession, row: CrawlSchedule, now: datetime, denial_check: DenialCheck,
                   resolver: scheduling.ZoneResolver, report: TickReport) -> None:
    try:
        spec, zone = scheduling.parse_cron(row.cron), scheduling.load_zone(row.timezone, resolver)
    except scheduling.ScheduleError as error:
        # Пояс или выражение перестали разбираться (например, обновилась база поясов): выключаем, а не крутим тик.
        row.enabled, row.last_outcome = False, f"disabled_{error}"
        report.skipped[row.project_id] = row.last_outcome
        return
    decision = scheduling.decide(spec, zone, row.next_fire_at, row.catch_up, now)
    row.next_fire_at = decision.next_fire_at
    if decision.outcome == "skipped_misfire" or decision.run_slot is None:
        row.last_outcome = "skipped_misfire"
        report.skipped[row.project_id] = row.last_outcome
        return
    slot = decision.run_slot
    row.last_slot = slot
    project = (await session.execute(
        text("SELECT url FROM audit_schema.projects WHERE id = :id"), {"id": row.project_id})).one_or_none()
    if project is None:
        row.last_outcome = "skipped_project_missing"
    elif await _active_full_audit(session, row.project_id):
        row.last_outcome = "skipped_overlap"
    elif (denial := await denial_check(session, row.project_id, project.url)) is not None:
        row.last_outcome = f"skipped_{denial}"[:48]
    else:
        try:
            audit_id = await _enqueue(session, row.project_id, project.url, slot, row, decision.skipped, now)
        except ValidationError:
            audit_id, row.last_outcome = None, "skipped_root_url_invalid"
        else:
            row.last_outcome = "enqueued" if audit_id else "already_created"
            row.last_audit_id = audit_id or scheduling.slot_audit_id(row.project_id, slot)
            if audit_id:
                report.enqueued.append(audit_id)
                return
    report.skipped[row.project_id] = row.last_outcome


async def run_due_schedules(
    open_session: SessionFactory, denial_check: DenialCheck, now: datetime | None = None, *,
    limit: int = TICK_BATCH, resolver: scheduling.ZoneResolver = ZoneInfo,
) -> TickReport:
    """Один тик: обрабатывает созревшие расписания. Сбой обработки одного проекта не мешает остальным."""
    now = now or _utc_now()
    report = TickReport()
    async with open_session() as session:
        due = (await session.execute(
            select(CrawlSchedule).where(CrawlSchedule.enabled.is_(True), CrawlSchedule.next_fire_at <= now)
            .order_by(CrawlSchedule.next_fire_at, CrawlSchedule.project_id).limit(limit)
            .with_for_update(skip_locked=True))).scalars().all()
        for row in due:
            project_id = row.project_id
            try:
                async with session.begin_nested():
                    await _process(session, row, now, denial_check, resolver, report)
            except Exception as error:  # noqa: BLE001 - один проект не должен останавливать тик
                # Откат точки сохранения не возвращает значения полей в памяти: без `expire` изменённый момент
                # следующего запуска ушёл бы в БД при общем commit, и сбойный запуск был бы потерян.
                session.expire(row)
                logger.warning("Scheduled crawl failed",
                               extra={"project_id": project_id, "error_type": type(error).__name__})
                report.skipped[project_id] = "error"
        await session.commit()
    if report.enqueued or report.skipped:
        logger.info("Crawl schedules processed",
                    extra={"enqueued": len(report.enqueued), "skipped": len(report.skipped)})
    return report
