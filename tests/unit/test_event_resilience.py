"""AL-16: путь сообщения через повторы 10/60/300 с, DLQ и breaker (брокер и БД подменены). Исполняется в профиле services/semantic_service."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import create_autospec

import aiormq
import pytest
from pamqp.commands import Basic

from services import event_guard
from services import event_resilience as er
from services.event_metrics import METRICS
from services.event_settings import BreakerSettings

CONFIG = er.ResilientConsumerConfig(
    "c1", "q1", "audit.x", breaker=BreakerSettings(min_calls=4, window_seconds=300, cooldown_seconds=30, probe_calls=2),
)
BODY = {"event_id": "e1", "event_name": "X", "payload": {"k": 1}}


def make_channel(published, fail=False, confirm=None):
    """Канал строго по сигнатурам настоящего aiormq.Channel: несуществующий метод или аргумент падает сразу."""
    channel = create_autospec(aiormq.Channel, instance=True)

    async def basic_publish(body, *, exchange="", routing_key="", properties=None, **_kw):
        if fail:
            raise RuntimeError("publish failed")
        published.append((routing_key, SimpleNamespace(headers=properties.headers, body=body, exchange=exchange,
                                                       delivery_mode=properties.delivery_mode)))
        return confirm

    channel.basic_publish.side_effect = basic_publish
    return channel


class Msg:
    def __init__(self, body=BODY, headers=None, fail_publish=False):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = headers or {}
        self.routing_key, self.delivery_tag = "audit.x", 7
        self.published = []
        self.channel = make_channel(self.published, fail_publish)
        self.actions = []

    async def ack(self):
        self.actions.append("ack")

    async def reject(self, requeue=False):
        self.actions.append(f"reject:{requeue}")


class Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def commit(self):
        pass


@pytest.fixture(autouse=True)
def env(monkeypatch):
    event_guard.reset_guards()
    METRICS.reset()
    state = {"processed": False, "attempt": 1, "marked": 0, "failures": []}

    async def noop(*_a, **_k):
        return None

    async def processed(*_a):
        return state["processed"]

    async def mark(*_a):
        state["marked"] += 1

    async def failure(config, factory, ctx, headers=None):
        state["failures"].append(ctx)
        return state["attempt"]

    monkeypatch.setattr(er, "ensure_event_tracking_tables", noop)
    monkeypatch.setattr(er, "_event_processed", processed)
    monkeypatch.setattr(er, "_mark_processed", mark)
    monkeypatch.setattr(er, "_record_failure_safely", failure)
    monkeypatch.setattr(er, "_buffer_event", noop)
    return state


def run(msg, handler, **kw):
    asyncio.run(er.process_resilient_message(msg, config=CONFIG, session_factory=Session, handler=handler, **kw))


async def ok(_event):
    return None


async def boom(_event):
    raise RuntimeError("password=hunter2 failed")


def test_success_marks_processed_and_acks(env):
    msg = Msg()
    run(msg, ok)
    assert msg.actions == ["ack"] and env["marked"] == 1


def test_duplicate_is_acked_without_handler(env):
    env["processed"] = True
    msg = Msg()

    async def handler(_e):
        raise AssertionError("дубль")

    run(msg, handler)
    assert msg.actions == ["ack"] and env["marked"] == 0


@pytest.mark.parametrize("attempt,delay", [(1, 10), (2, 60), (3, 300)])
def test_failure_goes_to_retry_queue_with_schedule(env, attempt, delay):
    env["attempt"] = attempt
    msg = Msg()
    run(msg, boom)
    assert msg.actions == ["ack"]
    key, message = msg.published[0]
    assert key == f"q1.retry.{delay}s"
    assert message.headers["x-retry-attempt"] == attempt and message.headers["x-retry-delay-seconds"] == delay
    assert message.headers["event_id"] == "e1"


def test_fourth_failure_goes_to_dlq_not_retry(env):
    env["attempt"] = 4
    msg = Msg()
    run(msg, boom)
    assert msg.actions == ["reject:False"]
    assert METRICS.value("event_dlq_total", {"consumer": "c1", "reason": "retries_exhausted"}) == 1


def test_retry_publish_failure_rejects_to_dlq(env):
    env["attempt"] = 1
    msg = Msg(fail_publish=True)
    run(msg, boom)
    assert msg.actions == ["reject:False"]


def test_stored_failure_params_are_redacted():
    from services.event_failures import FailureContext, failure_params
    ctx = FailureContext("e1", "X", {"password": "hunter2", "ok": 1}, "token=abc123 failed",
                         {"headers": {"Authorization": "Bearer zzz"}})
    params = failure_params(CONFIG, ctx, 1)
    dumped = json.dumps(params, default=str)
    assert "hunter2" not in dumped and "abc123" not in dumped and "zzz" not in dumped
    assert json.loads(params["metadata"])["redacted"] is True
    assert json.loads(params["payload"])["ok"] == 1


def test_open_breaker_defers_without_calling_handler(env):
    for _ in range(4):
        asyncio.run(event_guard.record_outcome(CONFIG, False))
    msg = Msg()

    async def handler(_e):
        raise AssertionError("breaker открыт")

    run(msg, handler)
    assert msg.actions == ["ack"] and env["failures"] == []
    key, message = msg.published[0]
    assert key.startswith("q1.retry.") and "x-retry-attempt" not in message.headers
    assert message.headers["x-circuit-deferrals"] == 1


def test_invalid_body_is_rejected_and_does_not_open_breaker(env):
    for _ in range(10):
        run(Msg(b"not json"), ok)
    decision = asyncio.run(event_guard.circuit_decision(CONFIG))
    assert decision.allowed


def test_other_event_name_is_acked(env):
    msg = Msg()
    run(msg, ok, expected_event_names=("Other",))
    assert msg.actions == ["ack"] and env["marked"] == 0


def test_metrics_count_outcomes(env):
    run(Msg(), ok)
    env["attempt"] = 1
    run(Msg(), boom)
    assert METRICS.value("event_processed_total", {"consumer": "c1", "outcome": "ok"}) == 1
    assert METRICS.value("event_processed_total", {"consumer": "c1", "outcome": "error"}) == 1
    assert METRICS.value("event_retry_total", {"consumer": "c1", "delay_seconds": "10"}) == 1


@pytest.mark.parametrize("retry_after,delay", [(0.0, 10), (10.0, 10), (10.1, 60), (25.0, 60), (60.0, 60), (61.0, 300), (5000.0, 300)])
def test_deferral_waits_the_nearest_schedule_step_not_shorter_than_cooldown(monkeypatch, env, retry_after, delay):
    from services.event_breaker import Decision

    async def opened(_config):
        return Decision(False, "open", retry_after)

    monkeypatch.setattr(event_guard, "circuit_decision", opened)
    msg = Msg()
    run(msg, ok)
    assert msg.published[0][0] == f"q1.retry.{delay}s"


def test_retry_is_published_to_the_retry_exchange_persistently(env):
    env["attempt"] = 2
    msg = Msg()
    run(msg, boom)
    key, message = msg.published[0]
    assert key == "q1.retry.60s" and message.exchange == "seo_master.events.retry" and message.delivery_mode == 2
    assert json.loads(message.body) == BODY


def test_broker_nack_of_retry_message_goes_to_dlq(env):
    env["attempt"] = 1
    msg = Msg()
    msg.channel = make_channel(msg.published, confirm=Basic.Nack())
    run(msg, boom)
    assert msg.actions == ["reject:False"]
