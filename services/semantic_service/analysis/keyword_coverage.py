"""Покрытие ключевых фраз текстом (версия `coverage_v1`, ТЗ §9.2).

Фраза найдена, если её токены идут в тексте подряд (`text_norm_v1`). Морфология не учитывается.
Нет текста или нет фраз: покрытие `None` со статусом `unavailable`, а не 0 %.
"""
from typing import Any, Iterable

from services.semantic_service.analysis.keywords import import_keywords
from services.semantic_service.analysis.text import tokens

COVERAGE_VERSION = "coverage_v1"
MATCHING = "token_sequence_exact_no_morphology"


def count_phrase(words: list[str], phrase: list[str]) -> int:
    """Число непересекающихся вхождений последовательности токенов."""
    size = len(phrase)
    if size == 0 or size > len(words):
        return 0
    found, index = 0, 0
    while index <= len(words) - size:
        if words[index:index + size] == phrase:
            found += 1
            index += size
        else:
            index += 1
    return found


def phrases_of(keywords: Iterable[Any] | dict | None) -> list[dict]:
    if isinstance(keywords, dict) and isinstance(keywords.get("phrases"), list):
        return keywords["phrases"]
    return import_keywords(keywords)["phrases"]


def _unavailable(reason: str, total: int) -> dict:
    return {"coverage": None, "present": [], "missing": [], "total": total, "items": [], "status": "unavailable",
            "reason": reason, "version": COVERAGE_VERSION, "matching": MATCHING}


def keyword_coverage(text: str | None, keywords: Iterable[Any] | dict | None) -> dict:
    phrases = phrases_of(keywords)
    if not phrases:
        return _unavailable("keywords_missing", 0)
    words = tokens(text)
    if not words:
        return _unavailable("target_text_missing", len(phrases))
    items = [{"phrase": p["phrase"], "count": count_phrase(words, p["tokens"])} for p in phrases]
    present = [i["phrase"] for i in items if i["count"] > 0]
    missing = [i["phrase"] for i in items if i["count"] == 0]
    return {"coverage": round(len(present) / len(items) * 100.0, 2), "present": present, "missing": missing,
            "total": len(items), "items": items, "status": "ok", "reason": None, "version": COVERAGE_VERSION,
            "matching": MATCHING}
