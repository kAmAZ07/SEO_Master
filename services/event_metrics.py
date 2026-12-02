"""Метрики событий в формате Prometheus без внешней зависимости (ТЗ §15.3).

Новая библиотека потребовала бы правки hash-lock файлов всех сервисов, поэтому реестр небольшой и свой:
счётчики, датчики и гистограммы с фиксированными корзинами. `render()` отдаёт текст экспозиции 0.0.4,
`quantile()` оценивает p50/p95/p99 по корзинам (линейная интерполяция внутри корзины).
Метки задаются кодом (имя потребителя, очередь, исход), пользовательские значения в них не попадают.
"""
from __future__ import annotations

import math
import threading
from typing import Mapping

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 300.0, 1800.0)
Labels = tuple[tuple[str, str], ...]

HELP = {
    "event_processed_total": ("counter", "События по исходам обработки"),
    "event_retry_total": ("counter", "Отправки в очередь повтора по задержкам"),
    "event_dlq_total": ("counter", "События, ушедшие в DLQ, по причинам"),
    "event_processing_seconds": ("histogram", "Длительность обработки события"),
    "event_latency_seconds": ("histogram", "Задержка от создания события до обработки"),
    "event_breaker_state": ("gauge", "Состояние breaker: 0 closed, 1 half_open, 2 open"),
    "event_breaker_transitions_total": ("counter", "Переходы breaker"),
    "event_breaker_store_degraded_total": ("counter", "Переходы breaker на хранилище в памяти из-за сбоя Redis"),
    "event_buffer_total": ("counter", "Записи в Redis-буфер по результатам"),
    "event_queue_depth": ("gauge", "Сообщений в очереди"),
    "event_consumer_up": ("gauge", "Потребитель работает: 1 или 0"),
    "event_consumer_heartbeat_timestamp": ("gauge", "Время последнего heartbeat потребителя (unix)"),
    "event_alerts_total": ("counter", "Алерты по правилам и результатам доставки"),
}


def _labels(labels: Mapping[str, str] | None) -> Labels:
    return tuple(sorted((str(key), str(value)) for key, value in (labels or {}).items()))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format(labels: Labels, extra: tuple[tuple[str, str], ...] = ()) -> str:
    pairs = (*labels, *extra)
    return "{" + ",".join(f'{key}="{_escape(value)}"' for key, value in pairs) + "}" if pairs else ""


class Registry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, dict[Labels, float]] = {}
        self._hist: dict[str, dict[Labels, list[float]]] = {}

    def inc(self, name: str, labels: Mapping[str, str] | None = None, value: float = 1.0) -> None:
        with self._lock:
            series = self._values.setdefault(name, {})
            key = _labels(labels)
            series[key] = series.get(key, 0.0) + value

    def set(self, name: str, value: float, labels: Mapping[str, str] | None = None) -> None:
        with self._lock:
            self._values.setdefault(name, {})[_labels(labels)] = float(value)

    def observe(self, name: str, value: float, labels: Mapping[str, str] | None = None) -> None:
        if value < 0 or math.isnan(value):
            return
        with self._lock:
            series = self._hist.setdefault(name, {})
            counts = series.setdefault(_labels(labels), [0.0] * (len(BUCKETS) + 2))
            for index, bound in enumerate(BUCKETS):
                if value <= bound:
                    counts[index] += 1
            counts[len(BUCKETS)] += 1  # +Inf, он же count
            counts[len(BUCKETS) + 1] += value

    def value(self, name: str, labels: Mapping[str, str] | None = None) -> float:
        with self._lock:
            return self._values.get(name, {}).get(_labels(labels), 0.0)

    def total(self, name: str) -> float:
        with self._lock:
            return sum(self._values.get(name, {}).values())

    def quantile(self, name: str, q: float, labels: Mapping[str, str] | None = None) -> float | None:
        with self._lock:
            counts = self._hist.get(name, {}).get(_labels(labels))
            if counts is None or counts[len(BUCKETS)] == 0:
                return None
            snapshot = list(counts)
        return _estimate(snapshot, q)

    def render(self) -> str:
        with self._lock:
            lines: list[str] = []
            for name in sorted(set(self._values) | set(self._hist)):
                kind, text = HELP.get(name, ("untyped", name))
                lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
                lines += _render_values(name, self._values.get(name, {}))
                lines += _render_hist(name, self._hist.get(name, {}))
        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        with self._lock:
            self._values.clear()
            self._hist.clear()


def _estimate(counts: list[float], q: float) -> float:
    total = counts[len(BUCKETS)]
    rank = q * total
    previous_bound, previous_count = 0.0, 0.0
    for index, bound in enumerate(BUCKETS):
        if counts[index] >= rank:
            in_bucket = counts[index] - previous_count
            if in_bucket <= 0:
                return bound
            return previous_bound + (bound - previous_bound) * (rank - previous_count) / in_bucket
        previous_bound, previous_count = bound, counts[index]
    return BUCKETS[-1]


def _render_values(name: str, series: Mapping[Labels, float]) -> list[str]:
    return [f"{name}{_format(labels)} {value:g}" for labels, value in sorted(series.items())]


def _render_hist(name: str, series: Mapping[Labels, list[float]]) -> list[str]:
    lines: list[str] = []
    for labels, counts in sorted(series.items()):
        for index, bound in enumerate(BUCKETS):
            lines.append(f"{name}_bucket{_format(labels, (('le', f'{bound:g}'),))} {counts[index]:g}")
        lines.append(f"{name}_bucket{_format(labels, (('le', '+Inf'),))} {counts[len(BUCKETS)]:g}")
        lines.append(f"{name}_sum{_format(labels)} {counts[len(BUCKETS) + 1]:g}")
        lines.append(f"{name}_count{_format(labels)} {counts[len(BUCKETS)]:g}")
    return lines


METRICS = Registry()
