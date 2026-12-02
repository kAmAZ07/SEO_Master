"""Content Gap относительно эталонного корпуса (версия `content_gap_v1`, ТЗ §9.2, AC-05).

Показывает, каких фраз нет в тексте цели, но они встречаются в эталонах, и в какой доле эталонов.
Нет эталонного корпуса или фраз: `gap = None` со статусом `unavailable`, а не 0.
"""
from typing import Iterable

from services.semantic_service.analysis.keyword_coverage import (
    count_phrase,
    keyword_coverage,
    phrases_of,
)
from services.semantic_service.analysis.reference_corpus import Reference
from services.semantic_service.analysis.text import tokens

GAP_VERSION = "content_gap_v1"
GAP_SUGGESTION_THRESHOLD = 10.0
SUGGEST_MISSING = "Добавить отсутствующие ключевые фразы в релевантные блоки (без переспама)."
SUGGEST_WIDEN = "Увеличить покрытие ключевых фраз и расширить разделы, которые закрывают интент."


def _unavailable(reason: str, target_cov: dict) -> dict:
    return {"status": "unavailable", "reason": reason, "version": GAP_VERSION, "gap": None,
            "avg_serp_coverage": None, "target_coverage": target_cov, "missing_keywords": [], "phrases": [],
            "suggestions": [], "explanation": None}


def _reference_rows(phrases: list[dict], reference: Reference) -> list[dict]:
    rows = []
    for phrase in phrases:
        counts = [count_phrase(list(words), phrase["tokens"]) for words in reference.token_lists]
        docs = sum(1 for c in counts if c > 0)
        rows.append({"phrase": phrase["phrase"], "reference_docs": docs, "reference_share": round(docs / len(counts), 4)})
    return rows


def _reference_coverage(phrases: list[dict], reference: Reference) -> float:
    per_doc = []
    for words in reference.token_lists:
        present = sum(1 for p in phrases if count_phrase(list(words), p["tokens"]) > 0)
        per_doc.append(present / len(phrases) * 100.0)
    return sum(per_doc) / len(per_doc)


def analyze_content_gap(target_text: str | None, reference: Reference, keywords: Iterable | dict | None) -> dict:
    phrases = phrases_of(keywords)
    target_cov = keyword_coverage(target_text, {"phrases": phrases})
    if not reference.token_lists:
        return _unavailable("reference_corpus_missing", target_cov)
    if target_cov["status"] != "ok":
        return _unavailable(target_cov["reason"], target_cov)
    rows = _reference_rows(phrases, reference)
    target_words = tokens(target_text)
    missing = [r for r in rows if r["phrase"] in target_cov["missing"] and r["reference_docs"] > 0]
    missing.sort(key=lambda r: (-r["reference_docs"], r["phrase"]))
    avg_cov = _reference_coverage(phrases, reference)
    gap = max(0.0, round(avg_cov - target_cov["coverage"], 2))
    return {"status": "ok", "reason": None, "version": GAP_VERSION, "gap": gap,
            "avg_serp_coverage": round(avg_cov, 2), "target_coverage": target_cov,
            "missing_keywords": missing, "phrases": rows,
            "suggestions": _suggestions(gap, target_cov, missing),
            "explanation": {"reference_docs": len(reference.token_lists), "target_tokens": len(target_words),
                            "provenance_complete": reference.provenance_complete,
                            "formula": "gap = max(0, среднее покрытие эталонов - покрытие цели), в п. п."}}


def _suggestions(gap: float, target_cov: dict, missing: list[dict]) -> list[str]:
    result = []
    if gap >= GAP_SUGGESTION_THRESHOLD:
        result.append(SUGGEST_WIDEN)
    if missing or target_cov["missing"]:
        result.append(SUGGEST_MISSING)
    return result
