"""Отчёты weekly и monthly (AL-15, AL-17, ТЗ §14.1): запуск, список, манифест, строки и скачивание CSV.

Доступ определяется членством пользователя в проекте. Чужой проект и несуществующий дают одинаковый 404.
Reporting-сервис получает `project_id` и выдаёт только отчёты этого проекта.
"""
from datetime import date
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from config.database_config import get_db
from database.models import User
from services.api_gateway.auth import get_current_user
from services.api_gateway.config import settings
from services.api_gateway.projects.http import handle_project_errors
from services.api_gateway.routes.protected.common import (
    _get_owned_project,
    _proxy_service,
)
from shared.projects.roles import Permission

router = APIRouter(prefix="/api", tags=["Protected"])
_PASSED_HEADERS = ("content-disposition", "x-report-data-mode", "x-report-schema-version", "x-content-sha256")


class CreateReportRequest(BaseModel):
    """Состав `inputs` и `sampleData` проверяет reporting-сервис; здесь только допустимые ключи верхнего уровня."""

    model_config = ConfigDict(extra="forbid")

    reportType: Literal["weekly", "monthly"]
    periodStart: Optional[date] = None
    periodEnd: Optional[date] = None
    dataMode: Literal["connected", "sample"] = "connected"
    inputs: Optional[Dict[str, Any]] = Field(default=None)
    sampleData: Optional[Dict[str, Any]] = Field(default=None)


def _payload(project_id: str, root_url: str, body: CreateReportRequest) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "project_id": project_id,
        "root_url": root_url,
        "report_type": body.reportType,
        "data_mode": body.dataMode,
    }
    if body.periodStart:
        payload["period_start"] = body.periodStart.isoformat()
    if body.periodEnd:
        payload["period_end"] = body.periodEnd.isoformat()
    if body.inputs is not None:
        payload["inputs"] = body.inputs
    if body.sampleData is not None:
        payload["sample_data"] = body.sampleData
    return payload


@router.post("/projects/{project_id}/reports")
@handle_project_errors
async def create_report(
    project_id: str,
    body: CreateReportRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = _get_owned_project(project_id, current_user, db, permission=Permission.MANAGE)
    response = await _proxy_service(
        settings.REPORTING_SERVICE_URL, "POST", "/reporting/reports",
        payload=_payload(str(project.id), project.url, body), timeout=60.0,
    )
    return response.json()


@router.get("/projects/{project_id}/reports")
@handle_project_errors
async def list_reports(
    project_id: str,
    limit: int = Query(default=50, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = _get_owned_project(project_id, current_user, db)
    response = await _proxy_service(
        settings.REPORTING_SERVICE_URL, "GET", "/reporting/reports",
        params={"project_id": str(project.id), "limit": limit}, timeout=15.0,
    )
    return response.json()


@router.get("/projects/{project_id}/reports/{report_id}/rows")
@handle_project_errors
async def get_report_rows(
    project_id: str,
    report_id: str,
    slice_name: Literal["report", "journal"] = Query(default="report", alias="slice"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = _get_owned_project(project_id, current_user, db)
    response = await _proxy_service(
        settings.REPORTING_SERVICE_URL, "GET", f"/reporting/reports/{report_id}/rows",
        params={"project_id": str(project.id), "slice": slice_name}, timeout=20.0,
    )
    return response.json()


@router.get("/projects/{project_id}/reports/{report_id}/manifest")
@handle_project_errors
async def get_report_manifest(
    project_id: str,
    report_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = _get_owned_project(project_id, current_user, db)
    response = await _proxy_service(
        settings.REPORTING_SERVICE_URL, "GET", f"/reporting/reports/{report_id}/manifest",
        params={"project_id": str(project.id)}, timeout=15.0,
    )
    return response.json()


@router.get("/projects/{project_id}/reports/{report_id}/csv")
@handle_project_errors
async def download_report_csv(
    project_id: str,
    report_id: str,
    slice_name: Literal["report", "journal"] = Query(default="report", alias="slice"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = _get_owned_project(project_id, current_user, db)
    response = await _proxy_service(
        settings.REPORTING_SERVICE_URL, "GET", f"/reporting/export/csv/{report_id}",
        params={"project_id": str(project.id), "slice": slice_name}, timeout=30.0,
    )
    headers = {name: response.headers[name] for name in _PASSED_HEADERS if name in response.headers}
    return Response(content=response.content, media_type="text/csv", headers=headers)
