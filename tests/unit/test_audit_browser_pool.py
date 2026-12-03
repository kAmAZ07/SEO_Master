"""Пул браузеров (ТЗ §7.2, §15.3, AL-12): размер, изоляция, закрытие, перезапуск, пределы, отказ без egress-защиты."""
from __future__ import annotations

import asyncio
import unittest

from services.audit_service.crawler.browser_pool import (
    BrowserPool,
    RenderError,
    RenderLimits,
    RenderedPage,
)


class FakeContext:
    def __init__(self, browser: "FakeBrowser") -> None:
        self.browser, self.closed = browser, False

    async def render(self, url, limits):
        self.browser.backend.active += 1
        self.browser.backend.peak = max(self.browser.backend.peak, self.browser.backend.active)
        try:
            behaviour = self.browser.backend.behaviour(url)
            if behaviour == "hang":
                await asyncio.sleep(3600)
            if behaviour == "crash":
                raise ConnectionError("browser died")
            if behaviour == "many":
                return RenderedPage(url, "<html/>", subrequests=limits.max_subrequests + 1)
            if behaviour == "big":
                return RenderedPage(url, "<html/>", bytes_loaded=limits.max_bytes + 1)
            await asyncio.sleep(0.01)
            return RenderedPage(url, f"<html>{url}</html>", subrequests=3, bytes_loaded=100)
        finally:
            self.browser.backend.active -= 1

    async def close(self):
        if self.browser.backend.close_hangs:
            await asyncio.sleep(3600)
        self.closed = True
        self.browser.backend.closed_contexts += 1


class FakeBrowser:
    def __init__(self, backend: "FakeBackend") -> None:
        self.backend, self.closed, self.contexts = backend, False, []

    async def new_context(self):
        ctx = FakeContext(self)
        self.contexts.append(ctx)
        return ctx

    async def close(self):
        self.closed = True


class FakeBackend:
    def __init__(self, behaviour=lambda url: "ok") -> None:
        self.behaviour, self.launched, self.active, self.peak = behaviour, [], 0, 0
        self.closed_contexts, self.close_hangs = 0, False

    async def launch(self):
        b = FakeBrowser(self)
        self.launched.append(b)
        return b


def pool(backend, **kw):
    kw.setdefault("egress_guarded", True)
    return BrowserPool(backend, **kw)


class PoolTests(unittest.IsolatedAsyncioTestCase):
    def test_size_bounds_and_default(self) -> None:
        self.assertEqual(BrowserPool(FakeBackend()).size, 2)
        for bad in (0, 6, -1):
            with self.assertRaises(ValueError):
                BrowserPool(FakeBackend(), size=bad)
        BrowserPool(FakeBackend(), size=1)
        BrowserPool(FakeBackend(), size=5)

    async def test_refuses_without_egress_guard(self) -> None:
        backend = FakeBackend()
        p = BrowserPool(backend)
        with self.assertRaises(RenderError) as cm:
            await p.render("https://a.test/")
        self.assertEqual(cm.exception.code, "isolated_egress_required")
        self.assertEqual(backend.launched, [])

    async def test_concurrency_never_exceeds_size(self) -> None:
        backend = FakeBackend()
        p = pool(backend, size=3)
        pages = await asyncio.gather(*(p.render(f"https://a.test/{i}") for i in range(20)))
        self.assertEqual(len(pages), 20)
        self.assertLessEqual(backend.peak, 3)
        self.assertEqual(p.stats.peak_busy, 3)
        self.assertLessEqual(len(backend.launched), 3)

    async def test_each_render_gets_own_context_and_all_closed(self) -> None:
        backend = FakeBackend()
        p = pool(backend, size=2)
        await asyncio.gather(*(p.render(f"https://a.test/{i}") for i in range(10)))
        contexts = [c for b in backend.launched for c in b.contexts]
        self.assertEqual(len(contexts), 10)
        self.assertTrue(all(c.closed for c in contexts))
        self.assertEqual(p.stats.contexts_leaked, 0)

    async def test_failures_close_context_and_restart_browser(self) -> None:
        backend = FakeBackend(lambda url: "crash" if "bad" in url else "ok")
        p = pool(backend, size=1)
        with self.assertRaises(RenderError) as cm:
            await p.render("https://a.test/bad")
        self.assertEqual(cm.exception.code, "browser_error")
        first = backend.launched[0]
        self.assertTrue(first.closed)
        self.assertTrue(all(c.closed for c in first.contexts))
        page = await p.render("https://a.test/good")
        self.assertIn("good", page.html)
        self.assertEqual(len(backend.launched), 2)
        self.assertEqual(p.stats.browsers_restarted, 1)
        self.assertEqual(p.stats.contexts_leaked, 0)

    async def test_timeout_closes_everything(self) -> None:
        backend = FakeBackend(lambda url: "hang")
        p = pool(backend, size=1)
        with self.assertRaises(RenderError) as cm:
            await p.render("https://a.test/", RenderLimits(deadline_s=0.05))
        self.assertEqual(cm.exception.code, "render_timeout")
        self.assertTrue(backend.launched[0].closed)
        self.assertEqual(p.stats.contexts_leaked, 0)
        self.assertEqual(backend.active, 0)

    async def test_cancellation_closes_context_and_frees_slot(self) -> None:
        backend = FakeBackend(lambda url: "hang")
        p = pool(backend, size=1)
        task = asyncio.create_task(p.render("https://a.test/", RenderLimits(deadline_s=60)))
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(p.stats.contexts_leaked, 0)
        self.assertEqual(p.stats.busy, 0)
        backend.behaviour = lambda url: "ok"
        await p.render("https://a.test/next")

    async def test_hanging_close_does_not_block_pool(self) -> None:
        import services.audit_service.crawler.browser_pool as mod

        old = mod.CLOSE_TIMEOUT_S
        mod.CLOSE_TIMEOUT_S = 0.05
        try:
            backend = FakeBackend()
            backend.close_hangs = True
            p = pool(backend, size=1)
            await p.render("https://a.test/1")
            self.assertEqual(p.stats.close_failures, 1)
            backend.close_hangs = False
            await p.render("https://a.test/2")
        finally:
            mod.CLOSE_TIMEOUT_S = old

    async def test_limits_enforced(self) -> None:
        for behaviour, code in (("many", "subrequest_limit"), ("big", "bytes_limit")):
            backend = FakeBackend(lambda url, b=behaviour: b)
            p = pool(backend, size=1)
            with self.assertRaises(RenderError) as cm:
                await p.render("https://a.test/")
            self.assertEqual(cm.exception.code, code)
            self.assertEqual(p.stats.renders_failed[code], 1)
            self.assertEqual(p.stats.contexts_leaked, 0)

    async def test_recycle_after_n_contexts(self) -> None:
        backend = FakeBackend()
        p = pool(backend, size=1, recycle_after=3)
        for i in range(7):
            await p.render(f"https://a.test/{i}")
        self.assertEqual(len(backend.launched), 3)  # 3 + 3 + 1
        self.assertTrue(backend.launched[0].closed and backend.launched[1].closed)
        self.assertEqual(p.stats.browsers_restarted, 0)  # плановая замена не считается сбоем

    async def test_close_pool(self) -> None:
        backend = FakeBackend()
        p = pool(backend, size=2)
        await asyncio.gather(p.render("https://a.test/1"), p.render("https://a.test/2"))
        await p.close()
        self.assertTrue(all(b.closed for b in backend.launched))
        with self.assertRaises(RenderError):
            await p.render("https://a.test/3")

    def test_limits_validation(self) -> None:
        for kw in ({"deadline_s": 0}, {"max_subrequests": 0}, {"max_bytes": 0}):
            with self.assertRaises(ValueError):
                RenderLimits(**kw)

    def test_module_does_not_import_playwright(self) -> None:
        import inspect

        import services.audit_service.crawler.browser_pool as m
        self.assertNotIn("import playwright", inspect.getsource(m))
        self.assertNotIn("from playwright", inspect.getsource(m))


if __name__ == "__main__":
    unittest.main()
