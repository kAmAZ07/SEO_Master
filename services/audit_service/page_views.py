"""Чтение страниц и доказательств полного аудита (AL-17, ТЗ §14.4).

Результат полного обхода хранится в `crawl_results.pages` (JSONB) вместе с сырым HTML и ссылками. Клиенту это
не отдаётся: выборка и постраничность выполняются в PostgreSQL, наружу идут только лёгкие строки и запечатанный
снимок одной страницы. HTML и список ссылок не отдаются никогда.
"""
from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.page_evidence import verify_evidence

PageFilter = Literal["all", "error", "no_evidence", "with_evidence"]
MAX_LIMIT = 100

_PAGES = "audit_schema.crawl_results r CROSS JOIN LATERAL jsonb_array_elements(r.pages) WITH ORDINALITY AS e(elem, ord)"
_IS_OK = "((e.elem->>'status_code') ~ '^2[0-9][0-9]$' AND (e.elem->>'error') IS NULL)"
_FILTERS: dict[str, str] = {
    "all": "TRUE",
    "error": f"NOT {_IS_OK}",
    "no_evidence": "NOT (e.elem ? 'page_evidence')",
    "with_evidence": "(e.elem ? 'page_evidence')",
}


def _row_projection() -> str:
    return """jsonb_build_object(
        'position', e.ord,
        'url', e.elem->'url', 'final_url', e.elem->'final_url', 'status_code', e.elem->'status_code',
        'title', e.elem->'title', 'h1_count', e.elem->'h1_count', 'error', e.elem->'error',
        'evidence', CASE WHEN e.elem ? 'page_evidence' THEN jsonb_build_object(
            'evidence_id', e.elem->'page_evidence'->'evidence_id',
            'content_hash', e.elem->'page_evidence'->'content_hash',
            'recorded_at', e.elem->'page_evidence'->'snapshot'->'recorded_at',
            'html_hash', e.elem->'page_evidence'->'snapshot'->'html_hash',
            'text_truncated', e.elem->'page_evidence'->'snapshot'->'text_truncated') END)"""


async def audit_header(session: AsyncSession, audit_id: str) -> dict[str, Any] | None:
    row = (await session.execute(
        text("SELECT audit_id, project_id, status, mode FROM audit_schema.crawl_results WHERE audit_id = :a"),
        {"a": audit_id})).mappings().first()
    return dict(row) if row else None


async def list_pages(session: AsyncSession, audit_id: str, *, offset: int, limit: int,
                     page_filter: PageFilter = "all") -> dict[str, Any] | None:
    """Лёгкие строки страниц. `None`, если полного аудита с таким номером нет."""
    if page_filter not in _FILTERS:
        raise ValueError("invalid_filter")
    offset, limit = max(0, int(offset)), min(max(1, int(limit)), MAX_LIMIT)
    header = await audit_header(session, audit_id)
    if header is None:
        return None
    where = f"r.audit_id = :a AND {_FILTERS[page_filter]}"
    total = (await session.execute(text(f"SELECT count(*) FROM {_PAGES} WHERE {where}"), {"a": audit_id})).scalar_one()
    rows = (await session.execute(
        text(f"SELECT {_row_projection()} AS item FROM {_PAGES} WHERE {where} ORDER BY e.ord OFFSET :o LIMIT :l"),
        {"a": audit_id, "o": offset, "l": limit})).scalars().all()
    pages_total = (await session.execute(
        text("SELECT jsonb_array_length(r.pages) FROM audit_schema.crawl_results r WHERE r.audit_id = :a"),
        {"a": audit_id})).scalar_one()
    return {"audit_id": header["audit_id"], "project_id": header["project_id"], "status": header["status"],
            "filter": page_filter, "offset": offset, "limit": limit, "total": total, "pages_total": pages_total, "items": rows}


async def get_evidence(session: AsyncSession, audit_id: str, url: str) -> dict[str, Any] | str | None:
    """Запечатанное доказательство страницы с признаком `verified`.

    `None`: аудита нет; строка `page_not_found` или `evidence_not_found`: причина, по которой снимка нет.
    """
    header = await audit_header(session, audit_id)
    if header is None:
        return None
    found = (await session.execute(
        text(f"SELECT e.elem->'page_evidence' AS evidence, (e.elem ? 'page_evidence') AS has FROM {_PAGES} "
             "WHERE r.audit_id = :a AND e.elem->>'url' = :u ORDER BY e.ord LIMIT 1"),
        {"a": audit_id, "u": url})).mappings().first()
    if found is None:
        return "page_not_found"
    if not found["has"] or not isinstance(found["evidence"], dict):
        return "evidence_not_found"
    return {"audit_id": header["audit_id"], "project_id": header["project_id"], "url": url,
            "evidence": found["evidence"], "verified": verify_evidence(found["evidence"])}
