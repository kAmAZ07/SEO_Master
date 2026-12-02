"""CrawlCompleted: запись события в outbox той же транзакции, что и итог обхода (AL-11, ТЗ §15.1).

Раньше событие отправлялось в RabbitMQ уже после коммита результата: падение между ними теряло его,
и Semantic не получал текст для анализа. Теперь `enqueue_crawl_completed` вызывается внутри транзакции,
которая сохраняет итог аудита; брокеру событие отдаёт relay.
"""
from dataclasses import dataclass
from datetime import datetime, timezone

from pydantic import BaseModel
from sqlalchemy.orm import Session

from services.event_envelope import EnvelopeDraft
from services.event_outbox import publish_event

PRODUCER = "audit"


class CrawlCompletedPayload(BaseModel):
    audit_id: str
    project_id: str | None = None
    root_url: str
    mode: str
    summary: dict
    pages: list[dict] = []
    content_text: str = ""


@dataclass(frozen=True)
class CrawlOutcome:
    """Итог обхода, о котором нужно сообщить потребителям."""

    audit_id: str
    project_id: str | None
    root_url: str
    mode: str
    summary: dict
    pages: list[dict]
    content_text: str


def enqueue_crawl_completed(session: Session, outcome: CrawlOutcome) -> dict:
    """Кладёт CrawlCompleted в outbox текущей транзакции. Коммит за вызывающим.

    Один аудит даёт одно событие: повторная запись того же `audit_id` не создаёт второе сообщение."""
    payload = CrawlCompletedPayload(**outcome.__dict__)
    draft = EnvelopeDraft(
        event_type="CrawlCompleted", aggregate_id=outcome.audit_id, project_id=outcome.project_id,
        payload=payload.model_dump(), occurred_at=datetime.now(timezone.utc),
    )
    return publish_event(session, PRODUCER, draft)
