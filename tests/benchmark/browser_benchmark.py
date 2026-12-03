"""Бенчмарк пула браузеров на локальном сервере (ТЗ §7.2, §15.5, AL-12). Только для разработки.

Запуск: `python -m tests.benchmark.browser_benchmark --renders 60 --repeats 3 --out docs/benchmarks/browser-<дата>.json`
Нужны playwright и Chrome/Chromium (путь в `--chrome` или переменной CHROME_PATH).

Это не боевой движок. Сервис не содержит Playwright-движка: без защищённого выхода в сеть js_render в обходе
отключён (`isolated_egress_required`). Здесь пул проверяется на локальных страницах (127.0.0.1), поэтому
`egress_guarded=True` передаётся осознанно: любой запрос не на 127.0.0.1 блокируется перехватчиком.
Измеряется: рендеров в секунду, задержка, суммарная память процессов браузера (Linux, /proc), утечки контекстов,
остаточные процессы Chrome после закрытия пула (во всей системе: на машине не должно быть другого Chrome), восстановление после зависшей страницы.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCHEMA = 1


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/hang"):
            time.sleep(30)
            return
        if self.path == "/app.js":
            body, ctype = b"document.getElementById('app').textContent='rendered '+location.pathname;", "application/javascript"
        else:
            body = ("<!doctype html><html><head><title>t</title></head><body><div id=app>loading</div>"
                    "<script src=/app.js></script></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _children_rss_mb() -> float | None:
    """Сумма RSS всех потомков текущего процесса. Только Linux."""
    if not sys.platform.startswith("linux"):
        return None
    me = os.getpid()
    parents: dict[int, int] = {}
    rss: dict[int, int] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/status") as fh:
                text = fh.read()
        except OSError:
            continue
        ppid = next((int(line.split()[1]) for line in text.splitlines() if line.startswith("PPid:")), 0)
        kb = next((int(line.split()[1]) for line in text.splitlines() if line.startswith("VmRSS:")), 0)
        parents[int(entry)], rss[int(entry)] = ppid, kb
    family = {me}
    changed = True
    while changed:
        changed = False
        for pid, ppid in parents.items():
            if ppid in family and pid not in family:
                family.add(pid)
                changed = True
    return round(sum(rss[p] for p in family if p != me) / 1024, 1)


def _count_chrome(chrome: str) -> int | None:
    """Сколько процессов с исполняемым файлом браузера осталось в системе. Только Linux."""
    if not sys.platform.startswith("linux"):
        return None
    target = os.path.realpath(chrome)
    n = 0
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                if os.path.realpath(f"/proc/{entry}/exe") == target:
                    n += 1
            except OSError:
                pass
    return n


def _make_backend(chrome: str):
    from playwright.async_api import async_playwright

    from services.audit_service.crawler.browser_pool import RenderedPage

    class Ctx:
        def __init__(self, context) -> None:
            self.context = context

        async def render(self, url, limits):
            stats = {"sub": 0, "bytes": 0, "blocked": 0}

            async def route(r):
                if not r.request.url.startswith("http://127.0.0.1:"):
                    stats["blocked"] += 1
                    await r.abort()
                    return
                stats["sub"] += 1
                if stats["sub"] > limits.max_subrequests:
                    await r.abort()
                    return
                await r.continue_()

            page = await self.context.new_page()
            await page.route("**/*", route)
            await page.goto(url, wait_until="load", timeout=limits.deadline_s * 1000)
            html = await page.content()
            return RenderedPage(url, html, subrequests=stats["sub"], bytes_loaded=len(html), blocked_requests=stats["blocked"])

        async def close(self) -> None:
            await self.context.close()

    class Br:
        def __init__(self, browser) -> None:
            self.browser = browser

        async def new_context(self):
            return Ctx(await self.browser.new_context(service_workers="block"))

        async def close(self) -> None:
            await self.browser.close()

    class Backend:
        def __init__(self) -> None:
            self.pw = None

        async def launch(self):
            if self.pw is None:
                self.pw = await async_playwright().start()
            return Br(await self.pw.chromium.launch(executable_path=chrome, headless=True,
                                                    args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"]))

        async def stop(self) -> None:
            if self.pw is not None:
                await self.pw.stop()

    return Backend()


async def _scenario(chrome: str, port: int, size: int, renders: int) -> dict:
    from services.audit_service.crawler.browser_pool import BrowserPool, RenderError, RenderLimits

    backend = _make_backend(chrome)
    pool = BrowserPool(backend, size=size, egress_guarded=True)
    latencies: list[float] = []
    ok = 0
    peak = 0.0
    stop = asyncio.Event()

    async def sample() -> None:
        nonlocal peak
        while not stop.is_set():
            peak = max(peak, _children_rss_mb() or 0.0)
            await asyncio.sleep(0.1)

    sampler = asyncio.create_task(sample())

    async def one(i: int) -> None:
        nonlocal ok
        started = time.perf_counter()
        page = await pool.render(f"http://127.0.0.1:{port}/p{i}", RenderLimits(deadline_s=20))
        latencies.append(time.perf_counter() - started)
        ok += "rendered /p" in page.html

    started = time.perf_counter()
    await asyncio.gather(*(one(i) for i in range(renders)))
    wall = time.perf_counter() - started
    # Зависшая страница: рендер обязан закончиться по дедлайну, пул обязан продолжить работу.
    hang_started = time.perf_counter()
    try:
        await pool.render(f"http://127.0.0.1:{port}/hang", RenderLimits(deadline_s=2))
        hang = "no_error"
    except RenderError as exc:
        hang = exc.code
    hang_s = time.perf_counter() - hang_started
    recovered = "rendered /after" in (await pool.render(f"http://127.0.0.1:{port}/after", RenderLimits(deadline_s=20))).html
    await pool.close()
    await backend.stop()
    stop.set()
    await sampler
    await asyncio.sleep(0.5)
    lat = sorted(latencies)
    return {
        "pool_size": size, "renders": renders, "rendered_ok": ok, "wall_s": round(wall, 2),
        "renders_per_s": round(renders / wall, 2),
        "latency_ms_p50": round(lat[len(lat) // 2] * 1000, 1), "latency_ms_p95": round(lat[min(len(lat) - 1, int(len(lat) * 0.95))] * 1000, 1),
        "peak_browser_rss_mb": peak or None, "peak_busy": pool.stats.peak_busy,
        "contexts_opened": pool.stats.contexts_opened, "contexts_leaked": pool.stats.contexts_leaked,
        "browsers_launched": pool.stats.browsers_launched, "close_failures": pool.stats.close_failures,
        "hang_result": hang, "hang_took_s": round(hang_s, 2), "recovered_after_hang": recovered,
        "chrome_processes_after_close": _count_chrome(chrome),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--renders", type=int, default=60)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--sizes", default="1,2,5")
    parser.add_argument("--chrome", default=os.environ.get("CHROME_PATH", "/usr/bin/google-chrome"))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.repeats < 3:
        parser.error("для ТЗ §15.5 нужно не меньше 3 повторов")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    import importlib.metadata as md

    results = []
    for size in (int(s) for s in args.sizes.split(",")):
        runs = [asyncio.run(_scenario(args.chrome, port, size, args.renders)) for _ in range(args.repeats)]
        rates = [r["renders_per_s"] for r in runs]
        results.append({"pool_size": size, "runs": runs,
                        "renders_per_s": {"min": min(rates), "median": statistics.median(rates), "max": max(rates)}})
    report = {"schema": SCHEMA, "kind": "browser_pool", "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "renders_per_run": args.renders, "repeats": args.repeats,
              "environment": {"python": platform.python_version(), "platform": platform.platform(), "cpu_count": os.cpu_count(),
                              "playwright": md.version("playwright"), "chrome": args.chrome, "network": "127.0.0.1"},
              "results": results}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
