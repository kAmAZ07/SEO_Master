"""Корпус и раннер бенчмарка обхода (AL-12, ТЗ §15.5): детерминизм, структура, полнота на малом размере."""
import asyncio
import json

import pytest

pytest.importorskip("bs4")
pytest.importorskip("lxml")
pytest.importorskip("pydantic_settings")

from services.audit_service.schemas.audit import _default_full_audit_options
from tests.benchmark import corpus
from tests.benchmark.crawl_benchmark import _run


def test_corpus_is_deterministic_and_unique():
    first, second = corpus.build_site(), corpus.build_site()
    assert list(first) == list(second)
    assert all(first[p].body == second[p].body for p in first)
    paths = corpus.page_paths()
    assert len(paths) == len(set(paths)) == corpus.DEFAULT_PAGES == 1000


def test_every_page_is_reachable_within_depth_4():
    site = corpus.build_site()
    import re

    seen, frontier, depth = {"/"}, ["/"], 0
    while frontier and depth < 4:
        nxt = []
        for path in frontier:
            for href in re.findall(r'<a href="([^"]+)"', site[path].body):
                if href not in seen:
                    seen.add(href)
                    nxt.append(href)
        frontier, depth = nxt, depth + 1
    assert seen == set(corpus.page_paths())


def test_corpus_matches_default_full_audit_budget():
    options = _default_full_audit_options()
    assert corpus.DEFAULT_PAGES == options.max_pages == 1000
    assert options.max_depth >= 3  # самые глубокие страницы корпуса лежат на глубине 3


def test_parent_of():
    assert corpus.parent_of("/s1/") == "/"
    assert corpus.parent_of("/s1/u2/") == "/s1/"
    assert corpus.parent_of("/s1/u2/p5") == "/s1/u2/"
    with pytest.raises(ValueError):
        corpus.parent_of("/")


@pytest.mark.parametrize("scenario", ["cpu", "audit_core", "limited_virtual"])
def test_runner_completes_small_corpus(scenario):
    result = asyncio.run(_run(60, scenario))
    json.dumps(result)
    assert result["complete"] and result["pages_crawled"] == result["unique_pages"] == 60
    if scenario == "limited_virtual":
        assert 58 <= result["virtual_elapsed_s"] <= 60  # 1 rps после всплеска 2
        assert result["peak_concurrent"] == 1


def test_audit_core_scenario_restores_pagespeed_and_never_calls_it():
    from services.audit_service.analyzers import cwv_analyzer
    from services.audit_service.integrations import psi_api

    result = asyncio.run(_run(20, "audit_core"))
    assert result["complete"]
    assert cwv_analyzer.fetch_pagespeed_result is psi_api.fetch_pagespeed_result
