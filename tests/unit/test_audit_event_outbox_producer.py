"""AL-11: Audit кладёт CrawlCompleted в outbox итоговой транзакции (services/audit_service/events/crawl_completed.py)."""
from services.audit_service.events import crawl_completed as module
from services.audit_service.events.crawl_completed import CrawlOutcome, enqueue_crawl_completed

PROJECT = "11111111-1111-4111-8111-111111111111"


def test_draft_is_keyed_by_audit_and_carries_content(monkeypatch):
    seen = []
    monkeypatch.setattr(module, "publish_event", lambda s, p, d: seen.append((s, p, d)) or {})
    session = object()
    enqueue_crawl_completed(session, CrawlOutcome(
        "audit-1", PROJECT, "https://e.test/", "full", {"pages": 2}, [{"url": "https://e.test/"}], "текст"))
    (got, producer, draft), = seen
    assert got is session and producer == "audit"
    assert draft.event_type == "CrawlCompleted" and draft.aggregate_id == "audit-1" and draft.project_id == PROJECT
    assert draft.payload["content_text"] == "текст" and draft.payload["summary"] == {"pages": 2}
    assert draft.payload["pages"] == [{"url": "https://e.test/"}]


def test_project_may_be_absent_for_public_audit(monkeypatch):
    seen = []
    monkeypatch.setattr(module, "publish_event", lambda s, p, d: seen.append(d) or {})
    enqueue_crawl_completed(object(), CrawlOutcome("audit-2", None, "https://e.test/", "quick", {}, [], ""))
    assert seen[0].project_id is None and seen[0].aggregate_id == "audit-2"
