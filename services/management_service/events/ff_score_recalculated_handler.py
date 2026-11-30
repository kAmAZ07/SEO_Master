from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from services.management_service.db.models import Task, Project
from services.management_service.score_contract import parse_score_event
from config.logging_config import get_logger

logger = get_logger(__name__)


def _parse_moment(value: object) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _is_stale(meta: Optional[Dict[str, Any]], occurred_at: Optional[datetime]) -> bool:
    """Событие старше уже применённого: при доставке не по порядку оно не затирает свежий балл."""
    applied = _parse_moment((meta or {}).get("ffscore_event_at"))
    return occurred_at is not None and applied is not None and occurred_at < applied


def handle_ff_score_recalculated_event(
    db: Session,
    event: Dict[str, Any],
    correlation_id: Optional[str] = None,
    commit: bool = True,
) -> Dict[str, Any]:
    """`commit=False` оставляет коммит транзакции inbox: эффект и запись о доставке фиксируются вместе."""
    # Проверка до query/add/commit: невалидное событие не меняет состояние.
    observation = parse_score_event(event)
    project_id = observation.project_id
    ff_score = observation.ff_score
    eeat_score = observation.eeat_score
    stamp = datetime.now(timezone.utc).isoformat()
    occurred_at = _parse_moment(event.get("occurred_at")) if isinstance(event, dict) else None
    # Без момента события (прежний формат) отметка порядка не обновляется и не стирается.
    order_meta = {"ffscore_event_at": occurred_at.isoformat()} if occurred_at is not None else {}
    score_meta = {
        "ffscore": ff_score,
        "ffscore_status": observation.status,
        "ffscore_formula_version": observation.formula_version,
        "ffscore_updated_at": stamp,
        **order_meta,
    }
    if observation.eeat_present:
        score_meta.update(eeat_score=eeat_score, eeat_status=observation.eeat_status)

    updated_tasks = 0
    updated_project = False

    project = db.query(Project).filter(Project.id == project_id).first()
    if project and not _is_stale(project.meta, occurred_at):
        project.meta = {
            **(project.meta or {}),
            **score_meta,
        }
        db.add(project)
        updated_project = True

    tasks = db.query(Task).filter(Task.project_id == project_id).order_by(Task.id.asc()).populate_existing().with_for_update().all()
    for task in tasks:
        if _is_stale(task.meta, occurred_at):
            continue
        # Новое insufficient_data должно удалить устаревший полный балл.
        # Новый dict также нужен для отслеживания JSONB SQLAlchemy.
        meta = {
            **(task.meta or {}),
            "current_ffscore": ff_score,
            "ffscore_status": observation.status,
            "ffscore_formula_version": observation.formula_version,
            "ffscore_updated_at": stamp,
            **order_meta,
        }
        if observation.eeat_present:
            meta.update(current_eeat=eeat_score, eeat_status=observation.eeat_status)
        task.meta = meta
        if hasattr(task, "calculate_priority"):
            task.calculate_priority()
        db.add(task)
        updated_tasks += 1

    if commit and (updated_tasks or updated_project):
        db.commit()

    logger.info(
        "FFScoreRecalculated event handled",
        extra={
            "project_id": project_id,
            "ff_score": ff_score,
            "eeat_score": eeat_score,
            "correlation_id": correlation_id,
            "updated_tasks": updated_tasks,
            "updated_project": updated_project,
        },
    )

    return {
        "project_id": project_id,
        "ff_score": ff_score,
        "status": observation.status,
        "formula_version": observation.formula_version,
        "eeat_score": eeat_score,
        "updated_tasks": updated_tasks,
        "updated_project": updated_project,
    }

