import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config.logging_config import get_logger

from services.audit_service import page_views, schedule_runner, scheduling
from services.audit_service.config import settings
from services.audit_service.db.session import get_session, init_db
from services.audit_service.db.models import CrawlResult, PublicAuditResult
from services.audit_service.schemas.audit import (
    AuditQueuedResponse,
    AuditStatusResponse,
    FullAuditRequest,
    FullAuditResponse,
    PublicAuditRequest,
    PublicAuditResponse,
    ScheduleRequest,
)
from services.audit_service.crawler.technical_audit import (
    run_full_audit_pipeline,
    run_public_audit_pipeline,
    select_top_findings,
)
from services.audit_service.events.crawl_completed import CrawlOutcome, enqueue_crawl_completed
from services.event_relay import async_db_runner, start_relay, stop_relay
from services.audit_service.events.task_created_handler import maybe_start_task_created_consumer
from services.event_alerts import start_alerts
from services.event_health import events_router
from services.audit_service.public_policy import (
    FINAL_STATUSES,
    PUBLIC_JOB_DEADLINE_S,
    PUBLIC_MAX_CONCURRENT_JOBS,
    PUBLIC_RETENTION,
    public_options,
)
from services.audit_service.public_view import build_public_view, is_expired
from services.audit_service.page_evidence import attach_page_evidence, corpus_fields
from services.audit_service.recovery import (
    LeaseLost,
    lease_held,
    RunLease,
    new_run_token,
    run_with_lease,
    stamp_claimed_run,
    sweep_orphaned_full_audits,
)
from shared.projects.authorization_state import is_fresh
from shared.projects.claims import hash_claim_token, new_claim_token
from shared.projects.scope import ScopeError, parse_scope

logger = get_logger(__name__)

app = FastAPI(title="Audit Service", version="0.1.0")
app.include_router(events_router())
AuditModel = type[PublicAuditResult] | type[CrawlResult]
AuditRunner = Callable[..., Awaitable[dict]]

# Ссылки на фоновые задания: без них сборщик мусора может прервать задачу, а отмена не найдёт её.
_JOBS: dict[str, asyncio.Task] = {}
_SLOTS: dict[int, asyncio.Semaphore] = {}
_ORPHAN_AFTER = timedelta(seconds=PUBLIC_JOB_DEADLINE_S + 30)
_PROGRESS_MIN_INTERVAL_S = 0.5
_QUEUE_POLL_SECONDS = 1.0
_ORPHAN_SWEEP_SECONDS = 30.0
_FULL_CONCURRENT_JOBS = 1
_SCHEDULE_TICK_SECONDS = 30.0


def _public_slots() -> asyncio.Semaphore:
    loop_id = id(asyncio.get_running_loop())
    if loop_id not in _SLOTS:
        _SLOTS[loop_id] = asyncio.Semaphore(PUBLIC_MAX_CONCURRENT_JOBS)
    return _SLOTS[loop_id]


def active_job_count() -> int:
    """Число заданий, выполняющихся или ожидающих слот в этом процессе (для проверки утечек)."""
    return len([task for task in _JOBS.values() if not task.done()])


@app.on_event("startup")
async def _startup() -> None:
    await init_db()
    await purge_expired_public_audits()
    await recover_orphaned_public_audits()
    await sweep_orphaned_full_audits(get_session)
    stop_dispatch = asyncio.Event()
    app.state.stop_audit_dispatch = stop_dispatch
    app.state.audit_dispatcher = asyncio.create_task(_dispatch_saved_audits(stop_dispatch))
    app.state.task_created_consumer = asyncio.create_task(maybe_start_task_created_consumer())
    app.state.event_alerts = start_alerts()
    app.state.outbox_relay, app.state.outbox_stop = start_relay(async_db_runner(get_session), settings.rabbitmq_url)


@app.on_event("shutdown")
async def _shutdown() -> None:
    app.state.stop_audit_dispatch.set()
    app.state.task_created_consumer.cancel()
    app.state.event_alerts.cancel()
    await asyncio.gather(app.state.audit_dispatcher, app.state.task_created_consumer, app.state.event_alerts, return_exceptions=True)
    tasks = list(_JOBS.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _SLOTS.pop(id(asyncio.get_running_loop()), None)
    await stop_relay(getattr(app.state, "outbox_relay", None), getattr(app.state, "outbox_stop", None))


async def purge_expired_public_audits() -> int:
    """Удаляет публичные результаты старше срока хранения. Возвращает число удалённых строк."""
    cutoff = datetime.now(timezone.utc) - PUBLIC_RETENTION
    async with get_session() as session:
        result = await session.execute(delete(PublicAuditResult).where(PublicAuditResult.created_at < cutoff))
        await session.commit()
    return result.rowcount or 0


async def recover_orphaned_public_audits() -> int:
    """Задания, у которых давно нет обновлений (процесс перезапущен), получают конечное состояние."""
    cutoff = datetime.now(timezone.utc) - _ORPHAN_AFTER
    async with get_session() as session:
        result = await session.execute(
            update(PublicAuditResult)
            .where(PublicAuditResult.status == "running", PublicAuditResult.updated_at < cutoff)
            .values(status="failed", summary={"error_code": "interrupted"}, updated_at=datetime.now(timezone.utc))
        )
        await session.commit()
    return result.rowcount or 0


def _schedule_audit(audit_id: str, row_cls: AuditModel, runner: AuditRunner) -> None:
    current = _JOBS.get(audit_id)
    if current is not None and not current.done():
        return
    task = asyncio.create_task(
        _run_audit_background(audit_id=audit_id, row_cls=row_cls, runner=runner),
        name=row_cls.__tablename__,
    )
    _JOBS[audit_id] = task

    def release(finished: asyncio.Task) -> None:
        if _JOBS.get(audit_id) is finished:
            _JOBS.pop(audit_id)
        if not finished.cancelled() and finished.exception() is not None:
            logger.error("Audit worker stopped unexpectedly", extra={"audit_id": audit_id})

    task.add_done_callback(release)


async def _dispatch_saved_audits(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    next_sweep = loop.time() + _ORPHAN_SWEEP_SECONDS
    next_schedule = loop.time()
    while not stop.is_set():
        try:
            if loop.time() >= next_schedule:
                next_schedule = loop.time() + _SCHEDULE_TICK_SECONDS
                await schedule_runner.run_due_schedules(get_session, _full_audit_denial)
            if loop.time() >= next_sweep:
                await recover_orphaned_public_audits()
                await sweep_orphaned_full_audits(get_session)
                next_sweep = loop.time() + _ORPHAN_SWEEP_SECONDS
            await _dispatch_queued_audits(PublicAuditResult, run_public_audit_pipeline, PUBLIC_MAX_CONCURRENT_JOBS, stop)
            await _dispatch_queued_audits(CrawlResult, run_full_audit_pipeline, _FULL_CONCURRENT_JOBS, stop)
        except Exception as exc:
            logger.warning("Audit dispatch unavailable", extra={"error_type": type(exc).__name__})
        try:
            await asyncio.wait_for(stop.wait(), timeout=_QUEUE_POLL_SECONDS)
        except asyncio.TimeoutError:
            continue


async def _dispatch_queued_audits(row_cls: AuditModel, runner: AuditRunner, slots: int, stop: asyncio.Event) -> None:
    active = {audit_id for audit_id, task in _JOBS.items()
              if task.get_name() == row_cls.__tablename__ and not task.done()}
    if stop.is_set() or len(active) >= slots:
        return
    mode = "public" if row_cls is PublicAuditResult else "full"
    query = select(row_cls.audit_id).where(row_cls.mode == mode, row_cls.status == "queued", row_cls.audit_id.not_in(active))
    if row_cls is PublicAuditResult:
        query = query.where(row_cls.created_at >= datetime.now(timezone.utc) - PUBLIC_RETENTION)
    query = query.order_by(row_cls.created_at, row_cls.audit_id).limit(slots - len(active))
    async with get_session() as session:
        audit_ids = (await session.execute(query)).scalars().all()
    if stop.is_set():
        return
    for audit_id in audit_ids:
        _schedule_audit(audit_id, row_cls, runner)


async def _claim_queued_audit(audit_id: str, row_cls: AuditModel, run_token: str | None = None) -> bool:
    now = datetime.now(timezone.utc)
    claim = update(row_cls).where(row_cls.audit_id == audit_id, row_cls.status == "queued")
    if row_cls is PublicAuditResult:
        claim = claim.where(row_cls.created_at >= now - PUBLIC_RETENTION)
    async with get_session() as session:
        if row_cls is CrawlResult:
            await _lock_full_audit_authority(session)
        row = (await session.execute(
            claim.values(status="running", updated_at=now).returning(row_cls.project_id, row_cls.root_url)
        )).one_or_none()
        if row is None:
            return False
        denial = await _full_audit_denial(session, row.project_id, row.root_url) if row_cls is CrawlResult else None
        if denial is not None:
            await session.execute(
                update(CrawlResult)
                .where(CrawlResult.audit_id == audit_id, CrawlResult.project_id == row.project_id)
                .values(status="failed", summary={"error_code": denial})
            )
        elif run_token is not None and row_cls is CrawlResult:
            await stamp_claimed_run(session, audit_id, run_token)
        await session.commit()
    return denial is None


async def _lock_full_audit_authority(session: AsyncSession) -> None:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
    await session.execute(text("SET LOCAL lock_timeout='5s'"))
    # Use the existing producer trigger's key before the crawl_results UPDATE takes a shared lock.
    await session.execute(text("SELECT pg_advisory_xact_lock(74219031109004)"))


async def _full_audit_denial(session: AsyncSession, project_id: str, root_url: str) -> str | None:
    binding = (await session.execute(text("""
        SELECT p.origin, p.path_prefix, a.status, a.verified_at
        FROM audit_schema.projects p
        JOIN audit_schema.domain_authorizations a
          ON a.project_id = p.id AND a.workspace_id = p.workspace_id
         AND a.scope_origin = p.origin AND a.scope_path_prefix = p.path_prefix
        WHERE p.id = :project_id AND p.status = 'active'
          AND a.status = 'verified' AND a.revoked_at IS NULL
    """), {"project_id": project_id})).one_or_none()
    if binding is None or not is_fresh(
        binding.status, binding.verified_at, settings.domain_verification_fresh_days, datetime.now(timezone.utc),
    ):
        return "project_authorization_required"
    try:
        scope = parse_scope(binding.origin + binding.path_prefix)
    except ScopeError:
        return "project_scope_changed"
    return None if scope.contains(root_url) else "project_scope_changed"


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "audit_service", "ts": datetime.now(timezone.utc).isoformat()}


def _serialize_seeds(seeds: list[str]) -> list[str]:
    return [str(seed) for seed in seeds]


def _compact_pages(pages: list) -> list[dict]:
    compacted = []
    for page in pages[:10]:
        if not isinstance(page, dict):
            continue
        compacted.append(
            {
                "url": page.get("url"),
                "status_code": page.get("status_code"),
                "title": page.get("title"),
                "description": page.get("description"),
                "h1": page.get("h1"),
                "error": page.get("error"),
                **corpus_fields(page),
            }
        )
    return compacted


def _build_content_snapshot(compact_pages: list[dict]) -> str:
    """Текст для анализа Semantic: основной текст страниц, а при его отсутствии мета-поля. Тексты находок
    аудита в контент не входят: это сообщения приложения, а не содержимое сайта."""
    parts: list[str] = []
    for page in compact_pages:
        text = page.get("text")
        if text:
            parts.append(text)
            continue
        parts.extend(str(page.get(key) or "") for key in ("title", "description", "h1"))
    return "\n".join(part for part in parts if part).strip()


async def _enqueue_audit(
    *,
    payload: PublicAuditRequest | FullAuditRequest,
    row_cls: AuditModel,
    mode: str,
    audit_id: str | None = None,
    extra_options: dict | None = None,
    claim_token_hash: str | None = None,
) -> AuditQueuedResponse:
    audit_id = audit_id or str(uuid.uuid4())
    row_options = payload.options.model_dump()
    if mode == "public":
        # Лимиты публичного режима задаются здесь, а не клиентом: прямой вызов сервиса их не обходит.
        row_options = public_options(row_options)
    if extra_options:
        row_options.update(extra_options)
    now = datetime.now(timezone.utc)
    row_kwargs = {}
    if row_cls is CrawlResult:
        row_kwargs["crawled_at"] = now
    if claim_token_hash is not None and row_cls is PublicAuditResult:
        row_kwargs["claim_token_hash"] = claim_token_hash
    async with get_session() as session:
        row = row_cls(
            audit_id=audit_id,
            project_id=payload.project_id,
            root_url=str(payload.root_url),
            mode=mode,
            site_type_hint=payload.site_type_hint or "unknown",
            platform=payload.platform or "generic",
            seeds=_serialize_seeds(payload.seeds),
            status="queued",
            created_at=now,
            updated_at=now,
            summary={},
            findings=[],
            pages=[],
            options=row_options,
            **row_kwargs,
        )
        session.add(row)
        await session.commit()

    return AuditQueuedResponse(audit_id=audit_id, status="queued", mode=mode, project_id=payload.project_id)


@app.post("/audit/public", response_model=PublicAuditResponse)
async def start_public_audit(payload: PublicAuditRequest) -> PublicAuditResponse:
    # Токен показывается только в этом ответе; хранится его хэш (см. shared/projects/claims.py).
    claim_token = new_claim_token()
    queued = await _enqueue_audit(
        payload=payload,
        row_cls=PublicAuditResult,
        mode="public",
        claim_token_hash=hash_claim_token(claim_token),
    )
    return PublicAuditResponse(**queued.model_dump(), claim_token=claim_token)


@app.post("/audit/full", response_model=FullAuditResponse)
async def start_full_audit(payload: FullAuditRequest) -> FullAuditResponse:
    return FullAuditResponse(
        **(
            await _enqueue_audit(
                payload=payload,
                row_cls=CrawlResult,
                mode="full",
            )
        ).model_dump()
    )


async def _update_row(
    audit_id: str, row_cls, *, event: CrawlOutcome | None = None, run_token: str | None = None, **values,
) -> bool:
    """Обновляет строку задания. С `event` событие CrawlCompleted попадает в outbox той же транзакции.

    С `run_token` запись допускается только запуску, который держит задание (см. recovery.py).
    """
    async with get_session() as session:
        res = await session.execute(select(row_cls).where(row_cls.audit_id == audit_id).with_for_update())
        row = res.scalar_one_or_none()
        if row is None or row.status in FINAL_STATUSES:
            return False
        if run_token is not None and not lease_held(row.options, run_token):
            return False
        if row_cls is CrawlResult and "pages" in values:
            values["pages"] = attach_page_evidence(
                values["pages"], audit_id=audit_id, project_id=row.project_id,
                recorded_at=datetime.now(timezone.utc).isoformat(),
            )
        for name, value in values.items():
            setattr(row, name, value)
        row.updated_at = datetime.now(timezone.utc)
        if event is not None:
            await session.flush()
            await session.run_sync(enqueue_crawl_completed, event)
        await session.commit()
    return True


def _progress_writer(audit_id: str, row_cls, run_token: str | None = None):
    """Запись этапа и счётчиков в строку задания. Частые обновления одного этапа прореживаются."""
    state = {"stage": None, "at": 0.0}

    async def _write(stage: str, **counters) -> None:
        now = time.monotonic()
        if stage == state["stage"] and now - state["at"] < _PROGRESS_MIN_INTERVAL_S:
            return
        state.update(stage=stage, at=now)
        async with get_session() as session:
            res = await session.execute(select(row_cls).where(row_cls.audit_id == audit_id).with_for_update())
            row = res.scalar_one_or_none()
            if row is None or row.status != "running":
                raise asyncio.CancelledError
            if run_token is not None and not lease_held(row.options, run_token):
                raise LeaseLost(audit_id)
            row.summary = {**(row.summary or {}), "progress": {"stage": stage, **counters}}
            row.updated_at = datetime.now(timezone.utc)
            await session.commit()

    return _write


async def _finalize(
    audit_id: str, row_cls, status: str, summary: dict, *,
    event: CrawlOutcome | None = None, run_token: str | None = None, **extra,
) -> bool:
    return await _update_row(audit_id, row_cls, event=event, run_token=run_token, status=status, summary=summary, **extra)


@dataclass
class _Run:
    """Состояние одного запуска задания в этом процессе. Токен есть только у полных аудитов."""

    audit_id: str
    row_cls: AuditModel
    lease: RunLease | None
    claimed: bool = False

    @property
    def token(self) -> str | None:
        return None if self.lease is None else self.lease.token


async def _execute(run: _Run, runner: AuditRunner) -> dict | None:
    slot = _public_slots() if run.lease is None else None
    if slot is not None:
        await slot.acquire()
    try:
        run.claimed = await _claim_queued_audit(run.audit_id, run.row_cls, run.token)
        if not run.claimed:
            return None
        writer = _progress_writer(run.audit_id, run.row_cls, run.token)
        await writer("starting")
        job = runner(audit_id=run.audit_id, on_progress=writer)
        if run.lease is None:
            # Жёсткая граница времени публичного задания; бюджет внутри пайплайна заканчивается раньше.
            return await asyncio.wait_for(job, PUBLIC_JOB_DEADLINE_S)
        return await asyncio.wait_for(run_with_lease(job, run.lease), settings.full_audit_deadline_s)
    finally:
        if slot is not None:
            slot.release()


async def _on_cancelled(run: _Run) -> None:
    if not run.claimed:
        return
    if run.lease is None:
        await _finalize(run.audit_id, run.row_cls, "failed", {"error_code": "interrupted"})
    else:
        # Остановка сервиса: полный аудит не теряется, а возвращается в очередь (ТЗ §7.2).
        await run.lease.release_for_restart()


async def _run_audit_background(
    *,
    audit_id: str,
    row_cls: AuditModel,
    runner: AuditRunner,
) -> None:
    lease = None if row_cls is PublicAuditResult else RunLease(audit_id, new_run_token(), get_session)
    run = _Run(audit_id, row_cls, lease)
    try:
        result = await _execute(run, runner)
    except asyncio.CancelledError:
        await _on_cancelled(run)
        return
    except LeaseLost:
        logger.warning("Audit lease lost; worker stopped without writing", extra={"audit_id": audit_id})
        return
    except asyncio.TimeoutError:
        if not run.claimed:
            raise
        await _finalize(audit_id, row_cls, "failed", {"error_code": "deadline_exceeded"}, run_token=run.token)
        return
    except Exception:
        if not run.claimed:
            raise
        # Текст исключения может содержать внутренние адреса и пути: наружу идёт только код.
        logger.exception("Audit failed", extra={"audit_id": audit_id})
        await _finalize(audit_id, row_cls, "failed", {"error_code": "internal_error"}, run_token=run.token)
        return
    if result is not None:
        await _save_result(run, result)


async def _save_result(run: _Run, result: dict) -> None:
    outcome = result.get("outcome", "completed")
    if outcome not in FINAL_STATUSES:
        outcome = "completed"
    extra = {"crawled_at": datetime.now(timezone.utc)} if run.row_cls is CrawlResult else {}
    summary = {**result["summary"], "progress": {"stage": "done"}}
    compact_pages = _compact_pages(result["pages"])
    completed = CrawlOutcome(
        audit_id=run.audit_id,
        project_id=result.get("project_id"),
        root_url=result["root_url"],
        mode=result.get("mode", "public"),
        summary=result["summary"],
        pages=compact_pages,
        content_text=_build_content_snapshot(compact_pages),
    )
    event = completed if outcome in ("completed", "partial") else None
    save = dict(findings=result["findings"], pages=result["pages"], run_token=run.token, **extra)
    try:
        # Итог и событие CrawlCompleted сохраняются одной транзакцией (outbox); отправляет relay.
        saved = await _finalize(run.audit_id, run.row_cls, outcome, summary, event=event, **save)
    except Exception:
        if event is None:
            raise
        # Событие не должно стоить результата: невалидное событие логируется, итог аудита сохраняется без него.
        logger.exception("CrawlCompleted could not be queued; saving the audit result without it",
                         extra={"audit_id": run.audit_id})
        saved = await _finalize(run.audit_id, run.row_cls, outcome, summary, **save)
    if not saved:
        logger.warning("Audit result was not saved: the job is no longer held by this worker",
                       extra={"audit_id": run.audit_id})


async def _get_audit_row(audit_id: str) -> PublicAuditResult | CrawlResult | None:
    async with get_session() as session:
        public_res = await session.execute(select(PublicAuditResult).where(PublicAuditResult.audit_id == audit_id))
        row = public_res.scalar_one_or_none()
        if row is not None:
            return row

        full_res = await session.execute(select(CrawlResult).where(CrawlResult.audit_id == audit_id))
        return full_res.scalar_one_or_none()


def _queued_view(row: PublicAuditResult | CrawlResult) -> AuditQueuedResponse:
    return AuditQueuedResponse(audit_id=row.audit_id, status=row.status, mode=row.mode, project_id=row.project_id)


async def queue_full_audit_for_task_created(
    *,
    task_id: str,
    project_id: str,
    root_url: str,
    task_type: str,
    metadata: dict | None = None,
    correlation_id: str | None = None,
) -> AuditQueuedResponse:
    audit_id = f"task-{task_id}"
    existing = await _get_audit_row(audit_id)
    if existing is not None:
        return _queued_view(existing)

    payload = FullAuditRequest(
        project_id=project_id,
        root_url=root_url,
        site_type_hint="unknown",
        platform=str((metadata or {}).get("platform") or "generic"),
        seeds=[str(seed) for seed in ((metadata or {}).get("seed_urls") or []) if seed],
    )
    try:
        return await _enqueue_audit(
            payload=payload,
            row_cls=CrawlResult,
            mode="full",
            audit_id=audit_id,
            extra_options={
                "trigger": "task_created",
                "source_task_id": task_id,
                "source_task_type": task_type,
                "correlation_id": correlation_id,
            },
        )
    except IntegrityError:
        # Параллельная доставка того же TaskCreated успела раньше: ключ `task-{id}` уникален в БД.
        existing = await _get_audit_row(audit_id)
        if existing is None:
            raise
        return _queued_view(existing)


async def _get_public_row(audit_id: str) -> PublicAuditResult:
    async with get_session() as session:
        res = await session.execute(select(PublicAuditResult).where(PublicAuditResult.audit_id == audit_id))
        row = res.scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="audit_not_found")
    if is_expired(row.created_at):
        raise HTTPException(status_code=410, detail="audit_expired")
    return row


@app.get("/public/audit/{audit_id}")
async def get_public_audit(audit_id: str) -> dict:
    """Безопасный статус и отчёт публичного аудита. Полные аудиты через этот путь недоступны."""
    return build_public_view(await _get_public_row(audit_id))


@app.post("/public/audit/{audit_id}/cancel")
async def cancel_public_audit(audit_id: str) -> dict:
    row = await _get_public_row(audit_id)
    if row.status in FINAL_STATUSES:
        return build_public_view(row)
    cancelled = await _finalize(audit_id, PublicAuditResult, "cancelled", {"error_code": "cancelled"})
    task = _JOBS.get(audit_id)
    if cancelled and task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return build_public_view(await _get_public_row(audit_id))


def _schedule_error(error: scheduling.ScheduleError) -> HTTPException:
    return HTTPException(status_code=404 if str(error) == "project_not_found" else 422, detail=str(error))


@app.put("/audit/schedules/{project_id}")
async def put_crawl_schedule(project_id: str, payload: ScheduleRequest) -> dict:
    """Задаёт расписание плановых полных обходов проекта (ТЗ §7.2). Служба внутренняя, как и остальные `/audit`."""
    try:
        row = await schedule_runner.put_schedule(
            get_session, project_id, cron=payload.cron, timezone_name=payload.timezone,
            enabled=payload.enabled, catch_up=payload.catch_up)
    except scheduling.ScheduleError as error:
        raise _schedule_error(error) from None
    return schedule_runner.public_view(row)


@app.get("/audit/schedules/{project_id}")
async def get_crawl_schedule(project_id: str) -> dict:
    row = await schedule_runner.get_schedule(get_session, project_id)
    if row is None:
        raise HTTPException(status_code=404, detail="schedule_not_found")
    return schedule_runner.public_view(row)


@app.delete("/audit/schedules/{project_id}")
async def delete_crawl_schedule(project_id: str) -> dict:
    if not await schedule_runner.delete_schedule(get_session, project_id):
        raise HTTPException(status_code=404, detail="schedule_not_found")
    return {"project_id": project_id, "deleted": True}


@app.get("/audit/{audit_id}/pages")
async def list_audit_pages(audit_id: str, offset: int = Query(0, ge=0, le=1_000_000),
                           limit: int = Query(50, ge=1, le=page_views.MAX_LIMIT),
                           page_filter: page_views.PageFilter = Query("all", alias="filter")) -> dict:
    """Лёгкие строки страниц полного аудита: без HTML и ссылок, постранично (AL-17)."""
    async with get_session() as session:
        result = await page_views.list_pages(session, audit_id, offset=offset, limit=limit, page_filter=page_filter)
    if result is None:
        raise HTTPException(status_code=404, detail="audit_not_found")
    return result


@app.get("/audit/{audit_id}/evidence")
async def get_page_evidence(audit_id: str, url: str = Query(min_length=1, max_length=2048)) -> dict:
    async with get_session() as session:
        result = await page_views.get_evidence(session, audit_id, url)
    if result is None:
        raise HTTPException(status_code=404, detail="audit_not_found")
    if isinstance(result, str):
        raise HTTPException(status_code=404, detail=result)
    return result


@app.get("/audit/{audit_id}", response_model=AuditStatusResponse)
async def get_audit_status(audit_id: str) -> AuditStatusResponse:
    row = await _get_audit_row(audit_id)
    if row is None:
        raise HTTPException(status_code=404, detail="audit_not_found")

    return AuditStatusResponse(
        audit_id=row.audit_id,
        project_id=row.project_id,
        root_url=row.root_url,
        mode=row.mode,
        status=row.status,
        summary=row.summary or {},
        findings=row.findings or [],
        top_findings=select_top_findings(row.findings or []),
        pages=row.pages or [],
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@app.exception_handler(ValueError)
async def value_error_handler(_, exc: ValueError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("services.audit_service.main:app", host="0.0.0.0", port=settings.port, reload=False)
