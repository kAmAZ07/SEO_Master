import uuid
from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from config.database_config import get_db
from config.logging_config import get_logger
from database.models import (
    Backlink,
    Crawl,
    Page,
    User,
)
from services.api_gateway.auth import (
    get_current_user,
)

from services.api_gateway.routes.protected.common import (
    _get_owned_project,
    _get_owned_projects,
    _project_ids,
    _resolve_project_for_private_flow,
    _serialize_datetime,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/api", tags=["Protected"])


class AnalyzeOutboundLinksRequest(BaseModel):
    url: str
    projectId: Optional[str] = None


OUTBOUND_LINK_LIMIT = 25
NO_INBOUND_SOURCE_REASON = "no_inbound_link_source"


def _serialize_backlink_row(row: Backlink, page: Page) -> Dict[str, Any]:
    return {
        "id": str(row.id),
        "sourceUrl": row.source_url,
        "targetUrl": page.url,
        "type": row.link_type or "unknown",
        "domainAuthority": None,
        "anchorText": row.anchor_text,
        "discoveredAt": _serialize_datetime(row.discovered_at or row.created_at) or "",
        "source": "audit_schema.backlinks",
    }


def _backlinks_envelope(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Входящие ссылки показываются только из подключённого источника, с явным покрытием (ТЗ §14.4).

    Локальный разбор HTML страницы даёт исходящие ссылки и сюда не попадает.
    """
    if not items:
        return {"status": "not_configured", "reason": NO_INBOUND_SOURCE_REASON, "coverage": None, "items": []}
    return {"status": "partial", "reason": None, "coverage": "source_defined_partial", "items": items}


def _load_project_backlinks(db: Session, project_ids: List[str], *, limit: int = 200) -> List[Dict[str, Any]]:
    if not project_ids:
        return []

    rows = (
        db.query(Backlink, Page)
        .join(Page, Backlink.page_id == Page.id)
        .join(Crawl, Page.crawl_id == Crawl.id)
        .filter(Crawl.project_id.in_(project_ids))
        .order_by(Backlink.discovered_at.desc(), Backlink.created_at.desc())
        .limit(limit)
        .all()
    )
    return [_serialize_backlink_row(backlink, page) for backlink, page in rows]


def _normalize_domain(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    return host[4:] if host.startswith("www.") else host


def _extract_links_from_html(html: str) -> List[Dict[str, str]]:
    """Parse <a> tags and return structured link data with href, rel-type, and anchor text."""
    tag_re = re.compile(r'<a\b([^>]*)>(.*?)</a>', re.IGNORECASE | re.DOTALL)
    href_re = re.compile(r'''href=["']([^"'#]+)["']''', re.IGNORECASE)
    rel_re = re.compile(r'''rel=["']([^"']*)["']''', re.IGNORECASE)
    result: List[Dict[str, str]] = []
    for m in tag_re.finditer(html):
        attrs, inner = m.group(1), m.group(2)
        href_m = href_re.search(attrs)
        if not href_m:
            continue
        href = href_m.group(1).strip()
        if not href.startswith(("http://", "https://")):
            continue
        rel_m = rel_re.search(attrs)
        rel_val = rel_m.group(1).lower() if rel_m else ""
        link_type = "nofollow" if "nofollow" in rel_val else "dofollow"
        anchor = re.sub(r'<[^>]+>', '', inner).strip() or href
        result.append({"href": href, "type": link_type, "anchor": anchor[:200]})
    return result


async def _analyze_outbound_links(url: str) -> Dict[str, Any]:
    """Аудит исходящих внешних ссылок одной страницы (ТЗ §14.4).

    Это ссылки С страницы на другие сайты, а не входящие обратные ссылки. Для входящих нужен
    авторизованный источник; авторитет домена без него не вычисляется и не выдумывается.
    """
    target_host = _normalize_domain(url)
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        response = await client.get(url)
        response.raise_for_status()
    links = _extract_links_from_html(response.text)

    rows: List[Dict[str, Any]] = []
    truncated = False
    seen: set[str] = set()
    for link in links:
        href = link["href"]
        source_host = _normalize_domain(href)
        if not source_host or source_host == target_host:
            continue
        if href in seen:
            continue
        if len(rows) >= OUTBOUND_LINK_LIMIT:
            truncated = True
            break
        seen.add(href)
        rows.append(
            {
                "id": str(uuid.uuid4()),
                "pageUrl": url,
                "href": href,
                "type": link["type"],
                "anchorText": link["anchor"],
            }
        )

    return {
        "scope": "outbound",
        "source": "live_html_scan",
        "pageUrl": url,
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "limit": OUTBOUND_LINK_LIMIT,
        "truncated": truncated,
        "items": rows,
    }


@router.get("/backlinks")
async def get_backlinks(
    projectId: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if projectId:
        project_ids = [str(_get_owned_project(projectId, current_user, db).id)]
    else:
        project_ids = _project_ids(_get_owned_projects(current_user, db))
    return _backlinks_envelope(_load_project_backlinks(db, project_ids))


@router.get("/projects/{project_id}/backlinks")
async def get_project_backlinks(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = _get_owned_project(project_id, current_user, db)
    return _backlinks_envelope(_load_project_backlinks(db, [str(project.id)]))


@router.post("/outbound-links/analyze")
async def analyze_outbound_links(
    request: AnalyzeOutboundLinksRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = _resolve_project_for_private_flow(request.projectId, current_user, db)
    try:
        result = await _analyze_outbound_links(request.url)
    except Exception as exc:
        logger.warning("Outbound link analysis failed",
                       extra={"project_id": str(project.id), "error_type": type(exc).__name__})
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Не удалось загрузить страницу для анализа исходящих ссылок. Проверьте URL и попробуйте снова.") from exc

    return result
