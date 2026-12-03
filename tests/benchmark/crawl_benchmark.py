"""Бенчмарк полного обхода на детерминированном корпусе (ТЗ §15.5, AL-12).

Запуск: `python -m tests.benchmark.crawl_benchmark --pages 1000 --repeats 3 --out docs/benchmarks/crawl-<дата>.json`

Что измеряется. Обход идёт через настоящий `crawl_public` и настоящий `AuditFetcher`, но сетевой клиент
подставной (`FixtureClient`): сети нет. Поэтому цифры показывают накладные расходы самого обхода (разбор HTML,
очередь, нормализация, проверки политики), а не скорость реального сайта.

Сценарии:
- `cpu`: без задержек и без лимитера. Время обхода, страниц в секунду, задержка на страницу, пик RSS.
- `audit_core`: полный `run_audit_core` (обход, robots, sitemap, анализаторы, проверка ссылок) без лимитера и без БД;
  PageSpeed Insights заменён заглушкой «недоступно», потому что это внешний сетевой вызов.
- `limited_virtual`: с лимитером origin по умолчанию (1 rps, всплеск 2) на виртуальных часах. Ничего не спит
  по-настоящему; результат это время, которое потребовал бы лимит. Показывает, укладывается ли обход в 30 минут.

Каждый повтор идёт в отдельном процессе, чтобы пик RSS не копился между повторами.
На Windows RSS недоступен (`peak_rss_mb` = null). Результат записывается в JSON; выводов за пределами измеренного нет.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 1
DEADLINE_S = 1800.0


def _peak_rss_mb() -> float | None:
    try:
        import resource
    except ImportError:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


async def _run(pages: int, scenario: str) -> dict:
    from services.audit_service.crawler.public_crawler import crawl_public
    from services.audit_service.crawler.rate_limit import OriginLimiter
    from services.audit_service.netio import AuditFetcher, Budget, build_policy
    from tests.benchmark.corpus import build_site
    from tests.fixtures.public_site import BASE, FixtureClient

    site = build_site(pages)
    client = FixtureClient(site)
    limiter = None
    clock_state = {"now": 0.0}
    if scenario == "limited_virtual":
        async def sleep(seconds: float) -> None:
            clock_state["now"] += seconds
            await asyncio.sleep(0)

        limiter = OriginLimiter(clock=lambda: clock_state["now"], sleep=sleep)
    fetcher = AuditFetcher(client=client, budget=Budget(deadline_s=DEADLINE_S, max_page_requests=100_000, max_aux_requests=100_000),
                           base_policy=build_policy(), limiter=limiter)
    stamps: list[float] = []

    async def on_progress(*_args, **_kwargs) -> None:
        stamps.append(time.perf_counter())

    if scenario == "audit_core":
        from services.audit_service.analyzers import cwv_analyzer
        from services.audit_service.crawler.technical_audit import run_audit_core

        async def offline_psi(url, strategy="mobile", timeout=15.0):
            return None, "benchmark_offline"  # PageSpeed это внешний API: в замер он не входит

        original_psi = cwv_analyzer.fetch_pagespeed_result
        cwv_analyzer.fetch_pagespeed_result = offline_psi
        try:
            started = time.perf_counter()
            core = await run_audit_core(root_url=f"{BASE}/", mode="full", project_id=None,
                                        options={"max_pages": pages, "max_depth": 4, "seeds": []},
                                        fetcher=fetcher, include_external_data=False, on_progress=on_progress)
            wall = time.perf_counter() - started
        finally:
            cwv_analyzer.fetch_pagespeed_result = original_psi
        crawled = [p["url"].removeprefix(BASE) for p in core.get("pages", [])]
        return _report(scenario, pages, crawled, client, wall, stamps, limiter, clock_state, extra={
            "outcome": core.get("outcome"), "findings": len(core.get("findings", [])),
            "partial_reasons": list(core.get("partial_reasons", []) or core.get("summary", {}).get("partial_reasons", []))})

    started = time.perf_counter()
    result = await crawl_public(f"{BASE}/", max_pages=pages, max_depth=4, fetcher=fetcher, on_progress=on_progress)
    wall = time.perf_counter() - started
    crawled = [page["url"].removeprefix(BASE) for page in result["pages"]]
    return _report(scenario, pages, crawled, client, wall, stamps, limiter, clock_state,
                   extra={"partial": bool(result.get("summary", {}).get("partial") or result.get("partial"))})


def _report(scenario, pages, crawled, client, wall, stamps, limiter, clock_state, extra) -> dict:
    from tests.benchmark.corpus import CORPUS_VERSION, page_paths
    from tests.fixtures.public_site import BASE

    expected = set(page_paths(pages))
    gaps = [b - a for a, b in zip(stamps, stamps[1:])] or [0.0]
    out = {
        "scenario": scenario,
        "corpus_version": CORPUS_VERSION,
        "pages_requested": pages,
        "pages_crawled": len(crawled),
        "unique_pages": len(set(crawled)),
        "complete": set(crawled) == expected and len(crawled) == len(expected),
        "http_requests": len(client.requests),
        "wall_s": round(wall, 3),
        "pages_per_s": round(len(crawled) / wall, 1) if wall else None,
        "per_page_ms_p50": round(_percentile(gaps, 0.5) * 1000, 3),
        "per_page_ms_p95": round(_percentile(gaps, 0.95) * 1000, 3),
        "peak_rss_mb": _peak_rss_mb(),
        **extra,
    }
    if limiter is not None:
        stats = limiter.stats(BASE)
        out.update(virtual_elapsed_s=round(clock_state["now"], 1), within_30_min=clock_state["now"] <= DEADLINE_S,
                   peak_concurrent=stats.peak_concurrent, requests_granted=stats.granted)
    return out


def _worker(pages: int, scenario: str) -> None:
    print(json.dumps(asyncio.run(_run(pages, scenario))))


def _environment() -> dict:
    return {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "network": "none (FixtureClient, in-process)",
    }


def _summary(runs: list[dict], key: str) -> dict | None:
    values = [r[key] for r in runs if r.get(key) is not None]
    if not values:
        return None
    return {"min": min(values), "median": statistics.median(values), "max": max(values)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pages", type=int, default=1000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--worker", choices=["cpu", "audit_core", "limited_virtual"], help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        _worker(args.pages, args.worker)
        return 0
    if args.repeats < 3:
        parser.error("для ТЗ §15.5 нужно не меньше 3 повторов")
    scenarios = []
    for name in ("cpu", "audit_core", "limited_virtual"):
        runs = []
        for _ in range(args.repeats):
            proc = subprocess.run([sys.executable, "-m", "tests.benchmark.crawl_benchmark", "--pages", str(args.pages), "--worker", name],
                                  capture_output=True, text=True, check=True)
            runs.append(json.loads(proc.stdout.strip().splitlines()[-1]))
        keys = ("wall_s", "pages_per_s", "per_page_ms_p50", "per_page_ms_p95", "peak_rss_mb", "virtual_elapsed_s")
        scenarios.append({"name": name, "runs": runs, "all_complete": all(r["complete"] for r in runs),
                          "summary": {k: s for k in keys if (s := _summary(runs, k))}})
    report = {"schema": SCHEMA, "kind": "crawl", "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "pages": args.pages, "repeats": args.repeats, "environment": _environment(), "scenarios": scenarios}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
