from datetime import date, timedelta
from typing import Any

from googleapiclient.discovery import Resource, build

from services.project_integrations import source_health as sh
from services.project_integrations.google_auth import build_google_credentials
from services.project_integrations.runtime import load_project_integration
from services.reporting_service.connectors.common import Outcome, now_utc, period_of, record_health, to_result

EXTRACTOR_VERSION = "gsc-v2"
_UNITS = {"clicks": "count", "impressions": "count", "ctr": "ratio", "avg_position": "rank"}
_EMPTY = {"clicks": None, "impressions": None, "ctr": None, "avg_position": None, "rows_count": 0}


def _load_integration(project_id: str) -> dict[str, Any]:
    return load_project_integration(project_id, "gsc")


def _resolve_property_url(project_id: str, fallback_property_url: str | None = None) -> tuple[dict[str, Any], str]:
    integration = _load_integration(project_id)
    property_url = str(integration.get("property_url") or fallback_property_url or "").strip()
    if not property_url:
        raise ValueError("gsc_property_url_missing")
    return integration, property_url


def _load_credentials(project_id: str):
    integration = _load_integration(project_id)
    credentials_payload = dict(integration.get("credentials") or {})
    token_payload = integration.get("token") if isinstance(integration.get("token"), dict) else None
    if not credentials_payload:
        raise ValueError("gsc_credentials_missing")
    return build_google_credentials(
        credentials_payload,
        token_payload,
        scopes=["https://www.googleapis.com/auth/webmasters.readonly"],
    )


def _property_aggregate(service: Resource, property_url: str, start: date, end: date) -> dict[str, Any]:
    body = {"startDate": start.isoformat(), "endDate": end.isoformat(), "aggregationType": "byProperty",
            "dataState": "final", "rowLimit": 1}
    resp = service.searchanalytics().query(siteUrl=property_url, body=body).execute()
    rows = resp.get("rows", []) or []
    row = rows[0] if rows else {}
    return {
        "status": "ok" if rows else "no_data",
        "aggregation": "by_property",
        "data_state": "final",
        "clicks": row.get("clicks"),
        "impressions": row.get("impressions"),
        "ctr": row.get("ctr"),
        "avg_position": row.get("position"),
        "rows_count": len(rows),
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
    }


def _provenance(project_id: str, property_url: str | None, period: tuple[str, str],
                quality: dict[str, Any], reason: str | None = None) -> dict[str, Any]:
    return sh.provenance(
        source="gsc", connection_id=f"{project_id}:gsc:{property_url or '-'}", fetched_at=now_utc(),
        period=period, method="by_property", version=EXTRACTOR_VERSION, units=_UNITS,
        quality=quality, reason=reason,
        availability="measured" if reason is None else "unavailable",
    )


def _state_of(aggregate: dict[str, Any]) -> str:
    return sh.HEALTHY if aggregate["status"] == "ok" else sh.NO_DATA


def _failure(project_id: str, property_url: str | None, exc: BaseException, period: tuple[str, str]) -> Outcome:
    failure = sh.classify_exception(exc)
    record_health(project_id, "gsc", failure.state, failure.reason, failure.provider_code)
    aggregate = {**_EMPTY, "period_start": period[0], "period_end": period[1]}
    return Outcome("gsc", failure.state, aggregate, _provenance(project_id, property_url, period, {}, failure.reason),
                   failure.reason, failure.provider_code)


def _open_service(project_id: str, property_url: str | None) -> tuple[Resource, str]:
    _, resolved_property_url = _resolve_property_url(project_id, property_url)
    creds = _load_credentials(project_id)
    return build("searchconsole", "v1", credentials=creds, cache_discovery=False), resolved_property_url


def fetch_gsc_summary(project_id: str, property_url: str | None = None, days: int = 28, offset_days: int = 0) -> dict:
    end = date.today() - timedelta(days=max(0, offset_days))
    start = end - timedelta(days=max(0, days - 1))
    period = period_of(start, end)
    try:
        service, resolved_property_url = _open_service(project_id, property_url)
        aggregate = _property_aggregate(service, resolved_property_url, start, end)
    except Exception as exc:  # noqa: BLE001 - причина разбирается в source_health, текст исключения не сохраняется
        result = to_result(_failure(project_id, property_url, exc, period))
        return {**result, **result["aggregate"], "property_url": property_url, "range_days": days,
                "offset_days": offset_days, "start_date": period[0], "end_date": period[1]}
    state = _state_of(aggregate)
    record_health(project_id, "gsc", state, None if state == sh.HEALTHY else "no_rows_for_period", None)
    quality = {"data_state": "final", "scope": "property_total", "anonymized_queries": "included"}
    return {
        **aggregate,
        "state": state,
        "reason": None if state == sh.HEALTHY else "no_rows_for_period",
        "provenance": _provenance(project_id, resolved_property_url, period, quality),
        "property_url": resolved_property_url,
        "range_days": (end - start).days + 1,
        "offset_days": offset_days,
        "start_date": aggregate["period_start"],
        "end_date": aggregate["period_end"],
    }


def _detail_records(service: Resource, project_id: str, property_url: str, window: tuple[date, date, int]) -> list[dict[str, Any]]:
    start_date, end_date, row_limit = window
    body = {
        "startDate": start_date.isoformat(),
        "endDate": end_date.isoformat(),
        "dimensions": ["date", "query", "page"],
        "dataState": "final",
        "rowLimit": row_limit,
    }
    resp = service.searchanalytics().query(siteUrl=property_url, body=body).execute()
    records: list[dict[str, Any]] = []
    for row in resp.get("rows", []) or []:
        keys = list(row.get("keys", []) or [])
        records.append(
            {
                "project_id": project_id,
                "date": keys[0] if len(keys) > 0 else end_date.isoformat(),
                "query": keys[1] if len(keys) > 1 else None,
                "page": keys[2] if len(keys) > 2 else None,
                "clicks": int(row.get("clicks", 0) or 0),
                "impressions": int(row.get("impressions", 0) or 0),
                "ctr": float(row.get("ctr", 0.0) or 0.0),
                "position": None if row.get("position") is None else float(row.get("position")),
                "raw_data": {"keys": keys, **{key: row.get(key) for key in ("clicks", "impressions", "ctr", "position")}},
            }
        )
    return records


def fetch_gsc_rows(
    project_id: str,
    property_url: str,
    start_date: date,
    end_date: date,
    row_limit: int = 500,
) -> dict[str, Any]:
    period = period_of(start_date, end_date)
    try:
        service, resolved_property_url = _open_service(project_id, property_url)
        aggregate = _property_aggregate(service, resolved_property_url, start_date, end_date)
    except Exception as exc:  # noqa: BLE001
        return to_result(_failure(project_id, property_url, exc, period))
    state = _state_of(aggregate)
    reason = None if state == sh.HEALTHY else "gsc_no_data"
    record_health(project_id, "gsc", state, reason, None)
    quality = {"data_state": "final", "scope": "property_total", "anonymized_queries": "included"}
    try:
        records = _detail_records(service, project_id, resolved_property_url, (start_date, end_date, row_limit))
        coverage, status_extra = "limited", {}
    except Exception:  # noqa: BLE001 - итоги получены, строки запросов недоступны
        records, coverage = [], "unavailable"
        status_extra = {"detail_reason": "gsc_detail_unavailable"}
    quality["detail_coverage"] = coverage
    outcome = Outcome("gsc", state, aggregate, _provenance(project_id, resolved_property_url, period, quality),
                      reason, None, records, {"detail_coverage": coverage, **status_extra})
    result = to_result(outcome)
    if coverage == "unavailable":
        result.update(status="partial", reason="gsc_detail_unavailable", available=state == sh.HEALTHY)
    return result
