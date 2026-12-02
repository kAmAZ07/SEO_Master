"""Предложения внутренней перелинковки (версия `internal_links_v1`, ТЗ §9.2, AC-05).

Предлагается ссылка со страницы-источника на страницу-цель, если в тексте источника уже есть тематическая
фраза цели (h1, заголовок или заданное ключевое слово). Только между страницами одного проекта: ответ 200,
не noindex, канонический адрес, не в списке запрещённых; нет самоссылок, повторов и уже существующих ссылок.
Не больше трёх предложений на страницу и не ближе 20 слов друг к другу. Плагин WordPress внутренние ссылки
не пишет, поэтому каждое предложение это ручная задача (`manual`), а не заявка на автоматическую запись.
"""
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from services.semantic_service.analysis.text import STOPWORDS, tokens

LINKS_VERSION = "internal_links_v1"
MAX_PAGES = 200
MAX_PER_SOURCE = 3
MAX_TOTAL = 50
MIN_GAP_TOKENS = 20
MAX_ANCHOR_TOKENS = 6
CONTEXT_TOKENS = 6
MANUAL_REASON = "cms_plugin_has_no_internal_link_write"
_TITLE_SPLIT = re.compile(r"\s[|–—-]\s|\s*[|]\s*")


@dataclass(frozen=True)
class Page:
    url: str
    words: tuple[str, ...]
    phrases: tuple[tuple[tuple[str, ...], str], ...]
    links: frozenset[str]


def canonical_url(value: object) -> str | None:
    """Адрес без фрагмента, с нижним регистром схемы и хоста. Не http(s) или без хоста: `None`."""
    if not isinstance(value, str):
        return None
    parts = urlsplit(value.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    netloc = parts.hostname.lower() + (f":{parts.port}" if parts.port and parts.port not in (80, 443) else "")
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", parts.query, ""))


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _candidates(raw: dict) -> list[tuple[tuple[str, ...], str]]:
    """Тематические фразы страницы: h1, части заголовка, заданные ключевые слова. Однословные только заданные."""
    found: list[tuple[tuple[str, ...], str]] = []
    texts = [("h1", raw.get("h1"))] + [("title", s) for s in _TITLE_SPLIT.split(str(raw.get("title") or ""))]
    texts += [("keyword", k) for k in raw.get("keywords") or []]
    for origin, text in texts:
        words = tuple(tokens(text if isinstance(text, str) else ""))
        usable = 0 < len(words) <= MAX_ANCHOR_TOKENS and not all(w in STOPWORDS for w in words)
        if usable and (len(words) > 1 or origin == "keyword"):
            found.append((words, origin))
    return sorted(set(found), key=lambda item: (-len(item[0]), item[1], item[0]))


def reject_reason(raw: object, origin: str, forbidden: frozenset[str]) -> tuple[str | None, str | None]:
    """Канонический адрес страницы и причина отказа (если страница не годится ни как источник, ни как цель)."""
    if not isinstance(raw, dict):
        return None, "page_not_an_object"
    url = canonical_url(raw.get("url"))
    if url is None:
        return None, "url_invalid"
    if _origin(url) != origin:
        return url, "outside_project_origin"
    if raw.get("status_code") != 200:
        return url, "status_not_200"
    if url in forbidden:
        return url, "forbidden_url"
    if raw.get("noindex"):
        return url, "noindex"
    canonical = canonical_url(raw.get("canonical")) if raw.get("canonical") else url
    return (url, None) if canonical == url else (url, "non_canonical")


def _page(raw: dict, url: str) -> Page:
    links = frozenset(u for u in (canonical_url(link) for link in raw.get("links") or []) if u)
    return Page(url, tuple(tokens(raw.get("text"))), tuple(_candidates(raw)), links)


def _find(words: tuple[str, ...], phrase: tuple[str, ...]) -> int | None:
    size = len(phrase)
    for index in range(len(words) - size + 1):
        if words[index:index + size] == phrase:
            return index
    return None


def _candidate_links(source: Page, target: Page) -> dict | None:
    if source.url == target.url or target.url in source.links:
        return None
    for phrase, origin in target.phrases:
        index = _find(source.words, phrase)
        if index is not None:
            return {"source_url": source.url, "target_url": target.url, "anchor": " ".join(phrase),
                    "phrase_origin": origin, "score": len(phrase) * 10, "index": index}
    return None


def _decorate(item: dict, source: Page) -> dict:
    index, size = item.pop("index"), len(item["anchor"].split())
    start, end = max(0, index - CONTEXT_TOKENS), index + size + CONTEXT_TOKENS
    item["position"] = {"token_index": index, "tokens_total": len(source.words),
                        "relative": round(index / len(source.words), 3)}
    item["context"] = " ".join(source.words[start:end])
    item.update(reason_code="anchor_phrase_in_source_text", execution_mode="manual", manual_reason=MANUAL_REASON)
    return item


def _pick(options: list[dict]) -> list[dict]:
    """Лучшие предложения источника: не больше MAX_PER_SOURCE и не ближе MIN_GAP_TOKENS друг к другу."""
    chosen: list[dict] = []
    for item in sorted(options, key=lambda o: (-o["score"], o["index"], o["target_url"])):
        if len(chosen) < MAX_PER_SOURCE and all(abs(item["index"] - c["index"]) >= MIN_GAP_TOKENS for c in chosen):
            chosen.append(item)
    return chosen


def suggest_internal_links(pages: list | None, root_url: str, forbidden_urls: list | None = None) -> dict:
    base = {"version": LINKS_VERSION, "params": {"max_per_source": MAX_PER_SOURCE, "max_total": MAX_TOTAL,
                                                  "min_gap_tokens": MIN_GAP_TOKENS, "max_pages": MAX_PAGES}}
    root = canonical_url(root_url)
    if root is None:
        return {**base, "status": "unavailable", "reason": "root_url_invalid", "suggestions": [], "rejected_pages": []}
    forbidden = frozenset(u for u in (canonical_url(v) for v in forbidden_urls or []) if u)
    eligible, rejected = _eligible(list(pages or [])[:MAX_PAGES], _origin(root), forbidden)
    if len(eligible) < 2:
        return {**base, "status": "unavailable", "reason": "fewer_than_two_eligible_pages", "suggestions": [],
                "rejected_pages": rejected}
    suggestions = _all_suggestions(eligible)
    return {**base, "status": "ok", "reason": None, "suggestions": suggestions[:MAX_TOTAL],
            "truncated": len(suggestions) > MAX_TOTAL, "pages_considered": len(eligible), "rejected_pages": rejected}


def _eligible(pages: list, origin: str, forbidden: frozenset[str]) -> tuple[list[Page], list[dict]]:
    eligible: dict[str, Page] = {}
    rejected: list[dict] = []
    for raw in pages:
        url, reason = reject_reason(raw, origin, forbidden)
        if reason:
            rejected.append({"url": url, "reason": reason})
        elif url in eligible:
            rejected.append({"url": url, "reason": "duplicate_page"})
        else:
            eligible[url] = _page(raw, url)
    return list(eligible.values()), rejected


def _all_suggestions(pages: list[Page]) -> list[dict]:
    result: list[dict] = []
    for source in sorted(pages, key=lambda p: p.url):
        options = [c for c in (_candidate_links(source, target) for target in pages) if c]
        result.extend(_decorate(item, source) for item in _pick(options))
    return sorted(result, key=lambda s: (-s["score"], s["source_url"], s["target_url"]))
