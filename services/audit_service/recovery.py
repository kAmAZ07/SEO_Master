"""Восстановление полных аудитов после потери воркера (ТЗ REQ-CRAWL §7.2, AC-04).

Состояние хранится в уже существующих полях строки `crawl_results`: `options["run"]`
(токен запуска и число восстановлений) и `updated_at` (heartbeat). Схема БД не меняется.

Порядок событий:
1. Воркер захватывает задание (`stamp_run`) и пока работает раз в `HEARTBEAT_SECONDS` обновляет `updated_at`.
2. Если heartbeat не приходил дольше `ORPHAN_AFTER_SECONDS`, любой экземпляр сервиса возвращает задание
   в очередь (`sweep_orphaned_full_audits`) либо, исчерпав попытки, явно завершает его ошибкой `interrupted`.
3. Токен запуска ограничивает запись: воркер, у которого задание забрали (долгая пауза, потеря БД),
   не может ни обновить прогресс, ни записать итог поверх нового запуска.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncContextManager, TypeVar
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.logging_config import get_logger
from services.audit_service.db.models import CrawlResult

logger = get_logger(__name__)

HEARTBEAT_SECONDS = 15.0
# Шесть пропущенных heartbeat: короткая потеря БД или пауза сборщика мусора не считается сбоем.
ORPHAN_AFTER_SECONDS = 90.0
MAX_RECOVERIES = 2
_SWEEP_BATCH = 50

T = TypeVar("T")
Clock = Callable[[], datetime]
SessionFactory = Callable[[], AsyncContextManager[AsyncSession]]


class LeaseLost(Exception):
    """Задание передано другому запуску: этот воркер обязан остановиться и ничего не записывать."""


@dataclass
class SweepReport:
    requeued: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_run_token() -> str:
    return uuid4().hex


def run_state(options: Any) -> dict:
    run = options.get("run") if isinstance(options, dict) else None
    return run if isinstance(run, dict) else {}


def lease_held(options: Any, token: str) -> bool:
    return run_state(options).get("token") == token


def stamp_run(row: CrawlResult, token: str) -> None:
    """Записывает токен запуска в строку, уже захваченную воркером. Число восстановлений сохраняется."""
    row.options = {**(row.options or {}), "run": {**run_state(row.options), "token": token}}


@dataclass(frozen=True)
class RunLease:
    """Право запуска на задание. Фабрика сеансов передаётся снаружи, чтобы модуль не зависел от глобальной БД."""

    audit_id: str
    token: str
    open_session: SessionFactory
    clock: Clock = _utc_now

    async def _locked_row(self, session: AsyncSession) -> CrawlResult | None:
        row = (await session.execute(
            select(CrawlResult).where(CrawlResult.audit_id == self.audit_id).with_for_update()
        )).scalar_one_or_none()
        if row is None or row.status != "running" or not lease_held(row.options, self.token):
            return None
        return row

    async def touch(self) -> bool:
        """Обновляет heartbeat. False, если задание уже не принадлежит запуску с этим токеном."""
        async with self.open_session() as session:
            row = await self._locked_row(session)
            if row is None:
                return False
            row.updated_at = self.clock()
            await session.commit()
        return True

    async def release_for_restart(self) -> bool:
        """Штатная остановка сервиса: задание возвращается в очередь без расхода попыток восстановления."""
        async with self.open_session() as session:
            row = await self._locked_row(session)
            if row is None:
                return False
            _requeue(row, "service_restart", self.clock(), attempts=run_state(row.options).get("attempts", 0))
            await session.commit()
        return True


def _requeue(row: CrawlResult, reason: str, now: datetime, *, attempts: int) -> None:
    row.status = "queued"
    row.options = {**(row.options or {}), "run": {"attempts": attempts}}
    row.summary = {"recovery": {"reason": reason, "attempts": attempts}}
    row.updated_at = now


def _fail_interrupted(row: CrawlResult, now: datetime) -> None:
    attempts = run_state(row.options).get("attempts", 0)
    row.status = "failed"
    row.options = {**(row.options or {}), "run": {"attempts": attempts}}
    row.summary = {"error_code": "interrupted", "recovery": {"reason": "heartbeat_lost", "attempts": attempts}}
    row.updated_at = now


def _stale_jobs(now: datetime, orphan_after: float):
    return (
        select(CrawlResult)
        .where(CrawlResult.mode == "full", CrawlResult.status == "running",
               CrawlResult.updated_at < now - timedelta(seconds=orphan_after))
        .order_by(CrawlResult.updated_at)
        .limit(_SWEEP_BATCH)
        .with_for_update(skip_locked=True)
    )


def _recover(row: CrawlResult, now: datetime, max_recoveries: int, report: SweepReport) -> None:
    attempts = run_state(row.options).get("attempts", 0)
    if attempts < max_recoveries:
        _requeue(row, "heartbeat_lost", now, attempts=attempts + 1)
        report.requeued.append(row.audit_id)
    else:
        _fail_interrupted(row, now)
        report.failed.append(row.audit_id)


async def sweep_orphaned_full_audits(
    open_session: SessionFactory,
    clock: Clock = _utc_now,
    *,
    orphan_after: float = ORPHAN_AFTER_SECONDS,
    max_recoveries: int = MAX_RECOVERIES,
) -> SweepReport:
    """Возвращает в очередь или завершает полные аудиты, чей воркер пропал.

    `FOR UPDATE SKIP LOCKED`: несколько экземпляров сервиса не обрабатывают одну строку дважды,
    а строка, которую сейчас обновляет живой воркер, пропускается.
    """
    now = clock()
    report = SweepReport()
    async with open_session() as session:
        for row in (await session.execute(_stale_jobs(now, orphan_after))).scalars():
            _recover(row, now, max_recoveries, report)
        await session.commit()
    if report.requeued or report.failed:
        logger.warning("Orphaned full audits recovered",
                       extra={"requeued": len(report.requeued), "failed": len(report.failed)})
    return report


async def _heartbeat(lease: RunLease, interval: float) -> None:
    """Возвращается, когда задание у запуска забрали. Сбой БД не останавливает попытки."""
    while True:
        await asyncio.sleep(interval)
        try:
            if not await lease.touch():
                return
        except Exception as exc:  # noqa: BLE001 - heartbeat не должен ронять воркер из-за короткого сбоя БД
            logger.warning("Audit heartbeat failed",
                           extra={"audit_id": lease.audit_id, "error_type": type(exc).__name__})


async def run_with_lease(job: Awaitable[T], lease: RunLease, *, interval: float = HEARTBEAT_SECONDS) -> T:
    """Выполняет `job`, пока держится heartbeat. Потеря задания отменяет работу и поднимает LeaseLost."""
    work = asyncio.ensure_future(job)
    beat = asyncio.create_task(_heartbeat(lease, interval))
    try:
        await asyncio.wait({work, beat}, return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            raise LeaseLost(lease.audit_id)
        return work.result()
    finally:
        for task in (work, beat):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, beat, return_exceptions=True)


async def stamp_claimed_run(session: AsyncSession, audit_id: str, token: str) -> None:
    """Записывает токен запуска в транзакции захвата: захват и токен фиксируются вместе."""
    row = (await session.execute(
        select(CrawlResult).where(CrawlResult.audit_id == audit_id).with_for_update()
    )).scalar_one()
    stamp_run(row, token)
