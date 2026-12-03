"""Лимитер нагрузки на origin (ТЗ §7.2, AL-12): скорость, всплеск, одновременность, Retry-After, бюджет."""
from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone

from services.audit_service.crawler.rate_limit import OriginLimiter, RateLimit, origin_of, parse_retry_after


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


def make(limit: RateLimit | None = None) -> tuple[OriginLimiter, FakeTime]:
    t = FakeTime()
    return OriginLimiter(limit, clock=t.clock, sleep=t.sleep), t


async def one(limiter: OriginLimiter, origin: str = "https://a.test") -> float:
    async with limiter.slot(origin):
        pass
    return limiter._clock()


class OriginTests(unittest.TestCase):
    def test_origin_normalised(self) -> None:
        self.assertEqual(origin_of("HTTPS://Example.COM:443/x?y"), "https://example.com")
        self.assertEqual(origin_of("http://a.test:8080/"), "http://a.test:8080")
        self.assertNotEqual(origin_of("http://a.test/"), origin_of("https://a.test/"))

    def test_retry_after(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(parse_retry_after("30"), 30.0)
        self.assertIsNone(parse_retry_after("soon"))
        self.assertIsNone(parse_retry_after(None))
        self.assertIsNone(parse_retry_after("-5"))
        date = (now + timedelta(seconds=90)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(parse_retry_after(date, now), 90.0)
        past = (now - timedelta(seconds=90)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(parse_retry_after(past, now), 0.0)

    def test_invalid_limit(self) -> None:
        for kw in ({"rps": 0}, {"burst": 0}, {"max_concurrent": 0}, {"max_retry_after_s": 0}):
            with self.assertRaises(ValueError):
                RateLimit(**kw)


class LimiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_burst_then_one_per_second(self) -> None:
        limiter, t = make()
        times = [await one(limiter) for _ in range(6)]
        self.assertEqual(times[:2], [0.0, 0.0])  # всплеск 2
        for a, b in zip(times[1:], times[2:]):
            self.assertAlmostEqual(b - a, 1.0, places=6)
        self.assertAlmostEqual(times[-1], 4.0, places=6)

    async def test_average_rate_never_above_rps(self) -> None:
        limiter, t = make(RateLimit(rps=2.0, burst=3))
        times = [await one(limiter) for _ in range(41)]
        self.assertLessEqual(40 / times[-1], 2.0 + 0.2)  # без всплеска: ~2 rps

    async def test_origins_independent(self) -> None:
        limiter, t = make()
        for _ in range(2):
            await one(limiter, "https://a.test")
            await one(limiter, "https://b.test")
        self.assertEqual(t.sleeps, [])

    async def test_idle_refills_only_to_burst(self) -> None:
        limiter, t = make()
        await one(limiter)
        t.now += 1000
        times = [await one(limiter) for _ in range(3)]
        self.assertEqual(times[0], times[1])
        self.assertGreater(times[2], times[1])

    async def test_concurrency_cap_and_release_on_error(self) -> None:
        limiter, _ = make(RateLimit(rps=100, burst=100, max_concurrent=2))
        gate = asyncio.Event()

        async def hold() -> None:
            async with limiter.slot("o"):
                await gate.wait()

        tasks = [asyncio.create_task(hold()) for _ in range(5)]
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(limiter.stats("o").in_flight, 2)
        gate.set()
        await asyncio.gather(*tasks)
        self.assertEqual(limiter.stats("o").peak_concurrent, 2)
        self.assertEqual(limiter.stats("o").in_flight, 0)

        with self.assertRaises(RuntimeError):
            async with limiter.slot("o"):
                raise RuntimeError("boom")
        self.assertEqual(limiter.stats("o").in_flight, 0)
        await one(limiter, "o")  # место освобождено

    async def test_retry_after_delays_and_is_capped(self) -> None:
        limiter, t = make(RateLimit(max_retry_after_s=60))
        self.assertEqual(limiter.note_retry_after("o", 10), 10)
        self.assertGreaterEqual(await one(limiter, "o"), 10)
        self.assertEqual(limiter.note_retry_after("o", 10**6), 60)
        before = t.now
        await one(limiter, "o")
        self.assertAlmostEqual(t.now - before, 60, delta=0.01)
        self.assertEqual(limiter.stats("o").delayed_by_retry_after, 2)
        self.assertEqual(limiter.note_retry_after("o", -5), 0)

    async def test_retry_after_does_not_shorten(self) -> None:
        limiter, t = make()
        limiter.note_retry_after("o", 50)
        limiter.note_retry_after("o", 1)
        self.assertGreaterEqual(await one(limiter, "o"), 50)


class FetcherIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _fetcher(self, responses, limiter, deadline_s=1000.0):
        from services.audit_service.netio import AuditFetcher, Budget
        from shared.netpolicy import FetchResult, NetPolicy

        calls: list[str] = []

        class Client:
            async def fetch(self, url, *, method, headers, policy):
                calls.append(url)
                status, hdrs = responses.pop(0) if responses else (200, {})
                return FetchResult(url, url, status, hdrs, b"", [], None, 0.0)

        policy = NetPolicy()
        return AuditFetcher(client=Client(), budget=Budget(deadline_s=deadline_s), base_policy=policy, limiter=limiter), calls

    async def test_429_retry_after_delays_next_request(self) -> None:
        limiter, t = make()
        fetcher, calls = self._fetcher([(429, {"retry-after": "20"}), (200, {})], limiter)
        r = await fetcher.fetch("https://a.test/1")
        self.assertEqual(r.status, 429)
        await fetcher.fetch("https://a.test/2")
        self.assertGreaterEqual(t.now, 20)
        self.assertEqual(len(calls), 2)

    async def test_no_limiter_means_no_change(self) -> None:
        fetcher, calls = self._fetcher([(429, {"retry-after": "20"})], None)
        self.assertEqual((await fetcher.fetch("https://a.test/1")).status, 429)
        self.assertEqual(len(calls), 1)

    async def test_slot_released_when_client_raises(self) -> None:
        from services.audit_service.netio import AuditFetcher, Budget
        from shared.netpolicy import NetPolicy

        class Boom:
            async def fetch(self, *a, **k):
                raise RuntimeError("x")

        limiter, _ = make(RateLimit(max_concurrent=1))
        fetcher = AuditFetcher(client=Boom(), budget=Budget(), base_policy=NetPolicy(), limiter=limiter)
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                await fetcher.fetch("https://a.test/")
        self.assertEqual(limiter.stats("https://a.test").in_flight, 0)

    async def test_wait_beyond_deadline_is_budget_exhausted(self) -> None:
        from services.audit_service.netio import BudgetExhausted

        limiter = OriginLimiter()  # реальные часы
        limiter.note_retry_after("https://a.test", 300)
        fetcher, calls = self._fetcher([], limiter, deadline_s=0.05)
        with self.assertRaises(BudgetExhausted):
            await fetcher.fetch("https://a.test/")
        self.assertEqual(calls, [])
        self.assertEqual(limiter.stats("https://a.test").in_flight, 0)


if __name__ == "__main__":
    unittest.main()
