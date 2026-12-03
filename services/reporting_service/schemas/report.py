from datetime import date, datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ReportType(str, Enum):
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    CHANGELOG = "changelog"
    RAW = "raw"


class ReportSlice(str, Enum):
    REPORT = "report"
    JOURNAL = "journal"
    REPORT_SNAPSHOT = "report_snapshot"
    RAW_DATA = "raw_data"
    AGGREGATES = "aggregates"
    CHANGELOG = "changelog"


class ReportSource(str, Enum):
    GSC = "gsc"
    GA4 = "ga4"
    YANDEX = "yandex"


MAX_ITEMS = 5000
Currency = Field(min_length=3, max_length=3)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InputSnapshot(_Strict):
    """Откуда и когда взят замороженный набор. Без снимка блок в отчёт не принимается."""

    snapshot_id: str = Field(min_length=1, max_length=128)
    captured_at: datetime
    source: str = Field(min_length=1, max_length=64)


class QueryGroupIn(_Strict):
    name: str = Field(min_length=1, max_length=100)
    terms: list[str] = Field(min_length=1, max_length=50)
    match: Literal["contains", "exact"] = "contains"

    @field_validator("terms")
    @classmethod
    def _terms_not_blank(cls, value: list[str]) -> list[str]:
        if any(not term.strip() or len(term) > 200 for term in value):
            raise ValueError("query_group_term_invalid")
        return value


class CostItemIn(_Strict):
    amount: float = Field(ge=0, allow_inf_nan=False)
    currency: str = Currency
    incurred_on: date
    label: str | None = Field(default=None, max_length=200)


class AttributedRevenueIn(_Strict):
    amount: float = Field(ge=0, allow_inf_nan=False)
    currency: str = Currency
    method: str = Field(min_length=1, max_length=100)


class CwvIn(_Strict):
    good: int = Field(ge=0)
    needs_improvement: int = Field(ge=0)
    poor: int = Field(ge=0)
    unknown: int | None = Field(default=None, ge=0)


class CrawlErrorsIn(_Strict):
    pages_crawled: int = Field(ge=0)
    by_class: dict[str, int] = Field(min_length=1, max_length=50)


class TasksIn(_Strict):
    by_status: dict[str, int] = Field(min_length=1, max_length=50)


class OperationIn(_Strict):
    operation_id: str = Field(min_length=1, max_length=64)
    approval_id: str | None = Field(default=None, max_length=64)
    state: str = Field(min_length=1, max_length=40)
    created_at: datetime
    updated_at: datetime | None = None
    rolled_back_at: datetime | None = None


class ApprovalIn(_Strict):
    approval_id: str = Field(min_length=1, max_length=64)
    decision: Literal["approved", "rejected", "pending"]
    requested_at: datetime
    decided_at: datetime | None = None


class JournalEntryIn(_Strict):
    operation_id: str = Field(min_length=1, max_length=64)
    task_id: str | None = Field(default=None, max_length=64)
    recommendation_version_id: str | None = Field(default=None, max_length=64)
    actor: str | None = Field(default=None, max_length=128)
    role: str | None = Field(default=None, max_length=64)
    approval_id: str | None = Field(default=None, max_length=64)
    target: str | None = Field(default=None, max_length=300)
    before_ref: str | None = Field(default=None, max_length=300)
    after_ref: str | None = Field(default=None, max_length=300)
    idempotency_key: str | None = Field(default=None, max_length=128)
    attempts: int | None = Field(default=None, ge=0)
    state: str = Field(min_length=1, max_length=40)
    proposed_at: datetime | None = None
    approved_at: datetime | None = None
    sent_at: datetime | None = None
    applied_at: datetime | None = None
    verified_at: datetime | None = None
    rolled_back_at: datetime | None = None
    rollback_of: str | None = Field(default=None, max_length=64)
    receipt_ref: str | None = Field(default=None, max_length=300)
    verification_status: str | None = Field(default=None, max_length=64)
    error_code: str | None = Field(default=None, max_length=64)
    error_reason: str | None = Field(default=None, max_length=300)


class ReportInputs(_Strict):
    """Замороженные входы отчёта: снимки других сервисов и введённые пользователем данные."""

    snapshots: dict[Literal["cwv", "crawl_errors", "tasks", "ledger", "economics"], InputSnapshot] = Field(default_factory=dict)
    query_groups: list[QueryGroupIn] | None = Field(default=None, max_length=20)
    cwv: CwvIn | None = None
    crawl_errors: CrawlErrorsIn | None = None
    tasks: TasksIn | None = None
    operations: list[OperationIn] | None = Field(default=None, max_length=MAX_ITEMS)
    approvals: list[ApprovalIn] | None = Field(default=None, max_length=MAX_ITEMS)
    journal: list[JournalEntryIn] | None = Field(default=None, max_length=MAX_ITEMS)
    costs: list[CostItemIn] | None = Field(default=None, max_length=1000)
    attributed_revenue: AttributedRevenueIn | None = None


class SampleSourceIn(_Strict):
    aggregate: dict[str, Any] = Field(default_factory=dict)
    records: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_ITEMS)


class SampleDataIn(_Strict):
    gsc: SampleSourceIn | None = None
    ga4: SampleSourceIn | None = None
    yandex: SampleSourceIn | None = None
    ff_score: dict[str, Any] | None = None


class ReportGenerationRequest(BaseModel):
    project_id: str
    root_url: str
    report_type: ReportType = ReportType.WEEKLY
    period_start: date | None = None
    period_end: date | None = None
    include_sources: list[ReportSource] = Field(
        default_factory=lambda: [ReportSource.GSC, ReportSource.GA4, ReportSource.YANDEX]
    )
    metadata: dict[str, Any] = Field(default_factory=dict)
    data_mode: Literal["connected", "sample"] = "connected"
    as_of: date | None = None
    inputs: ReportInputs | None = None
    sample_data: SampleDataIn | None = None

    @model_validator(mode="after")
    def _validate_period(self) -> "ReportGenerationRequest":
        if self.period_start and self.period_end and self.period_start > self.period_end:
            raise ValueError("period_start_must_not_be_after_period_end")
        if self.sample_data is not None and self.data_mode != "sample":
            raise ValueError("sample_data_requires_sample_mode")
        return self


class MetricsCalculationRequest(BaseModel):
    project_id: str | None = None
    root_url: str = ""
    cost: float | None = None
    revenue: float | None = None
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    hitl_actions: int = 0
    automated_actions: int = 0
    trust_inputs: dict[str, Any] = Field(default_factory=dict)
    metric_id: str | None = None


class Report(BaseModel):
    report_id: str
    project_id: str | None
    root_url: str
    report_type: ReportType | None = None
    created_at: datetime
    data: dict[str, Any]
