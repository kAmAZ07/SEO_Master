"""AL-11: inbox потребителя без БД (общий код services/event_inbox.py).

Поведение на настоящем PostgreSQL (дубль, параллельная доставка, откат) проверяет
tests/integration/test_event_outbox_postgres.py. Файл исполняется в профиле services/semantic_service.
"""
import asyncio
import json
from datetime import datetime, timezone

import pytest

from services import event_guard, event_inbox, event_resilience
from services.event_breaker import Decision
from services.event_envelope import EnvelopeDraft, build_envelope
from services.event_resilience import ResilientConsumerConfig

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
PROJECT = "11111111-1111-4111-8111-111111111111"
CONFIG = ResilientConsumerConfig("unit-consumer", "unit.queue", "audit.crawl.completed")


def crawl_envelope():
    return build_envelope(EnvelopeDraft(
        "CrawlCompleted", "a1", {"audit_id": "a1", "root_url": "https://e.test/", "mode": "full", "summary": {}},
        NOW, project_id=PROJECT))


class Message:
    def __init__(self, body, headers=None):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = headers or {}
        self.routing_key = "audit.crawl.completed"
        self.delivery_tag = 1
        self.actions = []

    async def ack(self):
        self.actions.append("ack")

    async def reject(self, requeue=False):
        self.actions.append(f"reject:{requeue}")


@pytest.fixture
def tracking(monkeypatch):
    log = []

    async def record(name, *_a, **_k):
        log.append(name)

    async def admitted(_config):
        return Decision(True, "closed", 0.0)

    async def outcome(_config, ok):
        log.append("circuit_ok" if ok else "circuit_failure")

    async def failure(*_a, **_k):
        log.append("record_failure")
        return 1

    async def retry(*_a, **_k):
        log.append("retry")
        return True

    async def delayed(*_a, **_k):
        log.append("defer")
        return True

    monkeypatch.setattr(event_guard, "circuit_decision", admitted)
    monkeypatch.setattr(event_guard, "record_outcome", outcome)
    monkeypatch.setattr(event_resilience, "_buffer_event", lambda *_a, **_k: record("buffer"))
    monkeypatch.setattr(event_resilience, "_record_failure_safely", failure)
    monkeypatch.setattr(event_resilience, "_record_failure_sync_safely", failure)
    monkeypatch.setattr(event_resilience, "_publish_retry", retry)
    monkeypatch.setattr(event_resilience, "_publish_delayed", delayed)
    monkeypatch.setattr(event_resilience, "_record_invalid_message", lambda m, *_a: _invalid(m, log))
    monkeypatch.setattr(event_resilience, "_record_invalid_message_sync", lambda m, *_a: _invalid(m, log))
    return log


async def _invalid(msg, log):
    log.append("invalid")
    await msg.reject(requeue=False)


class FakeSession:
    def __init__(self, journal):
        self.journal = journal

    async def run_sync(self, function, *args):
        return function(self, *args)

    async def commit(self):
        self.journal.append("commit")


def async_factory(journal):
    class Factory:
        async def __aenter__(self):
            return FakeSession(journal)

        async def __aexit__(self, *_):
            return False

    return Factory


def test_claim_inbox_runs_insert_then_resolves_failed_events_only_when_claimed():
    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class Db:
        def __init__(self, inserted):
            self.inserted = inserted
            self.sql = []

        def execute(self, statement, params):
            self.sql.append(str(statement))
            return Result(1 if self.inserted and "INSERT" in str(statement) else None)

    first, duplicate = Db(True), Db(False)
    assert event_inbox.claim_inbox(first, CONFIG, "e1", "CrawlCompleted", {"a": 1}, {}) is True
    assert event_inbox.claim_inbox(duplicate, CONFIG, "e1", "CrawlCompleted", {"a": 1}, {}) is False
    assert len(first.sql) == 2 and "failed_events" in first.sql[1]
    assert len(duplicate.sql) == 1 and "ON CONFLICT" in duplicate.sql[0]


def run_async(msg, handler, journal, expected=("CrawlCompleted",)):
    return asyncio.run(event_inbox.process_inbox_message(
        msg, config=CONFIG, session_factory=async_factory(journal), handler=handler, expected_event_names=expected))


def patch_claim(monkeypatch, results):
    calls = []

    def claim(_s, _config, event_id, *_a):
        calls.append(event_id)
        return results.pop(0)

    monkeypatch.setattr(event_inbox, "claim_inbox", claim)
    return calls


def test_first_delivery_runs_handler_commits_then_acks(monkeypatch, tracking):
    journal = []
    patch_claim(monkeypatch, [True])
    msg = Message(crawl_envelope())

    async def handler(session, event):
        journal.append(f"handler:{event['payload']['audit_id']}")

    run_async(msg, handler, journal)
    assert journal == ["handler:a1", "commit"]
    assert msg.actions == ["ack"] and "circuit_ok" in tracking


def test_duplicate_delivery_skips_handler_but_still_acks(monkeypatch, tracking):
    journal = []
    patch_claim(monkeypatch, [False])
    msg = Message(crawl_envelope())

    async def handler(*_a):
        raise AssertionError("дубль не должен выполнять эффект")

    run_async(msg, handler, journal)
    assert journal == ["commit"] and msg.actions == ["ack"]


def test_handler_error_never_commits_and_goes_to_retry(monkeypatch, tracking):
    journal = []
    patch_claim(monkeypatch, [True])
    msg = Message(crawl_envelope())

    async def handler(*_a):
        raise RuntimeError("effect failed")

    run_async(msg, handler, journal)
    assert "commit" not in journal and msg.actions == []
    assert tracking[:3] == ["record_failure", "circuit_failure", "buffer"] and "retry" in tracking


def test_error_without_retry_budget_rejects_to_dlq(monkeypatch, tracking):
    async def no_retry(*_a, **_k):
        return False

    monkeypatch.setattr(event_resilience, "_publish_retry", no_retry)
    patch_claim(monkeypatch, [True])
    msg = Message(crawl_envelope())

    async def handler(*_a):
        raise RuntimeError("x")

    run_async(msg, handler, [])
    assert msg.actions == ["reject:False"]


def test_other_event_type_is_acked_without_touching_db(monkeypatch, tracking):
    calls = patch_claim(monkeypatch, [])
    msg = Message(crawl_envelope())

    async def handler(*_a):
        raise AssertionError("чужое событие")

    run_async(msg, handler, [], expected=("TaskCreated",))
    assert msg.actions == ["ack"] and calls == []


@pytest.mark.parametrize("body", [
    b"not json",
    json.dumps({**crawl_envelope(), "event_id": "bad"}).encode(),
    json.dumps({**crawl_envelope(), "event_version": 9}).encode(),
])
def test_invalid_message_is_recorded_and_rejected(monkeypatch, tracking, body):
    calls = patch_claim(monkeypatch, [])
    msg = Message(body)

    async def handler(*_a):
        raise AssertionError("невалидный конверт")

    run_async(msg, handler, [], expected=None)
    assert "invalid" in tracking and msg.actions == ["reject:False"] and calls == []


def test_open_circuit_defers_without_processing_and_without_spending_an_attempt(monkeypatch, tracking):
    async def opened(_config):
        return Decision(False, "open", 25.0)

    monkeypatch.setattr(event_guard, "circuit_decision", opened)
    calls = patch_claim(monkeypatch, [])
    msg = Message(crawl_envelope())

    async def handler(*_a):
        raise AssertionError("breaker открыт")

    run_async(msg, handler, [])
    assert tracking == ["defer"] and calls == []
    assert "record_failure" not in tracking and "circuit_failure" not in tracking


def test_legacy_message_is_still_processed(monkeypatch, tracking):
    journal = []
    patch_claim(monkeypatch, [True])
    msg = Message({"event_id": "legacy-1", "event_name": "CrawlCompleted", "audit_id": "a1"})

    async def handler(_s, event):
        journal.append(event["audit_id"])

    run_async(msg, handler, journal)
    assert journal == ["a1", "commit"] and msg.actions == ["ack"]


class SyncDb:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def commit(self):
        self.log.append("commit")

    def rollback(self):
        self.log.append("rollback")


def run_sync_consumer(msg, handler, log):
    return asyncio.run(event_inbox.process_inbox_message_sync(
        msg, config=CONFIG, session_factory=lambda: SyncDb(log), handler=handler, expected_event_names=("CrawlCompleted",)))


def test_sync_first_delivery_commits_and_acks(monkeypatch, tracking):
    log = []
    patch_claim(monkeypatch, [True])
    msg = Message(crawl_envelope())
    run_sync_consumer(msg, lambda db, event: log.append("handler"), log)
    assert log == ["handler", "commit"] and msg.actions == ["ack"]


def test_sync_duplicate_skips_handler(monkeypatch, tracking):
    log = []
    patch_claim(monkeypatch, [False])
    msg = Message(crawl_envelope())
    run_sync_consumer(msg, lambda db, event: log.append("handler"), log)
    assert log == ["commit"] and msg.actions == ["ack"]


def test_sync_handler_error_rolls_back_and_retries(monkeypatch, tracking):
    log = []
    patch_claim(monkeypatch, [True])
    msg = Message(crawl_envelope())

    def handler(db, event):
        raise RuntimeError("x")

    run_sync_consumer(msg, handler, log)
    assert log == ["rollback"] and msg.actions == [] and "retry" in tracking
