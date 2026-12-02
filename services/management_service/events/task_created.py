"""TaskCreated: запись в outbox той же транзакции, что создаёт задачу (AL-11, ТЗ §15.1).

Раньше событие уходило в RabbitMQ после коммита задачи: падение между ними теряло его, и аудит по
задаче не запускался. Теперь `enqueue_task_created` вызывается до коммита, и задача с событием
фиксируются вместе либо не фиксируются вовсе. Брокеру событие отдаёт relay.
"""
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from services.event_envelope import EnvelopeDraft
from services.event_outbox import publish_event

PRODUCER = "management"


class TaskCreatedPayload(BaseModel):
    task_id: str
    project_id: str
    task_type: str
    url: str
    metadata: Dict[str, Any] = Field(default_factory=dict)
    correlation_id: Optional[str] = None


def enqueue_task_created(
    db: Session,
    task_id: str,
    project_id: str,
    task_type: Any,
    url: str,
    metadata: Optional[Dict[str, Any]] = None,
    correlation_id: Optional[str] = None,
) -> dict:
    """Кладёт TaskCreated в outbox текущей транзакции. Коммит остаётся за вызывающим.

    Одна задача даёт одно событие: повторный вызов для того же `task_id` второго сообщения не создаёт."""
    task_type_value = task_type.value if hasattr(task_type, "value") else str(task_type)
    payload = TaskCreatedPayload(
        task_id=task_id, project_id=project_id, task_type=task_type_value, url=url,
        metadata=metadata or {}, correlation_id=correlation_id,
    )
    draft = EnvelopeDraft(
        event_type="TaskCreated", aggregate_id=task_id, project_id=project_id,
        payload=payload.model_dump(), occurred_at=datetime.now(timezone.utc), correlation_id=correlation_id,
    )
    return publish_event(db, PRODUCER, draft)
