"""Эталонный корпус для Content Gap и сходства (версия `reference_corpus_v1`, ТЗ §8.4, §9.2).

Тексты конкурентов пользователь импортирует сам, с адресом, датой получения и правом использования.
GSC не источник текстов конкурентов. Старый список строк `serp_top10_texts` принимается, но без
происхождения: такие элементы помечены `provenance_complete = False`, и это видно в результате.
"""
import hashlib
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable
from urllib.parse import urlsplit

from services.semantic_service.analysis.text import normalize, tokens

REFERENCE_VERSION = "reference_corpus_v1"
MAX_ITEMS = 10
MAX_ITEM_CHARS = 100_000
MAX_LICENSE_CHARS = 200


@dataclass(frozen=True)
class Reference:
    items: tuple[dict, ...] = ()
    token_lists: tuple[tuple[str, ...], ...] = ()
    rejected: tuple[dict, ...] = ()
    duplicates: int = 0
    origin: str = "none"
    truncated: bool = False
    provenance_complete: bool = False
    version: str = field(default=REFERENCE_VERSION)

    def meta(self) -> dict:
        """Описание корпуса без самих текстов: оно сохраняется вместе с результатом анализа."""
        return {"version": self.version, "origin": self.origin, "items": list(self.items), "n": len(self.items),
                "rejected": list(self.rejected), "duplicates": self.duplicates, "truncated": self.truncated,
                "provenance_complete": self.provenance_complete}


def _valid_url(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 2048:
        return False
    parts = urlsplit(value)
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def _valid_date(value: Any) -> bool:
    try:
        date.fromisoformat(str(value)[:10])
    except ValueError:
        return False
    return isinstance(value, str)


def _provenance_complete(item: dict) -> bool:
    licence = item.get("license")
    return (_valid_url(item.get("url")) and _valid_date(item.get("fetched_at"))
            and isinstance(licence, str) and 0 < len(licence.strip()) <= MAX_LICENSE_CHARS)


def _entry(raw: Any) -> tuple[dict | None, str | None]:
    item = raw if isinstance(raw, dict) else {"text": raw}
    text = item.get("text")
    if not isinstance(text, str) or not text.strip():
        return None, "text_missing"
    if len(text) > MAX_ITEM_CHARS:
        return None, "text_too_long"
    digest = hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()
    meta = {"id": digest[:16], "url": item.get("url") if _valid_url(item.get("url")) else None,
            "fetched_at": item.get("fetched_at") if _valid_date(item.get("fetched_at")) else None,
            "license": item.get("license").strip() if isinstance(item.get("license"), str) else None,
            "length": len(text)}
    meta["provenance_complete"] = _provenance_complete(item)
    return {"meta": meta, "tokens": tuple(tokens(text))}, None


def prepare_reference(items: Iterable[Any] | None = None, legacy_texts: Iterable[Any] | None = None) -> Reference:
    """Проверяет и нормализует эталоны. Явный `reference_corpus` главнее старого `serp_top10_texts`."""
    explicit = list(items) if isinstance(items, (list, tuple)) else []
    legacy = list(legacy_texts) if isinstance(legacy_texts, (list, tuple)) else []
    origin = "reference_corpus" if explicit else ("serp_top10_texts_legacy" if legacy else "none")
    source = explicit or legacy
    metas, lists, rejected, seen, duplicates = [], [], [], set(), 0
    for index, raw in enumerate(source):
        entry, reason = _entry(raw)
        if entry is None:
            rejected.append({"index": index, "reason": reason})
        elif entry["meta"]["id"] in seen:
            duplicates += 1
        elif len(metas) < MAX_ITEMS:
            seen.add(entry["meta"]["id"])
            metas.append(entry["meta"])
            lists.append(entry["tokens"])
    complete = bool(metas) and all(m["provenance_complete"] for m in metas)
    return Reference(tuple(metas), tuple(lists), tuple(rejected), duplicates, origin,
                     len(source) - len(rejected) - duplicates > MAX_ITEMS, complete)
