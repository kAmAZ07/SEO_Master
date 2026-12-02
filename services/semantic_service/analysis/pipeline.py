import uuid
from datetime import datetime, timezone
from typing import Any

from services.semantic_service.analysis.content_gap import (
    GAP_VERSION,
    analyze_content_gap,
)
from services.semantic_service.analysis.keyword_coverage import (
    COVERAGE_VERSION,
    keyword_coverage,
)
from services.semantic_service.analysis.keywords import (
    KEYWORD_EXTRACT_VERSION,
    KEYWORD_IMPORT_VERSION,
    extract_keywords,
    import_keywords,
)
from services.semantic_service.analysis.reference_corpus import (
    REFERENCE_VERSION,
    Reference,
    prepare_reference,
)
from services.semantic_service.analysis.semantic_distance import (
    DISTANCE_VERSION,
    serp_minus_10_distance,
)
from services.semantic_service.analysis.text import TEXT_NORM_VERSION
from services.semantic_service.db.models import SemanticAnalysisRow
from services.semantic_service.db.session import get_session

PAGES_FOR_TEXT = 10


def build_target_text(content_text: str | None = None, pages: list[dict] | None = None) -> tuple[str, str]:
    """Текст цели и его происхождение: `content_text`, `pages_text` (основной текст страниц) либо
    `pages_meta_only` (только title, description, h1, это ограниченный вход). Нет текста: `("", "none")`."""
    if isinstance(content_text, str) and content_text.strip():
        return content_text.strip(), "content_text"
    texts, meta = [], []
    for page in (pages or [])[:PAGES_FOR_TEXT]:
        if not isinstance(page, dict):
            continue
        if isinstance(page.get("text"), str) and page["text"].strip():
            texts.append(page["text"].strip())
        meta.extend(str(page.get(key) or "") for key in ("title", "description", "h1"))
    if texts:
        return "\n".join(texts), "pages_text"
    joined = "\n".join(part for part in meta if part).strip()
    return joined, ("pages_meta_only" if joined else "none")


def _unavailable(keywords: dict, reference: Reference, text_source: str) -> list[str]:
    """Имена недостающих входов; `keywords` и `serp_top10_texts` сохранены для потребителей прежнего формата."""
    missing = []
    if not keywords["phrases"]:
        missing.append("keywords")
    if not reference.token_lists:
        missing.append("serp_top10_texts")
    if text_source == "none":
        missing.append("target_text")
    return missing


def _versions() -> dict:
    return {"text": TEXT_NORM_VERSION, "keyword_import": KEYWORD_IMPORT_VERSION, "keyword_extract": KEYWORD_EXTRACT_VERSION,
            "coverage": COVERAGE_VERSION, "reference": REFERENCE_VERSION, "content_gap": GAP_VERSION,
            "semantic_distance": DISTANCE_VERSION}


def analyze_content(**fields: Any) -> dict:
    """Считает анализ без обращения к БД. Идентификатор берётся из `analysis_id` либо создаётся случайный.

    Поля: root_url, project_id, audit_id, analysis_id, mode, content_text, pages, keywords, keyword_source,
    reference_corpus, serp_top10_texts (прежний формат без происхождения)."""
    target_text, text_source = build_target_text(fields.get("content_text"), fields.get("pages"))
    keywords = import_keywords(fields.get("keywords"), fields.get("keyword_source") or "user_import")
    reference = prepare_reference(fields.get("reference_corpus"), fields.get("serp_top10_texts"))
    inputs = {
        "keywords_count": len(keywords["phrases"]), "serp_n": len(reference.items), "mode": fields.get("mode") or "unknown",
        "audit_id": fields.get("audit_id"), "content_length": len(target_text), "text_source": text_source,
        "unavailable": _unavailable(keywords, reference, text_source), "reference": reference.meta(),
        "keywords": {k: keywords[k] for k in ("version", "source", "rejected", "duplicates", "truncated")},
        "versions": _versions(),
    }
    return {
        "analysis_id": str(fields.get("analysis_id") or f"analysis-{uuid.uuid4()}"),
        "project_id": fields.get("project_id"),
        "root_url": fields["root_url"],
        "content_gap": analyze_content_gap(target_text, reference, keywords),
        "semantic_distance": serp_minus_10_distance(target_text, reference),
        "keyword_coverage": keyword_coverage(target_text, keywords),
        "keyword_suggestions": extract_keywords(target_text),
        "inputs": inputs,
    }


def analysis_row(analysis: dict) -> SemanticAnalysisRow:
    """Строка БД для результата `analyze_content`. Время создания проставляется здесь."""
    return SemanticAnalysisRow(
        analysis_id=analysis["analysis_id"],
        project_id=analysis["project_id"],
        root_url=analysis["root_url"],
        created_at=datetime.now(timezone.utc),
        content_gap=analysis["content_gap"],
        semantic_distance=analysis["semantic_distance"],
        keyword_coverage=analysis["keyword_coverage"],
        inputs=analysis["inputs"],
    )


async def create_semantic_analysis(**kwargs: Any) -> dict:
    """Считает анализ и сохраняет его отдельной транзакцией (вызов из HTTP)."""
    analysis = analyze_content(**kwargs)
    async with get_session() as session:
        session.add(analysis_row(analysis))
        await session.commit()
    return analysis
