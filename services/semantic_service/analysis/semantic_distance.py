"""Семантическое расстояние до эталонного корпуса (версия `tf_cosine_v1`, ТЗ §9.2).

Косинус векторов частот токенов `text_norm_v1`. Итог: `(1 - (0.7 * среднее + 0.3 * минимум)) * 100`
по первым десяти эталонам. Параметры закреплены константами и отдаются в результате. Нет эталона или
текста цели: значение `None`, а не 100.
"""
import math
from collections import Counter

from services.semantic_service.analysis.reference_corpus import Reference
from services.semantic_service.analysis.text import tokens

DISTANCE_VERSION = "tf_cosine_v1"
TOP_N_REFERENCE = 10
WEIGHT_AVG = 0.7
WEIGHT_MIN = 0.3
PARAMS = {"top_n_reference": TOP_N_REFERENCE, "weight_avg": WEIGHT_AVG, "weight_min": WEIGHT_MIN}


def cosine(a: Counter, b: Counter) -> float:
    dot = sum(count * b.get(term, 0) for term, count in a.items())
    norm_a = math.sqrt(sum(c * c for c in a.values()))
    norm_b = math.sqrt(sum(c * c for c in b.values()))
    return 0.0 if norm_a == 0 or norm_b == 0 else dot / (norm_a * norm_b)


def _empty(reason: str, n: int = 0) -> dict:
    return {"semantic_distance": None, "similarity_avg": None, "similarity_min": None, "n": n,
            "status": "unavailable", "reason": reason, "version": DISTANCE_VERSION, "params": PARAMS}


def serp_minus_10_distance(target_text: str | None, reference: Reference) -> dict:
    target = Counter(tokens(target_text))
    if not reference.token_lists:
        return _empty("reference_corpus_missing")
    if not target:
        return _empty("target_text_missing", len(reference.token_lists))
    sims = [cosine(target, Counter(words)) for words in reference.token_lists[:TOP_N_REFERENCE]]
    avg, low = sum(sims) / len(sims), min(sims)
    distance = max(0.0, (1.0 - (WEIGHT_AVG * avg + WEIGHT_MIN * low)) * 100.0)
    return {"semantic_distance": round(distance, 2), "similarity_avg": round(avg, 4), "similarity_min": round(low, 4),
            "n": len(sims), "status": "ok", "reason": None, "version": DISTANCE_VERSION, "params": PARAMS}
