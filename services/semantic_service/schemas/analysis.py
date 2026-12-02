from typing import Literal

from pydantic import AnyUrl, BaseModel, Field

MAX_KEYWORDS = 500
MAX_REFERENCE_ITEMS = 50
MAX_PAGES = 200
MAX_LINKS_PER_PAGE = 500


class ReferenceItemIn(BaseModel):
    """Эталонный текст с происхождением: адрес, дата получения и право использования (ТЗ §8.4)."""

    text: str
    url: str | None = None
    fetched_at: str | None = None
    license: str | None = None


class SemanticAnalysisRequest(BaseModel):
    project_id: str | None = None
    root_url: AnyUrl
    audit_id: str | None = None
    analysis_id: str | None = None
    mode: str | None = None

    content_text: str = ""
    pages: list[dict] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list, max_length=MAX_KEYWORDS)
    keyword_source: Literal["user_import", "gsc_queries"] = "user_import"
    reference_corpus: list[ReferenceItemIn] = Field(default_factory=list, max_length=MAX_REFERENCE_ITEMS)
    serp_top10_texts: list[str] = Field(default_factory=list, max_length=MAX_REFERENCE_ITEMS)


class InternalLinkPageIn(BaseModel):
    url: str
    status_code: int | None = None
    title: str | None = None
    h1: str | None = None
    text: str = Field(default="", max_length=50_000)
    links: list[str] = Field(default_factory=list, max_length=MAX_LINKS_PER_PAGE)
    noindex: bool = False
    canonical: str | None = None
    keywords: list[str] = Field(default_factory=list, max_length=20)


class InternalLinksRequest(BaseModel):
    root_url: AnyUrl
    project_id: str | None = None
    pages: list[InternalLinkPageIn] = Field(max_length=MAX_PAGES)
    forbidden_urls: list[str] = Field(default_factory=list, max_length=1000)


class SemanticAnalysisResponse(BaseModel):
    analysis_id: str
    project_id: str | None = None
    root_url: str
    content_gap: dict
    semantic_distance: dict
    keyword_coverage: dict
    keyword_suggestions: dict | None = None
    inputs: dict
