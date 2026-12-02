"""Алерты по событийной шине (ТЗ §15.3): правила, подавление повторов, доставка webhook'ом.

Правила: открытый breaker, рост DLQ, устаревший heartbeat, переполненная очередь, потребитель отключён.
Один и тот же алерт не отправляется чаще `cooldown_seconds`. Недоставленный webhook не теряется молча:
результат считается в `event_alerts_total{result="failed"}` и пишется в лог.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from services.event_health import BREAKER_OPEN_VALUE, HEALTH, HealthRegistry
from services.event_metrics import METRICS
from services.event_settings import AlertSettings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Alert:
    rule: str
    consumer: str
    severity: str
    message: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.rule, self.consumer)


def evaluate(snapshot: dict[str, Any], settings: AlertSettings, dlq_growth: dict[str, float]) -> list[Alert]:
    """Список активных алертов. `dlq_growth` — прирост DLQ по потребителям с прошлой проверки."""
    alerts: list[Alert] = []
    for name, state in snapshot["consumers"].items():
        alerts += _consumer_alerts(name, state, settings)
        if METRICS.value("event_breaker_state", {"consumer": name}) >= BREAKER_OPEN_VALUE:
            alerts.append(Alert("breaker_open", name, "critical", f"breaker потребителя {name} открыт"))
        if METRICS.value("event_queue_depth", {"consumer": name}) > settings.queue_depth_limit:
            alerts.append(Alert("queue_depth", name, "warning", f"очередь {name} длиннее {settings.queue_depth_limit}"))
        if dlq_growth.get(name, 0) > 0:
            alerts.append(Alert("dlq_growth", name, "warning", f"в DLQ {name} поступило {int(dlq_growth[name])} событий"))
    return alerts


def _consumer_alerts(name: str, state: dict[str, Any], settings: AlertSettings) -> list[Alert]:
    if not state["connected"]:
        return [Alert("consumer_down", name, "critical", f"потребитель {name} отключён: {state['last_error']}")]
    age = state["heartbeat_age_seconds"]
    if age is None or age > settings.heartbeat_stale_seconds:
        return [Alert("heartbeat_stale", name, "critical", f"heartbeat потребителя {name} устарел")]
    return []


class AlertManager:
    def __init__(self, settings: AlertSettings, *, registry: HealthRegistry = HEALTH,
                 clock: Callable[[], float] = time.time, client_factory: Callable[[], httpx.AsyncClient] | None = None) -> None:
        self.settings, self.registry, self._clock = settings, registry, clock
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=5.0))
        self._last_sent: dict[tuple[str, str], float] = {}
        self._dlq_seen: dict[str, float] = {}

    def _dlq_growth(self) -> dict[str, float]:
        growth = {}
        for name in self.registry.snapshot()["consumers"]:
            total = _dlq_total(name)
            growth[name] = total - self._dlq_seen.get(name, 0.0)
            self._dlq_seen[name] = total
        return growth

    def due(self, alerts: list[Alert]) -> list[Alert]:
        now, due = self._clock(), []
        for alert in alerts:
            last = self._last_sent.get(alert.key)
            if last is None or now - last >= self.settings.cooldown_seconds:
                self._last_sent[alert.key] = now
                due.append(alert)
        return due

    async def check(self) -> list[Alert]:
        snapshot = self.registry.snapshot(self.settings.heartbeat_stale_seconds)
        due = self.due(evaluate(snapshot, self.settings, self._dlq_growth()))
        for alert in due:
            await self._deliver(alert)
        return due

    async def _deliver(self, alert: Alert) -> None:
        logger.error("ALERT %s %s: %s", alert.severity, alert.rule, alert.message)
        url = self.settings.webhook_url
        if not url:
            METRICS.inc("event_alerts_total", {"rule": alert.rule, "result": "logged"})
            return
        try:
            async with self._client_factory() as client:
                response = await client.post(url, json={"rule": alert.rule, "consumer": alert.consumer,
                                                        "severity": alert.severity, "message": alert.message})
                response.raise_for_status()
            METRICS.inc("event_alerts_total", {"rule": alert.rule, "result": "sent"})
        except Exception as exc:  # noqa: BLE001 - сбой доставки не должен останавливать проверки
            logger.error("alert webhook failed: %s", type(exc).__name__)
            METRICS.inc("event_alerts_total", {"rule": alert.rule, "result": "failed"})
            self._last_sent.pop(alert.key, None)


def _dlq_total(consumer: str) -> float:
    reasons = ("retries_exhausted", "retry_publish_failed", "defer_failed", "invalid")
    return sum(METRICS.value("event_dlq_total", {"consumer": consumer, "reason": reason}) for reason in reasons)


async def alert_loop(manager: AlertManager) -> None:
    while True:
        try:
            await manager.check()
        except Exception:  # noqa: BLE001
            logger.exception("alert check failed")
        await asyncio.sleep(manager.settings.probe_interval_seconds)


def start_alerts(settings: AlertSettings | None = None) -> asyncio.Task[None]:
    """Запускает фоновую проверку правил; задачу нужно отменить при остановке сервиса."""
    manager = AlertManager(settings or AlertSettings.from_env())
    return asyncio.create_task(alert_loop(manager))
