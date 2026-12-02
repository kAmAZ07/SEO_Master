"""AL-11: relay и правила outbox без БД (общий код services/event_relay.py, services/event_outbox.py).

Работа с PostgreSQL проверяется в tests/integration/test_event_outbox_postgres.py. Файл исполняется
в профиле services/semantic_service: он владеет общей библиотекой событий вместе с остальными сервисами.
"""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import aio_pika
import pytest

from services import event_relay
from services.event_envelope import EnvelopeDraft, build_envelope
from services.event_outbox import (
    OutboxError,
    OutboxEvent,
    backoff_seconds,
    claim_event,
    enqueue_event,
    finish_event,
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
PROJECT = "11111111-1111-4111-8111-111111111111"


def envelope():
    return build_envelope(EnvelopeDraft(
        "TaskCreated", "t1", {"task_id": "t1", "project_id": PROJECT, "task_type": "audit", "url": "https://e.test/"},
        NOW, project_id=PROJECT))


def outbox_event(attempt=1):
    return OutboxEvent(uuid.uuid4(), uuid.uuid4(), "management.task.created", envelope(), attempt)


class ExplodingSession:
    def execute(self, *_a, **_k):
        raise AssertionError("БД не должна вызываться")


def test_backoff_doubles_and_is_capped():
    assert [backoff_seconds(n) for n in (1, 2, 3, 8, 9, 10, 50)] == [2, 4, 8, 256, 300, 300, 300]


def test_enqueue_rejects_invalid_and_legacy_envelopes_before_any_sql():
    session = ExplodingSession()
    with pytest.raises(OutboxError) as bad:
        enqueue_event(session, "management", {**envelope(), "event_id": "x"})
    assert bad.value.code == "envelope_invalid:uuid_invalid"
    with pytest.raises(OutboxError) as legacy:
        enqueue_event(session, "management", {"event_id": "e1", "event_name": "TaskCreated", "task_id": "t"})
    assert legacy.value.code == "envelope_legacy_rejected"


@pytest.mark.parametrize("now, lease", [
    (datetime(2026, 11, 30), 60), (NOW, 29), (NOW, 301),
])
def test_claim_rejects_naive_clock_and_out_of_range_lease(now, lease):
    with pytest.raises(OutboxError) as caught:
        claim_event(ExplodingSession(), now=now, lease_seconds=lease)
    assert caught.value.code == "lease_invalid"


def test_finish_rejects_unknown_error_code():
    with pytest.raises(OutboxError) as caught:
        finish_event(ExplodingSession(), outbox_event(), now=NOW, error_code="boom")
    assert caught.value.code == "error_code_invalid"


@pytest.mark.parametrize("exc, code", [
    (asyncio.TimeoutError(), "publisher_timeout"),
    (aio_pika.exceptions.DeliveryError(None, None), "publisher_rejected"),
    (ConnectionError("x"), "publisher_unavailable"),
])
def test_error_code_for(exc, code):
    assert event_relay.error_code_for(exc) == code


class Store:
    """Минимальная замена outbox: очередь событий и журнал отметок."""

    def __init__(self, events, lose_lease=False):
        self.queue = list(events)
        self.marks = []
        self.lose_lease = lose_lease

    def install(self, monkeypatch):
        monkeypatch.setattr(event_relay, "claim_event", lambda _s, now: self.queue.pop(0) if self.queue else None)

        def finish(_s, event, now, error_code=None):
            self.marks.append((event.event_id, error_code))
            return not self.lose_lease

        monkeypatch.setattr(event_relay, "finish_event", finish)


async def run_db(function):
    return function(None)


def drain(publish, **kwargs):
    return asyncio.run(event_relay.drain_outbox(run_db, publish, clock=lambda: NOW, **kwargs))


def test_drain_publishes_and_marks_each_event(monkeypatch):
    events = [outbox_event(), outbox_event()]
    store = Store(events)
    store.install(monkeypatch)
    sent = []

    async def publish(event):
        sent.append(event.event_id)

    assert drain(publish) == {"published": 2, "failed": 0, "stale_lease": 0}
    assert sent == [e.event_id for e in events]
    assert store.marks == [(e.event_id, None) for e in events]


def test_failed_publish_is_marked_with_error_code_and_loop_continues(monkeypatch):
    first, second = outbox_event(), outbox_event()
    store = Store([first, second])
    store.install(monkeypatch)

    async def publish(event):
        if event is first:
            raise ConnectionError("broker down")

    assert drain(publish) == {"published": 1, "failed": 1, "stale_lease": 0}
    assert store.marks == [(first.event_id, "publisher_unavailable"), (second.event_id, None)]


def test_publish_timeout_is_marked_as_timeout(monkeypatch):
    event = outbox_event()
    store = Store([event])
    store.install(monkeypatch)

    async def publish(_event):
        await asyncio.sleep(5)

    result = drain(publish, limits=event_relay.DrainLimits(publish_timeout_seconds=0.01))
    assert result["failed"] == 1 and store.marks == [(event.event_id, "publisher_timeout")]


def test_lost_lease_is_counted_and_not_reported_as_published(monkeypatch):
    store = Store([outbox_event()], lose_lease=True)
    store.install(monkeypatch)

    async def publish(_event):
        return None

    assert drain(publish) == {"published": 0, "failed": 0, "stale_lease": 1}


def test_drain_respects_max_events(monkeypatch):
    store = Store([outbox_event() for _ in range(5)])
    store.install(monkeypatch)

    async def publish(_event):
        return None

    assert drain(publish, limits=event_relay.DrainLimits(max_events=3))["published"] == 3
    assert len(store.queue) == 2


def test_drain_on_empty_outbox_does_nothing(monkeypatch):
    Store([]).install(monkeypatch)

    async def publish(_event):
        raise AssertionError("нечего отправлять")

    assert drain(publish) == {"published": 0, "failed": 0, "stale_lease": 0}


class FakePublisher:
    def __init__(self):
        self.closed = False
        self.publish = None

    async def close(self):
        self.closed = True


def test_run_relay_survives_db_failure_and_closes_publisher_on_stop(monkeypatch):
    calls = []

    async def failing_drain(_run_db, _publish, **_k):
        calls.append(1)
        raise ConnectionError("db down")

    monkeypatch.setattr(event_relay, "drain_outbox", failing_drain)
    monkeypatch.setattr(event_relay, "FAILURE_PAUSE_SECONDS", 0.01)
    publisher = FakePublisher()
    publisher.publish = lambda _e: None

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(event_relay.run_relay(run_db, publisher, stop, poll_seconds=0.01))
        await asyncio.sleep(0.1)
        assert not task.done(), "relay не должен завершаться из-за ошибки БД"
        await event_relay.stop_relay(task, stop)

    asyncio.run(scenario())
    assert len(calls) >= 2 and publisher.closed


def test_start_relay_without_broker_url_keeps_events_pending():
    async def scenario():
        task, stop = event_relay.start_relay(run_db, None)
        assert task is None and not stop.is_set()
        await event_relay.stop_relay(task, stop)
        assert stop.is_set()

    asyncio.run(scenario())


def test_stop_relay_accepts_nothing():
    asyncio.run(event_relay.stop_relay(None, None))


def test_sync_db_runner_commits_result_and_rolls_back_on_error():
    class Session:
        def __init__(self):
            self.log = []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def commit(self):
            self.log.append("commit")

        def rollback(self):
            self.log.append("rollback")

    sessions = []

    def factory():
        sessions.append(Session())
        return sessions[-1]

    runner = event_relay.sync_db_runner(factory)

    def boom(_s):
        raise RuntimeError("x")

    assert asyncio.run(runner(lambda _s: 7)) == 7
    with pytest.raises(RuntimeError):
        asyncio.run(runner(boom))
    assert [s.log for s in sessions] == [["commit"], ["rollback"]]


def test_async_db_runner_commits_after_run_sync():
    log = []

    class Session:
        async def run_sync(self, function):
            log.append("run")
            return function("sync-session")

        async def commit(self):
            log.append("commit")

    class Factory:
        async def __aenter__(self):
            return Session()

        async def __aexit__(self, *_):
            return False

    result = asyncio.run(event_relay.async_db_runner(Factory)(lambda s: s))
    assert result == "sync-session" and log == ["run", "commit"]


def test_broker_publisher_requires_ack(monkeypatch):
    sent = {}

    class Exchange:
        def __init__(self, reply):
            self.reply = reply

        async def publish(self, message, routing_key, mandatory):
            sent.update(message=message, routing_key=routing_key, mandatory=mandatory)
            return self.reply

    publisher = event_relay.BrokerPublisher("amqp://x")
    event = outbox_event()

    async def scenario(reply):
        async def ensure():
            return Exchange(reply)

        monkeypatch.setattr(publisher, "_ensure", ensure)
        await publisher.publish(event)

    asyncio.run(scenario(event_relay.Basic.Ack()))
    assert sent["routing_key"] == "management.task.created" and sent["mandatory"] is True
    assert sent["message"].message_id == str(event.event_id)
    assert sent["message"].headers["event_type"] == "TaskCreated"
    with pytest.raises(aio_pika.exceptions.DeliveryError):
        asyncio.run(scenario(event_relay.Basic.Nack()))
