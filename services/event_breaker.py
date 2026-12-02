"""Circuit breaker по доле ошибок в скользящем окне (ТЗ §15.2).

Правило RC: breaker открывается, когда доля ошибок за последние `window_seconds` превышает `open_ratio`
при минимуме `min_calls` обработок. После паузы `cooldown_seconds` он переходит в half-open и пропускает
`probe_calls` проб. Закрывается, если доля ошибок среди проб ниже `close_ratio`; иначе открывается снова.

Состояние лежит в хранилище: в памяти процесса или в Redis, общем для реплик. Хранилище подставляется снаружи,
как и часы, поэтому правило проверяется без Redis и без реального времени. Состояние между репликами согласуется
не строго: в худшем случае пробных вызовов окажется на несколько больше, событие при этом не теряется.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol

from services.event_settings import BreakerSettings

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"
_OPEN_UNTIL, _PROBES_STARTED, _PROBES_OK, _PROBES_FAILED = "open_until", "probes_started", "probes_ok", "probes_failed"
Clock = Callable[[], float]
TransitionHook = Callable[[str, str, str], Awaitable[None] | None]


class BreakerStore(Protocol):
    """Примитивы хранилища: окно исходов и небольшие счётчики с TTL."""

    async def add_outcome(self, timestamp: float, failed: bool) -> None: ...
    async def count_window(self, since: float) -> tuple[int, int]: ...
    async def clear_window(self) -> None: ...
    async def get(self, field: str) -> float | None: ...
    async def put(self, field: str, value: float, ttl: float) -> None: ...
    async def incr(self, field: str, ttl: float) -> int: ...
    async def drop(self, *fields: str) -> None: ...


@dataclass(frozen=True)
class Decision:
    allowed: bool
    state: str
    retry_after: float = 0.0


class MemoryStore:
    """Хранилище процесса. Часы общие с breaker, чтобы TTL и окно шли одинаково."""

    def __init__(self, clock: Clock = time.time) -> None:
        self._clock = clock
        self._outcomes: list[tuple[float, bool]] = []
        self._values: dict[str, tuple[float, float]] = {}

    async def add_outcome(self, timestamp: float, failed: bool) -> None:
        self._outcomes.append((timestamp, failed))

    async def count_window(self, since: float) -> tuple[int, int]:
        self._outcomes = [item for item in self._outcomes if item[0] >= since]
        return len(self._outcomes), sum(1 for _, failed in self._outcomes if failed)

    async def clear_window(self) -> None:
        self._outcomes.clear()

    async def get(self, field: str) -> float | None:
        item = self._values.get(field)
        if item is None or item[1] <= self._clock():
            self._values.pop(field, None)
            return None
        return item[0]

    async def put(self, field: str, value: float, ttl: float) -> None:
        self._values[field] = (value, self._clock() + ttl)

    async def incr(self, field: str, ttl: float) -> int:
        current = await self.get(field)
        value = int(current or 0) + 1
        item = self._values.get(field)
        expires = item[1] if item is not None else self._clock() + ttl
        self._values[field] = (float(value), expires)
        return value

    async def drop(self, *fields: str) -> None:
        for field in fields:
            self._values.pop(field, None)


class RedisStore:
    """Общее состояние реплик в Redis. Окно — отсортированное множество с временем в качестве оценки."""

    def __init__(self, client: Any, prefix: str, window_seconds: float) -> None:
        self._client = client
        self._prefix = prefix
        self._window = window_seconds

    def _key(self, name: str) -> str:
        return f"{self._prefix}:{name}"

    async def add_outcome(self, timestamp: float, failed: bool) -> None:
        member = f"{timestamp:.6f}:{uuid.uuid4().hex}:{int(failed)}"
        await self._client.zadd(self._key("window"), {member: timestamp})
        await self._client.expire(self._key("window"), int(self._window * 2))

    async def count_window(self, since: float) -> tuple[int, int]:
        await self._client.zremrangebyscore(self._key("window"), "-inf", f"({since}")
        members = await self._client.zrange(self._key("window"), 0, -1)
        names = [item.decode() if isinstance(item, bytes) else str(item) for item in members]
        failed = sum(1 for name in names if name.endswith(":1"))
        return len(members), failed

    async def clear_window(self) -> None:
        await self._client.delete(self._key("window"))

    async def get(self, field: str) -> float | None:
        raw = await self._client.get(self._key(field))
        return None if raw is None else float(raw)

    async def put(self, field: str, value: float, ttl: float) -> None:
        await self._client.set(self._key(field), repr(float(value)), px=max(1, int(ttl * 1000)))

    async def incr(self, field: str, ttl: float) -> int:
        value = int(await self._client.incr(self._key(field)))
        if value == 1:
            await self._client.pexpire(self._key(field), max(1, int(ttl * 1000)))
        return value

    async def drop(self, *fields: str) -> None:
        if fields:
            await self._client.delete(*(self._key(field) for field in fields))


class CircuitBreaker:
    """Один breaker на потребителя. `allow` вызывается до обработки, `record` — после неё."""

    def __init__(self, name: str, settings: BreakerSettings, store: BreakerStore, *,
                 clock: Clock = time.time, on_transition: TransitionHook | None = None) -> None:
        self.name = name
        self.settings = settings
        self._store = store
        self._clock = clock
        self._on_transition = on_transition

    @property
    def _probe_ttl(self) -> float:
        return max(self.settings.cooldown_seconds * 10, 60.0)

    async def state(self) -> str:
        until = await self._store.get(_OPEN_UNTIL)
        if until is None:
            return CLOSED
        return OPEN if self._clock() < until else HALF_OPEN

    async def allow(self) -> Decision:
        until = await self._store.get(_OPEN_UNTIL)
        if until is None:
            return Decision(True, CLOSED)
        now = self._clock()
        if now < until:
            return Decision(False, OPEN, until - now)
        started = await self._store.incr(_PROBES_STARTED, self._probe_ttl)
        if started <= self.settings.probe_calls:
            return Decision(True, HALF_OPEN)
        return Decision(False, HALF_OPEN, self.settings.cooldown_seconds)

    async def record(self, ok: bool) -> None:
        state = await self.state()
        if state == OPEN:
            return
        if state == HALF_OPEN:
            await self._record_probe(ok)
            return
        await self._store.add_outcome(self._clock(), not ok)
        await self._maybe_open()

    async def _maybe_open(self) -> None:
        total, failed = await self._store.count_window(self._clock() - self.settings.window_seconds)
        if total >= self.settings.min_calls and failed / total > self.settings.open_ratio:
            await self._open(CLOSED)

    async def _open(self, previous: str) -> None:
        await self._store.drop(_PROBES_STARTED, _PROBES_OK, _PROBES_FAILED)
        until = self._clock() + self.settings.cooldown_seconds
        await self._store.put(_OPEN_UNTIL, until, self.settings.cooldown_seconds + self._probe_ttl)
        await self._announce(previous, OPEN)

    async def _record_probe(self, ok: bool) -> None:
        await self._store.incr(_PROBES_OK if ok else _PROBES_FAILED, self._probe_ttl)
        done = int(await self._store.get(_PROBES_OK) or 0)
        failed = int(await self._store.get(_PROBES_FAILED) or 0)
        total = self.settings.probe_calls
        # Закрытие невозможно, если уже набранных ошибок хватает для доли не ниже порога: ждать остальные пробы незачем.
        if failed / total >= self.settings.close_ratio:
            await self._open(HALF_OPEN)
        elif done + failed >= total:
            await self._close()

    async def _close(self) -> None:
        await self._store.drop(_OPEN_UNTIL, _PROBES_STARTED, _PROBES_OK, _PROBES_FAILED)
        await self._store.clear_window()
        await self._announce(HALF_OPEN, CLOSED)

    async def _announce(self, previous: str, current: str) -> None:
        if self._on_transition is None:
            return
        result = self._on_transition(self.name, previous, current)
        if result is not None:
            await result
