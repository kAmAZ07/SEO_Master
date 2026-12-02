"""AL-16: health, supervisor и алерты; webhook подменён транспортом httpx (настоящий HTTP: tests/integration/test_event_alerts_webhook.py). Исполняется в профиле services/semantic_service."""
import asyncio
import json

import httpx
import pytest

from services.event_alerts import AlertManager, evaluate
from services.event_health import HealthRegistry, supervise
from services.event_metrics import METRICS
from services.event_settings import AlertSettings


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def clean():
    METRICS.reset()


def test_ready_requires_connection_and_fresh_heartbeat():
    clock = Clock()
    reg = HealthRegistry(clock)
    reg.register("c")
    assert reg.snapshot()["ready"] is False
    reg.mark("c", True)
    reg.heartbeat("c")
    assert reg.snapshot(120)["ready"] is True
    clock.now += 121
    assert reg.snapshot(120)["ready"] is False
    assert reg.snapshot(120)["live"] is True


def test_degraded_on_open_breaker_and_on_reconnect():
    reg = HealthRegistry(Clock())
    reg.mark("c", True)
    reg.heartbeat("c")
    assert reg.snapshot()["degraded"] is False
    METRICS.set("event_breaker_state", 2, {"consumer": "c"})
    assert reg.snapshot()["degraded"] is True
    METRICS.set("event_breaker_state", 0, {"consumer": "c"})
    reg.mark("c", False, "boom")
    assert reg.snapshot()["degraded"] is True


def test_supervisor_restarts_with_backoff_and_survives_errors():
    reg, sleeps, calls = HealthRegistry(Clock()), [], []

    async def run_once():
        calls.append(1)
        raise RuntimeError("connection lost")

    async def sleep(delay):
        sleeps.append(delay)

    asyncio.run(supervise("c", run_once, registry=reg, sleep=sleep, max_cycles=4))
    assert len(calls) == 4 and sleeps == [1.0, 2.0, 5.0, 10.0]
    state = reg.snapshot()["consumers"]["c"]
    assert state["restarts"] == 4 and "connection lost" in state["last_error"] and state["connected"] is False


def test_supervisor_does_not_swallow_cancellation():
    reg = HealthRegistry(Clock())

    async def run_once():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(supervise("c", run_once, registry=reg))


SETTINGS = AlertSettings(queue_depth_limit=100, heartbeat_stale_seconds=60, cooldown_seconds=900)


def snapshot(connected=True, age=1.0):
    return {"consumers": {"c": {"connected": connected, "heartbeat_age_seconds": age, "last_error": "x", "healthy": True}}}


def rules(alerts):
    return {a.rule for a in alerts}


def test_rules_fire_on_their_conditions_only():
    assert evaluate(snapshot(), SETTINGS, {}) == []
    assert rules(evaluate(snapshot(connected=False), SETTINGS, {})) == {"consumer_down"}
    assert rules(evaluate(snapshot(age=61), SETTINGS, {})) == {"heartbeat_stale"}
    assert rules(evaluate(snapshot(age=60), SETTINGS, {})) == set()
    assert rules(evaluate(snapshot(age=None), SETTINGS, {})) == {"heartbeat_stale"}
    METRICS.set("event_queue_depth", 101, {"consumer": "c"})
    METRICS.set("event_breaker_state", 2, {"consumer": "c"})
    assert rules(evaluate(snapshot(), SETTINGS, {"c": 2})) == {"queue_depth", "breaker_open", "dlq_growth"}
    METRICS.set("event_queue_depth", 100, {"consumer": "c"})
    assert "queue_depth" not in rules(evaluate(snapshot(), SETTINGS, {}))


class Receiver:
    """Подставной webhook на `httpx.MockTransport`: backend unit-gate запрещает сетевые соединения."""

    def __init__(self, status=200):
        self.received, self.status = [], status
        self.url = "http://alerts.test/hook"

    def client(self):
        def handle(request):
            self.received.append(json.loads(request.content))
            return httpx.Response(self.status)

        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    def close(self):
        pass


def manager(receiver, clock):
    reg = HealthRegistry(clock)
    reg.mark("c", False, "down")
    settings = AlertSettings(cooldown_seconds=900, heartbeat_stale_seconds=60,
                             webhook_url=receiver.url if receiver else None)
    return AlertManager(settings, registry=reg, clock=clock, client_factory=receiver.client if receiver else None)


def test_webhook_receives_alert_and_cooldown_suppresses_repeat():
    receiver, clock = Receiver(), Clock()
    mgr = manager(receiver, clock)
    assert len(asyncio.run(mgr.check())) == 1
    assert asyncio.run(mgr.check()) == []
    clock.now += 901
    assert len(asyncio.run(mgr.check())) == 1
    assert [r["rule"] for r in receiver.received] == ["consumer_down"] * 2
    assert receiver.received[0]["consumer"] == "c"
    assert METRICS.value("event_alerts_total", {"rule": "consumer_down", "result": "sent"}) == 2


def test_failed_delivery_is_counted_and_retried_next_check():
    receiver = Receiver(status=500)
    mgr = manager(receiver, Clock())
    asyncio.run(mgr.check())
    asyncio.run(mgr.check())
    assert len(receiver.received) == 2
    assert METRICS.value("event_alerts_total", {"rule": "consumer_down", "result": "failed"}) == 2


def test_unreachable_webhook_does_not_raise():
    def refuse(request):
        raise httpx.ConnectError("refused")

    receiver = Receiver()
    receiver.client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    mgr = manager(receiver, Clock())
    asyncio.run(mgr.check())
    assert METRICS.value("event_alerts_total", {"rule": "consumer_down", "result": "failed"}) == 1


def test_without_webhook_alert_is_logged_only():
    mgr = manager(None, Clock())
    asyncio.run(mgr.check())
    assert METRICS.value("event_alerts_total", {"rule": "consumer_down", "result": "logged"}) == 1


def test_dlq_growth_alert_fires_once_per_increase():
    clock = Clock()
    reg = HealthRegistry(clock)
    reg.mark("c", True)
    reg.heartbeat("c")
    mgr = AlertManager(AlertSettings(cooldown_seconds=0, heartbeat_stale_seconds=60), registry=reg, clock=clock)
    assert asyncio.run(mgr.check()) == []
    METRICS.inc("event_dlq_total", {"consumer": "c", "reason": "retries_exhausted"})
    assert rules(asyncio.run(mgr.check())) == {"dlq_growth"}
    assert asyncio.run(mgr.check()) == []


def test_last_error_is_redacted_before_it_reaches_health_or_alerts():
    reg = HealthRegistry(Clock())
    reg.mark("c", False, "connect failed amqp://user:s3cret@broker/ password=hunter2")
    error = reg.snapshot()["consumers"]["c"]["last_error"]
    assert "hunter2" not in error and "s3cret" not in error


def test_events_router_reports_status_codes_and_metrics(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services import event_health

    reg = HealthRegistry(Clock())
    monkeypatch.setattr(event_health, "HEALTH", reg)
    app = FastAPI()
    app.include_router(event_health.events_router())
    client = TestClient(app)
    assert client.get("/health/events").status_code == 200  # потребителей нет: готов
    reg.mark("c", False, "down")
    response = client.get("/health/events")
    assert response.status_code == 503 and response.json()["status"] == "unavailable"
    reg.mark("c", True)
    reg.heartbeat("c")
    assert client.get("/health/events").json()["status"] == "ok"
    METRICS.inc("event_processed_total", {"consumer": "c", "outcome": "ok"})
    body = client.get("/metrics/events")
    assert body.status_code == 200 and 'event_processed_total{consumer="c",outcome="ok"} 1' in body.text
