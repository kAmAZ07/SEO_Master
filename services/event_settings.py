"""Параметры устойчивости событий (ТЗ §15.1–15.3): breaker, буфер, алерты.

Значения читаются из окружения и проверяются на границы: неверное значение останавливает старт с понятной
ошибкой, а не превращается в молчаливый «всегда закрытый» или «всегда открытый» breaker. Расписание повторов
(10/60/300 с) здесь не настраивается: это зафиксированное решение RC (ТЗ §15.1).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Mapping, TypeVar

T = TypeVar("T", int, float)

RETRY_DELAYS_SECONDS = (10, 60, 300)


class SettingsError(ValueError):
    """Неверное значение настройки."""


def _read(env: Mapping[str, str], name: str, cast: Callable[[str], T], default: T, bounds: tuple[T, T]) -> T:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = cast(raw.strip())
    except ValueError as exc:
        raise SettingsError(f"{name}: ожидается число, получено {raw!r}") from exc
    low, high = bounds
    if not low <= value <= high or value != value:
        raise SettingsError(f"{name}: значение {value} вне допустимых границ {low}..{high}")
    return value


@dataclass(frozen=True)
class BreakerSettings:
    """Breaker по доле ошибок в скользящем окне (ТЗ §15.2)."""

    window_seconds: float = 300.0
    min_calls: int = 10
    open_ratio: float = 0.5
    close_ratio: float = 0.1
    cooldown_seconds: float = 30.0
    probe_calls: int = 10

    def __post_init__(self) -> None:
        if not 0 < self.open_ratio < 1:
            raise SettingsError("open_ratio должна быть в интервале (0, 1)")
        if not 0 < self.close_ratio < self.open_ratio:
            raise SettingsError("close_ratio должна быть положительной и меньше open_ratio")
        if self.window_seconds <= 0 or self.cooldown_seconds <= 0 or self.min_calls < 1 or self.probe_calls < 1:
            raise SettingsError("окно, пауза, минимум обработок и число проб должны быть положительными")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "BreakerSettings":
        env = os.environ if env is None else env
        return cls(
            window_seconds=_read(env, "EVENT_BREAKER_WINDOW_SECONDS", float, 300.0, (30.0, 3600.0)),
            min_calls=_read(env, "EVENT_BREAKER_MIN_CALLS", int, 10, (1, 1000)),
            open_ratio=_read(env, "EVENT_BREAKER_OPEN_RATIO", float, 0.5, (0.05, 0.99)),
            close_ratio=_read(env, "EVENT_BREAKER_CLOSE_RATIO", float, 0.1, (0.01, 0.9)),
            cooldown_seconds=_read(env, "EVENT_BREAKER_COOLDOWN_SECONDS", float, 30.0, (1.0, 3600.0)),
            probe_calls=_read(env, "EVENT_BREAKER_PROBE_CALLS", int, 10, (1, 100)),
        )


@dataclass(frozen=True)
class BufferSettings:
    """Redis-буфер: временная оптимизация, не хранилище события (ТЗ §15.2)."""

    ttl_seconds: int = 600
    max_items: int = 1000

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "BufferSettings":
        env = os.environ if env is None else env
        return cls(
            ttl_seconds=_read(env, "EVENT_BUFFER_TTL_SECONDS", int, 600, (60, 86400)),
            max_items=_read(env, "EVENT_BUFFER_MAX_ITEMS", int, 1000, (10, 100000)),
        )


@dataclass(frozen=True)
class AlertSettings:
    """Пороги алертов (ТЗ §15.3)."""

    queue_depth_limit: int = 10000
    heartbeat_stale_seconds: float = 120.0
    cooldown_seconds: float = 900.0
    probe_interval_seconds: float = 30.0
    webhook_url: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "AlertSettings":
        env = os.environ if env is None else env
        url = (env.get("EVENT_ALERT_WEBHOOK_URL") or "").strip() or None
        if url is not None and not url.startswith(("http://", "https://")):
            raise SettingsError("EVENT_ALERT_WEBHOOK_URL: допустимы только http и https")
        return cls(
            queue_depth_limit=_read(env, "EVENT_ALERT_QUEUE_DEPTH", int, 10000, (1, 10_000_000)),
            heartbeat_stale_seconds=_read(env, "EVENT_ALERT_HEARTBEAT_STALE_SECONDS", float, 120.0, (10.0, 3600.0)),
            cooldown_seconds=_read(env, "EVENT_ALERT_COOLDOWN_SECONDS", float, 900.0, (1.0, 86400.0)),
            probe_interval_seconds=_read(env, "EVENT_ALERT_PROBE_INTERVAL_SECONDS", float, 30.0, (1.0, 3600.0)),
            webhook_url=url,
        )
