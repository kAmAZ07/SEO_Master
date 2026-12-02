"""Обход сайта для аудита.

Обход работает через `AuditFetcher` / `SafeHttpClient`: адреса
проверяются при соединении, редиректы, размеры и время ограничены, бюджет задания общий.
Область обхода задана origin и префиксом пути исходного URL. Правила robots.txt
применяются к навигации в пределах этой области.

Root, seed и ссылки страниц проходят одну нормализацию (`url_normalizer`, политика url-norm-v1)
и одну дедупликацию. Страница, у которой после редиректа оказался уже обработанный адрес,
повторно не записывается. Исходный адрес и причины эквивалентности сохраняются в записи страницы.
"""
from __future__ import annotations

import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from bs4 import BeautifulSoup
from shared.netpolicy import NetPolicyError
from shared.projects.scope import ProjectScope, scope_from_url

from services.audit_service.netio import AuditFetcher, BudgetExhausted
from services.audit_service.analyzers.robots_checker import RobotsInfo
from services.audit_service.crawler.url_normalizer import (
    NORMALIZATION_VERSION,
    NormalizedUrl,
    UrlNormalizationError,
    normalize_link,
    normalize_url,
)

ProgressCallback = Callable[..., Awaitable[None]]
# Очередь не растёт бесконечно: ссылок принимается не больше, чем вдвое больше лимита страниц.
_FRONTIER_FACTOR = 2


@dataclass
class CrawledPage:
    url: str
    status_code: int | None
    final_url: str | None
    html: str | None
    title: str | None
    description: str | None
    h1: str | None
    links: list[str]
    error: str | None
    h1_count: int = 0
    source_url: str | None = None  # как адрес был найден, если он отличается от нормализованного
    url_equivalence: list[str] = field(default_factory=list)  # причины эквивалентности (url-norm-v1)


def _extract_basic(html: str) -> tuple[str | None, str | None, str | None, list[str], int]:
    soup = BeautifulSoup(html, "lxml")
    title = soup.title.text.strip() if soup.title and soup.title.text else None
    desc = None
    m = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    if m and m.get("content"):
        desc = m["content"].strip()
    h1_nodes = [h for h in soup.find_all("h1") if h.get_text(strip=True)]
    h1 = h1_nodes[0].get_text(strip=True) if h1_nodes else None
    links = [a.get("href") for a in soup.find_all("a") if a.get("href")]
    return title, desc, h1, links, len(h1_nodes)


def _decode_body(body: bytes, content_type: str) -> str:
    match = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    for encoding in ([match.group(1)] if match else []) + ["utf-8"]:
        try:
            return body.decode(encoding, errors="replace")
        except LookupError:
            continue
    return body.decode("utf-8", errors="replace")


def _is_html(content_type: str) -> bool:
    lowered = (content_type or "").lower()
    return not lowered or "html" in lowered


def _failed_page(url: str, error: str, status: int | None = None, final_url: str | None = None) -> CrawledPage:
    return CrawledPage(url=url, status_code=status, final_url=final_url, html=None, title=None,
                       description=None, h1=None, links=[], error=error)


@dataclass
class _Stats:
    timeout: int = 0
    ssl: int = 0
    redirect_loop: int = 0
    server_error: int = 0
    blocked: int = 0
    non_html: int = 0
    redirect_duplicates: int = 0
    anti_bot_detected: bool = False
    spa_detected: bool = False
    max_depth_reached: int = 0
    truncated_reason: str | None = None


class _Frontier:
    """Очередь обхода с дедупликацией по нормализованному адресу."""

    def __init__(self, capacity: int, scope: ProjectScope, max_depth: int):
        self.scope = scope
        self._max_depth = max_depth
        self._queue: deque[tuple[NormalizedUrl, int]] = deque()
        self._queued: set[str] = set()
        self._visited: set[str] = set()
        self._capacity = capacity

    def __bool__(self) -> bool:
        return bool(self._queue)

    @property
    def attempted(self) -> int:
        return len(self._visited)

    def offer(self, link: NormalizedUrl, depth: int) -> bool:
        if link.url in self._visited or link.url in self._queued:
            return False
        if len(self._visited) + len(self._queue) >= self._capacity:
            return False
        self._queue.append((link, depth))
        self._queued.add(link.url)
        return True

    def expand(self, links: list[NormalizedUrl], depth: int) -> None:
        """Ставит в очередь ссылки страницы глубины `depth`, если глубина ещё позволяет."""
        if depth < self._max_depth:
            for child in links:
                self.offer(child, depth + 1)

    def next(self) -> tuple[NormalizedUrl, int] | None:
        while self._queue:
            link, depth = self._queue.popleft()
            self._queued.discard(link.url)
            if link.url not in self._visited:
                self._visited.add(link.url)
                return link, depth
        return None

    def claim(self, url: str) -> bool:
        """Помечает адрес обработанным. False, если страница с таким адресом уже обработана."""
        if url in self._visited:
            return False
        self._visited.add(url)
        return True


def _root_link(root_url: str) -> NormalizedUrl:
    try:
        return normalize_url(root_url)
    except UrlNormalizationError:
        return NormalizedUrl(original=root_url, url=root_url)


def _seed_links(seeds: Sequence[str], scope: ProjectScope) -> list[NormalizedUrl]:
    """Seed проходят ту же нормализацию и проверку области, что и ссылки: чужой адрес в обход не попадает."""
    links = []
    for seed in seeds:
        try:
            link = normalize_url(str(seed))
        except UrlNormalizationError:
            continue
        if scope.contains(link.url):
            links.append(link)
    return links


def _failure_code(exc: NetPolicyError, stats: _Stats) -> str:
    if exc.code == "timeout":
        stats.timeout += 1
        return "timeout"
    if exc.code == "tls_error":
        stats.ssl += 1
        return "ssl_error"
    if exc.code in ("redirect_loop", "redirect_limit"):
        stats.redirect_loop += 1
        return "redirect_loop"
    if exc.is_policy_block:
        stats.blocked += 1
        return f"blocked_{exc.code}"
    return exc.code


def _page_links(html: str, base: str, scope: ProjectScope) -> list[NormalizedUrl]:
    _, _, _, raw_links, _ = _extract_basic(html)
    found: dict[str, NormalizedUrl] = {}
    for href in raw_links:
        link = normalize_link(base, href)
        if link is not None and link.url not in found and scope.contains(link.url):
            found[link.url] = link
    return list(found.values())


def _looks_like_spa(html: str, title: str | None, description: str | None, h1: str | None) -> bool:
    if title is not None or description is not None or h1 is not None:
        return False
    return len(BeautifulSoup(html, "lxml").get_text(" ", strip=True)) < 30


def _build_page(link: NormalizedUrl, fetched, links: list[NormalizedUrl]) -> CrawledPage:
    title, description, h1, _, h1_count = _extract_basic(fetched.html) if fetched.html else (None, None, None, [], 0)
    return CrawledPage(
        url=link.url, status_code=fetched.status, final_url=fetched.final_url, html=fetched.html, title=title,
        description=description, h1=h1, links=[item.url for item in links], error=None, h1_count=h1_count,
        source_url=link.original if link.changed else None, url_equivalence=list(link.reasons),
    )


def _summary(pages: list[CrawledPage], frontier: _Frontier, stats: _Stats, max_pages: int, max_depth: int) -> dict:
    return {
        "coverage": {
            "attempted": frontier.attempted,
            "processed": sum(page.error is None for page in pages),
            "max_pages": max_pages,
            "max_depth": max_depth,
            "max_depth_reached": stats.max_depth_reached,
        },
        "timeout_count": stats.timeout,
        "ssl_errors_count": stats.ssl,
        "redirect_loops_count": stats.redirect_loop,
        "server_errors_count": stats.server_error,
        "blocked_pages_count": stats.blocked,
        "non_html_skipped": stats.non_html,
        "redirect_duplicates_skipped": stats.redirect_duplicates,
        "anti_bot_detected": stats.anti_bot_detected,
        "spa_detected": stats.spa_detected,
        "truncated_reason": stats.truncated_reason,
        "url_normalization": NORMALIZATION_VERSION,
    }


@dataclass
class _Fetched:
    status: int | None
    final_url: str | None
    html: str | None  # None: не HTML


async def _fetch(fetcher: AuditFetcher, url: str) -> _Fetched:
    response = await fetcher.fetch(url, kind="page")
    content_type = response.headers.get("content-type", "")
    html = _decode_body(response.body, content_type) if _is_html(content_type) else None
    return _Fetched(response.status, response.final_url, html)


def _final_link(fetched: _Fetched) -> NormalizedUrl | None:
    if not fetched.final_url:
        return None
    try:
        return normalize_url(fetched.final_url)
    except UrlNormalizationError:
        return None


_STOP = object()


async def _visit(fetcher: AuditFetcher, robots: Optional[RobotsInfo], link: NormalizedUrl, depth: int, stats: _Stats):
    """Запрос одной страницы: `_Fetched`, готовая запись об ошибке, None (пропуск) или `_STOP` (бюджет исчерпан)."""
    if robots is not None and not robots.can_fetch(link.url):
        stats.blocked += 1
        return None
    stats.max_depth_reached = max(stats.max_depth_reached, depth)
    try:
        return await _fetch(fetcher, link.url)
    except BudgetExhausted as exc:
        stats.truncated_reason = exc.reason
        return _STOP
    except NetPolicyError as exc:
        return _failed_page(link.url, _failure_code(exc, stats))


async def crawl_public(
    root_url: str,
    max_pages: int = 10,
    max_depth: int = 2,
    *,
    fetcher: Optional[AuditFetcher] = None,
    robots: Optional[RobotsInfo] = None,
    on_progress: Optional[ProgressCallback] = None,
    seeds: Sequence[str] = (),
) -> dict:
    fetcher = fetcher or AuditFetcher.create()
    root = _root_link(root_url)
    scope = scope_from_url(root.url)
    frontier = _Frontier(_FRONTIER_FACTOR * max_pages, scope, max_depth)
    for start in (root, *_seed_links(seeds, scope)):
        frontier.offer(start, 0)
    pages: list[CrawledPage] = []
    stats = _Stats()
    while frontier and len(pages) < max_pages:
        item = frontier.next()
        if item is None:
            break
        link, depth = item
        outcome = await _visit(fetcher, robots, link, depth, stats)
        if outcome is _STOP:
            break
        if isinstance(outcome, _Fetched):
            outcome = _accept(outcome, link, depth, frontier, stats)
        if outcome is not None:
            pages.append(outcome)
            await _report_progress(on_progress, pages, max_pages)
    return {"root_url": root_url, "pages": [page.__dict__ for page in pages],
            "summary": _summary(pages, frontier, stats, max_pages, max_depth)}


async def _report_progress(on_progress: Optional[ProgressCallback], pages: list, max_pages: int) -> None:
    if on_progress:
        await on_progress("crawl", pages_done=len(pages), pages_max=max_pages)


def _accept(fetched: _Fetched, link: NormalizedUrl, depth: int, frontier: _Frontier, stats: _Stats) -> CrawledPage | None:
    """Решает судьбу полученной страницы: запись, пропуск (не HTML, дубль после редиректа) и расширение очереди."""
    if fetched.html is None:
        stats.non_html += 1
        return _failed_page(link.url, "not_html", fetched.status, fetched.final_url) if depth == 0 else None
    final = _final_link(fetched)
    if final is not None and final.url != link.url and not frontier.claim(final.url):
        stats.redirect_duplicates += 1
        return None
    if fetched.status in (403, 429):
        stats.anti_bot_detected = True
    if fetched.status and 500 <= fetched.status <= 599:
        stats.server_error += 1
    links = _page_links(fetched.html, fetched.final_url or link.url, frontier.scope)
    page = _build_page(link, fetched, links)
    stats.spa_detected = stats.spa_detected or _looks_like_spa(fetched.html, page.title, page.description, page.h1)
    frontier.expand(links, depth)
    return page
