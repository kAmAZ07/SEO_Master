"""AL-16: breaker по доле ошибок в окне 5 минут (services/event_breaker.py, services/event_settings.py, ТЗ §15.2).

Одни и те же сценарии выполняются на хранилище в памяти и на хранилище Redis с подменённым клиентом.
Настоящий Redis проверяет tests/integration/test_event_breaker_redis.py. Файл исполняется в профиле services/semantic_service.
"""
import asyncio

import pytest

from services.event_breaker import (
    CLOSED,
    HALF_OPEN,
    OPEN,
    CircuitBreaker,
    MemoryStore,
    RedisStore,
)
from services.event_settings import (
    AlertSettings,
    BreakerSettings,
    BufferSettings,
    SettingsError,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeRedis:
    """Минимальный набор команд, который использует RedisStore, с TTL по общим часам."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.values: dict[str, tuple[str, float | None]] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    def _live(self, key: str) -> str | None:
        item = self.values.get(key)
        if item is None or (item[1] is not None and item[1] <= self.clock()):
            self.values.pop(key, None)
            return None
        return item[0]

    async def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)

    async def expire(self, key, seconds):
        return True

    async def zremrangebyscore(self, key, low, high):
        limit = float(high[1:]) if str(high).startswith("(") else float(high)
        zset = self.zsets.get(key, {})
        for member in [m for m, score in zset.items() if score < limit]:
            del zset[member]

    async def zrange(self, key, start, stop):
        return [m for m, _ in sorted(self.zsets.get(key, {}).items(), key=lambda item: item[1])]

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
            self.zsets.pop(key, None)

    async def get(self, key):
        return self._live(key)

    async def set(self, key, value, px=None):
        self.values[key] = (value, None if px is None else self.clock() + px / 1000)

    async def incr(self, key):
        current = int(self._live(key) or 0) + 1
        expires = self.values[key][1] if key in self.values else None
        self.values[key] = (str(current), expires)
        return current

    async def pexpire(self, key, ms):
        if key in self.values:
            self.values[key] = (self.values[key][0], self.clock() + ms / 1000)


SETTINGS = BreakerSettings()


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(params=["memory", "redis"])
def make(request):
    clock = Clock()
    stores: dict[str, object] = {}

    def factory(name="consumer", settings=SETTINGS, on_transition=None, shared="shared"):
        if request.param == "memory":
            store = stores.setdefault(shared, MemoryStore(clock))
        else:
            fake = stores.setdefault(shared, FakeRedis(clock))
            store = RedisStore(fake, f"breaker:{name}", settings.window_seconds)
        return CircuitBreaker(name, settings, store, clock=clock, on_transition=on_transition)

    factory.clock = clock
    return factory


async def feed(breaker, ok, failed):
    for _ in range(ok):
        await breaker.record(True)
    for _ in range(failed):
        await breaker.record(False)


def test_stays_closed_below_the_minimum_number_of_calls(make):
    async def scenario():
        breaker = make()
        await feed(breaker, 0, 9)
        assert (await breaker.allow()).allowed and await breaker.state() == CLOSED

    run(scenario())


def test_opens_only_when_failure_ratio_is_strictly_above_half(make):
    async def scenario():
        half = make(shared="a")
        await feed(half, 5, 5)
        assert await half.state() == CLOSED
        over = make(shared="b")
        await feed(over, 4, 6)
        decision = await over.allow()
        assert await over.state() == OPEN and not decision.allowed and decision.retry_after > 0

    run(scenario())


def test_old_outcomes_leave_the_five_minute_window(make):
    async def scenario():
        breaker = make()
        await feed(breaker, 0, 9)
        make.clock.advance(301)
        await feed(breaker, 0, 1)
        assert await breaker.state() == CLOSED
        await feed(breaker, 0, 9)
        assert await breaker.state() == OPEN

    run(scenario())


def test_outcome_exactly_at_the_window_edge_still_counts(make):
    async def scenario():
        breaker = make()
        await feed(breaker, 0, 9)
        make.clock.advance(300)
        await feed(breaker, 0, 1)
        assert await breaker.state() == OPEN

    run(scenario())


def test_half_open_lets_exactly_the_probe_budget_through(make):
    async def scenario():
        breaker = make()
        await feed(breaker, 0, 10)
        make.clock.advance(31)
        decisions = [await breaker.allow() for _ in range(12)]
        assert [item.allowed for item in decisions] == [True] * 10 + [False] * 2
        assert {item.state for item in decisions} == {HALF_OPEN}

    run(scenario())


def test_successful_probes_close_the_breaker_and_reset_the_window(make):
    async def scenario():
        breaker = make()
        await feed(breaker, 0, 10)
        make.clock.advance(31)
        for _ in range(10):
            assert (await breaker.allow()).allowed
            await breaker.record(True)
        assert await breaker.state() == CLOSED
        await feed(breaker, 0, 9)
        assert await breaker.state() == CLOSED

    run(scenario())


def test_one_failed_probe_reopens_with_a_new_cooldown(make):
    async def scenario():
        breaker = make()
        await feed(breaker, 0, 10)
        make.clock.advance(31)
        assert (await breaker.allow()).allowed
        await breaker.record(False)
        decision = await breaker.allow()
        assert await breaker.state() == OPEN and not decision.allowed
        assert 29 < decision.retry_after <= 30

    run(scenario())


def test_close_threshold_is_strictly_below_ten_percent(make):
    async def scenario():
        settings = BreakerSettings(probe_calls=20)
        one = make(settings=settings, shared="one")
        await feed(one, 0, 10)
        make.clock.advance(31)
        for _ in range(19):
            await one.allow()
            await one.record(True)
        await one.allow()
        await one.record(False)
        assert await one.state() == CLOSED
        two = make(settings=settings, shared="two")
        await feed(two, 0, 10)
        make.clock.advance(31)
        await two.allow()
        await two.record(False)
        await two.allow()
        await two.record(False)
        assert await two.state() == OPEN

    run(scenario())


def test_outcomes_while_open_do_not_change_the_state(make):
    async def scenario():
        breaker = make()
        await feed(breaker, 0, 10)
        await feed(breaker, 100, 0)
        assert await breaker.state() == OPEN

    run(scenario())


def test_replicas_sharing_a_store_see_one_breaker(make):
    async def scenario():
        first, second = make(shared="s"), make(shared="s")
        await feed(first, 0, 6)
        await feed(second, 0, 4)
        assert await first.state() == OPEN and await second.state() == OPEN

    run(scenario())


def test_transitions_are_reported_in_order(make):
    async def scenario():
        seen = []
        breaker = make(on_transition=lambda name, old, new: seen.append((old, new)))
        await feed(breaker, 0, 10)
        make.clock.advance(31)
        for _ in range(10):
            await breaker.allow()
            await breaker.record(True)
        assert seen == [(CLOSED, OPEN), (HALF_OPEN, CLOSED)]

    run(scenario())


def test_abandoned_probe_state_expires_and_does_not_block_forever(make):
    async def scenario():
        breaker = make()
        await feed(breaker, 0, 10)
        make.clock.advance(31)
        for _ in range(12):
            await breaker.allow()
        make.clock.advance(1000)
        assert (await breaker.allow()).allowed

    run(scenario())


@pytest.mark.parametrize("kwargs", [
    {"open_ratio": 1.0}, {"open_ratio": 0.0}, {"close_ratio": 0.6}, {"close_ratio": 0.0},
    {"window_seconds": 0}, {"min_calls": 0}, {"probe_calls": 0}, {"cooldown_seconds": -1},
])
def test_invalid_breaker_settings_are_rejected(kwargs):
    with pytest.raises(SettingsError):
        BreakerSettings(**kwargs)


def test_settings_default_to_the_rc_policy():
    breaker = BreakerSettings.from_env({})
    assert (breaker.window_seconds, breaker.min_calls, breaker.open_ratio, breaker.close_ratio) == (300.0, 10, 0.5, 0.1)
    assert BufferSettings.from_env({}).ttl_seconds == 600
    alerts = AlertSettings.from_env({})
    assert alerts.queue_depth_limit == 10000 and alerts.webhook_url is None


def test_settings_are_read_from_the_environment():
    breaker = BreakerSettings.from_env({"EVENT_BREAKER_MIN_CALLS": "20", "EVENT_BREAKER_OPEN_RATIO": "0.7"})
    assert breaker.min_calls == 20 and breaker.open_ratio == 0.7
    assert AlertSettings.from_env({"EVENT_ALERT_WEBHOOK_URL": " https://alerts.test/hook "}).webhook_url == "https://alerts.test/hook"


@pytest.mark.parametrize("env", [
    {"EVENT_BREAKER_MIN_CALLS": "abc"}, {"EVENT_BREAKER_MIN_CALLS": "0"}, {"EVENT_BREAKER_OPEN_RATIO": "nan"},
    {"EVENT_BREAKER_OPEN_RATIO": "1.5"}, {"EVENT_BREAKER_WINDOW_SECONDS": "-5"}, {"EVENT_BREAKER_PROBE_CALLS": "1000"},
    {"EVENT_BREAKER_OPEN_RATIO": "0.1", "EVENT_BREAKER_CLOSE_RATIO": "0.5"},
])
def test_bad_environment_values_stop_the_start(env):
    with pytest.raises(SettingsError):
        BreakerSettings.from_env(env)


@pytest.mark.parametrize("url", ["ftp://x.test/", "javascript:alert(1)", "alerts.test/hook"])
def test_alert_webhook_must_be_http_or_https(url):
    with pytest.raises(SettingsError):
        AlertSettings.from_env({"EVENT_ALERT_WEBHOOK_URL": url})
