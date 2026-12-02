"""Evidence is extracted from fetched HTML before committing the full audit result."""

import hashlib
import re
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

from shared.page_evidence import seal_evidence


def attach_page_evidence(pages: list, *, audit_id: str, project_id: str,
                         recorded_at: str) -> list:
    result = []
    for page in pages:
        # Never carry an untrusted or stale envelope into a new audit snapshot.
        item = {k: v for k, v in page.items() if k != "page_evidence"}
        html = item.get("html")
        status = item.get("status_code")
        if (isinstance(html, str) and html and isinstance(status, int)
                and not isinstance(status, bool) and 200 <= status < 300 and not item.get("error")):
            soup = BeautifulSoup(html, "html.parser")
            title = soup.find("title")
            description = soup.find("meta", attrs={
                "name": lambda value: isinstance(value, str) and value.lower() == "description",
            })
            jsonld = soup.find_all("script", attrs={
                "type": lambda value: isinstance(value, str) and value.strip().lower() == "application/ld+json",
            })
            lang = soup.find("html")
            facts = {
                "title": title.get_text() if title is not None else None,
                "description": description.get("content") if description is not None else None,
                "h1": [h.get_text() for h in soup.find_all("h1")],
                "lang": lang.get("lang") if lang is not None else None,
                "jsonld_present": bool(jsonld),
                # Multiple blocks are not interchangeable with a single CMS field.
                "jsonld": jsonld[0].get_text() if len(jsonld) == 1 else None,
            }
            for node in soup(["script", "style", "noscript", "template"]):
                node.decompose()
            main = soup.find("main") or soup.find("article") or soup.find("body")
            text = main.get_text(" ", strip=True) if main is not None else None
            facts["text"] = text[:50_000] if text is not None else None
            item["page_evidence"] = seal_evidence({
                "schema_version": "page_evidence_v1", "audit_id": audit_id,
                "project_id": project_id, "url": item["url"],
                "final_url": item.get("final_url") or item["url"],
                "status_code": status, "recorded_at": recorded_at,
                "text_truncated": text is not None and len(text) > 50_000,
                "html_hash": hashlib.sha256(html.encode("utf-8")).hexdigest(),
                "jsonld_blocks": len(jsonld), "facts": facts,
            })
        result.append(item)
    return result


MAX_PAGE_TEXT_CHARS = 20_000
MAX_PAGE_LINKS = 100
_ROBOTS = re.compile(r"^robots$", re.IGNORECASE)


def _same_site_links(soup: BeautifulSoup, base: str) -> list[str]:
    host = (urlsplit(base).hostname or "").lower()
    found: dict[str, None] = {}
    for anchor in soup.find_all("a", href=True):
        url = urldefrag(urljoin(base, anchor["href"].strip()))[0]
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and (parts.hostname or "").lower() == host:
            found.setdefault(url, None)
    return list(found)[:MAX_PAGE_LINKS]


def _canonical(soup: BeautifulSoup, base: str) -> str | None:
    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or []
        if "canonical" in (rel if isinstance(rel, list) else [rel]):
            return urljoin(base, link["href"].strip())
    return None


def corpus_fields(page: dict) -> dict:
    """Основной текст, внутренние ссылки, noindex и canonical страницы для анализа Semantic (ТЗ §9.2).

    Нет HTML (публичный аудит его не хранит): пустой словарь, и анализ честно опирается только на мета-поля.
    Текст берётся из `main`, `article` или `body` без скриптов и стилей и ограничен MAX_PAGE_TEXT_CHARS."""
    html = page.get("html")
    if not isinstance(html, str) or not html:
        return {}
    base = str(page.get("final_url") or page.get("url") or "")
    soup = BeautifulSoup(html, "html.parser")
    fields = {
        "links": _same_site_links(soup, base),
        "noindex": any("noindex" in str(m.get("content") or "").lower()
                       for m in soup.find_all("meta", attrs={"name": _ROBOTS})),
        "canonical": _canonical(soup, base),
    }
    for node in soup(["script", "style", "noscript", "template"]):
        node.decompose()
    main = soup.find("main") or soup.find("article") or soup.find("body")
    text = main.get_text(" ", strip=True) if main is not None else ""
    fields["text"] = text[:MAX_PAGE_TEXT_CHARS]
    fields["text_truncated"] = len(text) > MAX_PAGE_TEXT_CHARS
    return fields
