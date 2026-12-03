"""Ограничение нагрузки на один origin при полном обходе (ТЗ §7.2, AL-12).

Правила по умолчанию: не больше одного запроса в секунду в среднем, всплеск до двух запросов,
не больше двух одновременных запросов. Ответы 429 и 503 с `Retry-After` откладывают следующие запросы
к этому origin; ожидание ограничено `max_retry_after_s`, чтобы сервер не мог заморозить обход на сутки.

Счётчик живёт в памяти процесса. При нескольких экземплярах сервиса, обходящих один origin одновременно,
предел действует на каждый экземпляр отдельно: общий счётчик (Redis) не реализован. Сейчас полный обход
идёт одним заданием на экземпляр, поэтому нагрузка на origin не превышает предел одного экземпляра.
Лимитер применяется к первому запросу; редиректы внутри одного вызова клиента идут вне него.

Часы и ожидание подставляются снаружи, поэтому поведение проверяется без реального времени.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class RateLimit:
    rps: float = 1.0
    burst: int = 2
    max_concurrent: int = 2
    max_retry_after_s: float = 300.0

    def __post_init__(self) -> None:
        if not (0 < self.rps <= 100 and 1 <= self.burst <= 100 and 1 <= self.max_concurrent <= 100
                and 0 < self.max_retry_after_s <= 3600):
            raise ValueError("invalid rate limit")


def origin_of(url: str) -> str:
    """Origin запроса: схема, хост и порт в нижнем регистре; стандартный порт не пишется."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    default = {"http": 80, "https": 443}.get(parts.scheme.lower())
    port = f":{parts.port}" if parts.port and parts.port != default else ""
    return f"{parts.scheme.lower()}://{host}{port}"


def parse_retry_after(value: object, now: datetime | None = None) -> float | None:
    """Секунды ожидания из `Retry-After` (число секунд или HTTP-дата). Неразборчивое значение это `None`."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isdigit() and len(text) <= 9:
        return float(int(text))
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (moment - (now or datetime.now(timezone.utc))).total_seconds())


@dataclass
class _Bucket:
    tokens: float
    updated: float
    blocked_until: float = 0.0
    waiting: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    slots: asyncio.Semaphore | None = None


@dataclass
class OriginStats:
    granted: int = 0
    delayed_by_retry_after: int = 0
    retry_after_seconds: float = 0.0
    peak_concurrent: int = 0
    in_flight: int = 0


class OriginLimiter:
    def __init__(self, limit: RateLimit | None = None, *, clock: Clock = time.monotonic,
                 sleep: Sleep = asyncio.sleep) -> None:
        self.limit = limit or RateLimit()
        self._clock, self._sleep = clock, sleep
        self._buckets: dict[str, _Bucket] = {}
        self._stats: dict[str, OriginStats] = {}

    def stats(self, origin: str) -> OriginStats:
        return self._stats.setdefault(origin, OriginStats())

    def _bucket(self, origin: str) -> _Bucket:
        bucket = self._buckets.get(origin)
        if bucket is None:
            bucket = _Bucket(tokens=float(self.limit.burst), updated=self._clock(),
                             slots=asyncio.Semaphore(self.limit.max_concurrent))
            self._buckets[origin] = bucket
        return bucket

    def note_retry_after(self, origin: str, seconds: float) -> float:
        """Откладывает запросы к origin. Возвращает фактическую паузу с учётом верхней границы."""
        pause = min(max(0.0, seconds), self.limit.max_retry_after_s)
        bucket, stats = self._bucket(origin), self.stats(origin)
        bucket.blocked_until = max(bucket.blocked_until, self._clock() + pause)
        stats.delayed_by_retry_after += 1
        stats.retry_after_seconds += pause
        return pause

    async def _take_token(self, bucket: _Bucket) -> None:
        # Замок держится на время ожидания: следующий запрос встаёт в очередь за предыдущим.
        async with bucket.lock:
            while True:
                now = self._clock()
                bucket.tokens = min(float(self.limit.burst), bucket.tokens + (now - bucket.updated) * self.limit.rps)
                bucket.updated = now
                wait = max(bucket.blocked_until - now, 0.0 if bucket.tokens >= 1.0 else (1.0 - bucket.tokens) / self.limit.rps)
                if wait <= 0.0:
                    bucket.tokens -= 1.0
                    return
                await self._sleep(wait)

    @asynccontextmanager
    async def slot(self, origin: str) -> AsyncIterator[None]:
        """Место для одного запроса: токен скорости и место среди одновременных запросов."""
        bucket, stats = self._bucket(origin), self.stats(origin)
        assert bucket.slots is not None
        async with bucket.slots:
            await self._take_token(bucket)
            stats.granted += 1
            stats.in_flight += 1
            stats.peak_concurrent = max(stats.peak_concurrent, stats.in_flight)
            try:
                yield
            finally:
                stats.in_flight -= 1
