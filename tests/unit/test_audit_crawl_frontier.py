"""AL-8: frontier полного обхода: одна нормализация и дедупликация для seed, ссылок и редиректов (services/audit_service/crawler)."""
import asyncio

import pytest

pytest.importorskip("bs4")
pytest.importorskip("lxml")
pytest.importorskip("pydantic_settings")

from services.audit_service.crawler.public_crawler import crawl_public
from services.audit_service.netio import AuditFetcher, Budget, build_policy
from tests.fixtures.public_site import BASE, FixtureClient, Resp, html_page


def crawl(site, *, seeds=(), robots=None, **kwargs):
    client = FixtureClient(site)
    fetcher = AuditFetcher(client=client, budget=Budget(deadline_s=30), base_policy=build_policy())
    result = asyncio.run(crawl_public(f"{BASE}/", fetcher=fetcher, seeds=seeds, robots=robots, **kwargs))
    return result, client


def paths(client):
    return [url.removeprefix(BASE) for _method, url in client.requests]


def page_urls(result):
    return [page["url"].removeprefix(BASE) for page in result["pages"]]


def test_equivalent_spellings_of_one_page_are_fetched_once():
    site = {
        "/": Resp(body=html_page(links=["/a", "/a#top", "/a?utm_source=mail", f"{BASE}:443/a", "/%61", "/a/../a", "HTTPS://FIXTURE.test/a"])),
        "/a": Resp(body=html_page(title="Страница A")),
    }
    result, client = crawl(site)
    assert paths(client) == ["/", "/a"]
    assert page_urls(result) == ["/", "/a"]


def test_original_address_and_reasons_are_kept_for_the_page():
    site = {"/": Resp(body=html_page(links=["/a?utm_source=mail#top"])), "/a": Resp(body=html_page())}
    result, _ = crawl(site)
    root, child = result["pages"]
    assert root["source_url"] is None and root["url_equivalence"] == []
    assert child["url"] == f"{BASE}/a"
    assert child["source_url"] == f"{BASE}/a?utm_source=mail#top"
    assert child["url_equivalence"] == ["fragment_removed", "tracking_params_removed"]
    assert result["summary"]["url_normalization"] == "url-norm-v1"


def test_different_pages_are_not_merged():
    site = {
        "/": Resp(body=html_page(links=["/a", "/a/", "/A", "/a?id=1", "/a?id=2"])),
    }
    _, client = crawl(site)
    assert paths(client) == ["/", "/a", "/a/", "/A", "/a?id=1", "/a?id=2"]


def test_empty_path_segment_is_ambiguous_and_stays_out_of_scope():
    """Нормализатор хранит `//` как есть, а область проекта такие адреса отвергает: страница не запрашивается."""
    _, client = crawl({"/": Resp(body=html_page(links=["/a//b"]))})
    assert paths(client) == ["/"]


def test_in_scope_seed_is_crawled_even_without_a_link_to_it():
    site = {"/": Resp(body=html_page()), "/landing": Resp(body=html_page(title="Лендинг"))}
    result, client = crawl(site, seeds=[f"{BASE}/landing#promo"])
    assert paths(client) == ["/", "/landing"]
    assert result["pages"][1]["source_url"] == f"{BASE}/landing#promo"


def test_seed_equal_to_root_or_repeated_is_not_fetched_twice():
    site = {"/": Resp(body=html_page()), "/x": Resp(body=html_page())}
    _, client = crawl(site, seeds=[f"{BASE}/", "HTTPS://FIXTURE.TEST:443/", f"{BASE}/x", f"{BASE}/x?utm_campaign=1"])
    assert paths(client) == ["/", "/x"]


@pytest.mark.parametrize("seed", [
    "https://other.test/x", "https://sub.fixture.test/x", "http://fixture.test/x:8080", "ftp://fixture.test/x",
    "https://user@fixture.test/x", "not a url", "", "/relative",
])
def test_out_of_scope_or_invalid_seed_never_reaches_the_network(seed):
    site = {"/": Resp(body=html_page())}
    result, client = crawl(site, seeds=[seed])
    assert paths(client) == ["/"]
    assert len(result["pages"]) == 1


def test_seed_outside_the_path_prefix_of_the_root_is_ignored():
    client = FixtureClient({"/docs/": Resp(body=html_page()), "/other": Resp(body=html_page())})
    fetcher = AuditFetcher(client=client, budget=Budget(deadline_s=30), base_policy=build_policy())
    asyncio.run(crawl_public(f"{BASE}/docs/", fetcher=fetcher, seeds=[f"{BASE}/other", f"{BASE}/docs/ok"]))
    assert paths(client) == ["/docs/", "/docs/ok"]


def test_robots_applies_to_seeds_like_to_links():
    site = {"/": Resp(body=html_page()), "/private": Resp(body=html_page())}

    class Deny:
        def can_fetch(self, url):
            return not url.endswith("/private")

    result, client = crawl(site, seeds=[f"{BASE}/private"], robots=Deny())
    assert paths(client) == ["/"]
    assert result["summary"]["blocked_pages_count"] == 1


def test_page_redirecting_to_an_already_crawled_address_is_recorded_once():
    site = {
        "/": Resp(body=html_page(links=["/new", "/old"])),
        "/new": Resp(body=html_page(title="Новая")),
        "/old": Resp(status=301, redirect="/new"),
    }
    result, _ = crawl(site)
    assert page_urls(result) == ["/", "/new"]
    assert result["summary"]["redirect_duplicates_skipped"] == 1


def test_redirect_target_is_not_fetched_again_when_linked_later():
    site = {
        "/": Resp(body=html_page(links=["/old", "/new"])),
        "/new": Resp(body=html_page(title="Новая")),
        "/old": Resp(status=301, redirect="/new"),
    }
    result, client = crawl(site)
    assert page_urls(result) == ["/", "/old"]
    assert result["pages"][1]["final_url"] == f"{BASE}/new"
    assert paths(client).count("/new") == 1


def test_duplicate_queue_entries_do_not_consume_the_page_limit():
    links = ["/a"] * 30 + ["/b", "/c"]
    site = {"/": Resp(body=html_page(links=links)), "/a": Resp(body=html_page()), "/b": Resp(body=html_page()), "/c": Resp(body=html_page())}
    result, _ = crawl(site, max_pages=4)
    assert page_urls(result) == ["/", "/a", "/b", "/c"]


def test_queue_is_bounded_by_twice_the_page_limit():
    links = [f"/p{i}" for i in range(200)]
    site = {"/": Resp(body=html_page(links=links))}
    result, client = crawl(site, max_pages=5)
    assert len(result["pages"]) == 5
    assert len(client.requests) == 5


def test_depth_limit_is_respected_for_normalized_links():
    site = {"/": Resp(body=html_page(links=["/l1"])), "/l1": Resp(body=html_page(links=["/l2"])), "/l2": Resp(body=html_page(links=["/l3"]))}
    result, _ = crawl(site, max_depth=1)
    assert page_urls(result) == ["/", "/l1"]
    assert result["summary"]["coverage"]["max_depth_reached"] == 1


def test_fragment_only_and_non_http_links_are_not_followed():
    site = {"/": Resp(body=html_page(links=["#top", "mailto:a@b.c", "tel:+7", "javascript:void(0)", "data:text/plain,x"]))}
    _, client = crawl(site)
    assert paths(client) == ["/"]


@pytest.fixture(autouse=True)
def no_pagespeed(monkeypatch):
    """Полный аудит запрашивает PageSpeed; сеть в unit-тестах запрещена."""
    from services.audit_service.analyzers import cwv_analyzer

    async def unavailable(url, strategy="mobile", timeout=15.0):
        return None, "unavailable"

    monkeypatch.setattr(cwv_analyzer, "fetch_pagespeed_result", unavailable)


def run_core(site, *, mode, options):
    from services.audit_service.crawler.technical_audit import run_audit_core

    client = FixtureClient(site)
    fetcher = AuditFetcher(client=client, budget=Budget(deadline_s=30), base_policy=build_policy())
    result = asyncio.run(run_audit_core(root_url=f"{BASE}/", mode=mode, project_id=None, options=options, fetcher=fetcher))
    return result, client


def test_full_audit_takes_seeds_from_options():
    site = {"/": Resp(body=html_page()), "/landing": Resp(body=html_page())}
    _, client = run_core(site, mode="full", options={"max_pages": 5, "seeds": [f"{BASE}/landing"]})
    assert "/landing" in paths(client)


def test_public_audit_ignores_seeds():
    site = {"/": Resp(body=html_page()), "/landing": Resp(body=html_page())}
    _, client = run_core(site, mode="public", options={"seeds": [f"{BASE}/landing"]})
    assert "/landing" not in paths(client)


def test_js_render_never_starts_a_browser(monkeypatch):
    """Без изолированного egress браузер не запускается: даже импорт playwright запрещён."""
    import builtins
    import sys

    real_import = builtins.__import__

    def guarded(name, *args, **kwargs):
        if name.split(".")[0] in {"playwright", "selenium", "pyppeteer"}:
            raise AssertionError(f"браузерный модуль {name} импортирован")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded)
    loaded_before = {name for name in sys.modules if name.split(".")[0] == "playwright"}
    result, _ = run_core({"/": Resp(body=html_page())}, mode="full", options={"js_render": True, "max_pages": 2})
    assert result["summary"]["js_render_used"] is False
    assert result["summary"]["checks"]["js_render"]["status"] == "unavailable"
    assert "js_render_unavailable" in result["summary"]["partial_reasons"]
    assert {name for name in sys.modules if name.split(".")[0] == "playwright"} == loaded_before
