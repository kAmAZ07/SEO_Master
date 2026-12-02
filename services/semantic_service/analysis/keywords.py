"""Импорт и локальное извлечение ключевых фраз (ТЗ §9.2).

Три разные функции, которые нельзя смешивать: импорт фраз пользователя или запросов GSC, локальное
извлечение из текста и независимая оценка частотности. Третьей здесь нет: без источника частотности
`volume` не возникает. Число у извлечённой фразы это число вхождений в этом тексте, а не спрос.
"""
from collections import Counter
from typing import Any, Iterable, Literal, TypedDict

from services.semantic_service.analysis.text import STOPWORDS, tokens

KEYWORD_IMPORT_VERSION = "kw_import_v1"
KEYWORD_EXTRACT_VERSION = "kw_extract_v1"
KeywordSource = Literal["user_import", "gsc_queries", "local_extraction"]
SOURCES: tuple[str, ...] = ("user_import", "gsc_queries", "local_extraction")
MAX_PHRASES = 200
MAX_PHRASE_CHARS = 120
MAX_PHRASE_TOKENS = 8
EXTRACT_MAX_N = 3
EXTRACT_MIN_COUNT = 2
EXTRACT_TOP_N = 20
MIN_TOKEN_CHARS = 2


class Phrase(TypedDict):
    phrase: str
    tokens: list[str]
    source: str


def _reject_reason(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return "empty_or_not_text"
    if len(raw.strip()) > MAX_PHRASE_CHARS:
        return "too_long"
    count = len(tokens(raw))
    if count == 0:
        return "no_word_tokens"
    return "too_many_words" if count > MAX_PHRASE_TOKENS else None


def import_keywords(items: Iterable[Any] | None, source: str = "user_import", limit: int = MAX_PHRASES) -> dict:
    """Нормализует список фраз. Пустые, слишком длинные и повторные (по токенам) отбрасываются с причиной."""
    if source not in SOURCES:
        raise ValueError(f"keyword_source_unsupported:{source}")
    phrases: list[Phrase] = []
    rejected: list[dict[str, str]] = []
    seen: set[tuple[str, ...]] = set()
    duplicates = 0
    for raw in items if isinstance(items, (list, tuple)) else []:
        reason = _reject_reason(raw)
        if reason:
            rejected.append({"value": str(raw)[:MAX_PHRASE_CHARS], "reason": reason})
            continue
        key = tuple(tokens(raw))
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        phrases.append({"phrase": raw.strip(), "tokens": list(key), "source": source})
    truncated = len(phrases) > limit
    return {"version": KEYWORD_IMPORT_VERSION, "source": source, "phrases": phrases[:limit],
            "rejected": rejected, "duplicates": duplicates, "truncated": truncated}


def _usable(candidate: tuple[str, ...]) -> bool:
    edges = candidate[0] in STOPWORDS or candidate[-1] in STOPWORDS
    short = any(len(token) < MIN_TOKEN_CHARS for token in candidate)
    return not edges and not short and not all(token.isdigit() for token in candidate)


def _ngram_counts(words: list[str], max_n: int) -> Counter:
    counts: Counter = Counter()
    for size in range(1, max_n + 1):
        for start in range(len(words) - size + 1):
            candidate = tuple(words[start:start + size])
            if _usable(candidate):
                counts[candidate] += 1
    return counts


def _absorbed(frequent: dict[tuple[str, ...], int]) -> set[tuple[tuple[str, ...], int]]:
    """Части более длинных фраз с тем же числом вхождений: они встречаются только внутри длинной и не нужны."""
    absorbed: set[tuple[tuple[str, ...], int]] = set()
    for candidate, count in frequent.items():
        for size in range(1, len(candidate)):
            for start in range(len(candidate) - size + 1):
                absorbed.add((candidate[start:start + size], count))
    return absorbed


def extract_keywords(text: str | None, *, top_n: int = EXTRACT_TOP_N, min_count: int = EXTRACT_MIN_COUNT,
                     max_n: int = EXTRACT_MAX_N) -> dict:
    """Фразы из 1–3 слов по числу вхождений. Порядок детерминирован: частота, длина, затем алфавит."""
    words = tokens(text)
    counts = _ngram_counts(words, max_n)
    frequent = {c: n for c, n in counts.items() if n >= min_count}
    absorbed = _absorbed(frequent)
    kept = [(c, n) for c, n in frequent.items() if (c, n) not in absorbed]
    kept.sort(key=lambda item: (-item[1], -len(item[0]), " ".join(item[0])))
    phrases = [{"phrase": " ".join(c), "tokens": list(c), "source": "local_extraction", "occurrences": n}
               for c, n in kept[:top_n]]
    return {"version": KEYWORD_EXTRACT_VERSION, "source": "local_extraction",
            "params": {"max_n": max_n, "min_count": min_count, "top_n": top_n},
            "frequency_source": None, "tokens_total": len(words), "phrases": phrases}
