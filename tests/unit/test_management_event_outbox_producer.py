"""AL-11: Management кладёт TaskCreated в outbox транзакции задачи (services/management_service/events/task_created.py)."""
import enum

from services.management_service.events import task_created as module
from services.management_service.events.task_created import enqueue_task_created

PROJECT = "11111111-1111-4111-8111-111111111111"


class Kind(enum.Enum):
    audit = "audit"


def test_draft_is_keyed_by_task_and_serialises_enum(monkeypatch):
    seen = []
    monkeypatch.setattr(module, "publish_event", lambda s, p, d: seen.append((s, p, d)) or {})
    db = object()
    enqueue_task_created(db, "task-1", PROJECT, Kind.audit, "https://e.test/", {"k": 1}, "corr-1")
    (got, producer, draft), = seen
    assert got is db and producer == "management"
    assert draft.event_type == "TaskCreated" and draft.aggregate_id == "task-1" and draft.project_id == PROJECT
    assert draft.payload["task_type"] == "audit" and draft.payload["metadata"] == {"k": 1}
    assert draft.correlation_id == "corr-1"


def test_metadata_defaults_to_empty(monkeypatch):
    seen = []
    monkeypatch.setattr(module, "publish_event", lambda s, p, d: seen.append(d) or {})
    enqueue_task_created(object(), "task-2", PROJECT, "audit", "https://e.test/")
    assert seen[0].payload["metadata"] == {}
