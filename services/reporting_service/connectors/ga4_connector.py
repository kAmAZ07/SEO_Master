from datetime import date
from typing import Any

from googleapiclient.discovery import build

from services.project_integrations import source_health as sh
from services.project_integrations.google_auth import build_google_credentials
from services.project_integrations.runtime import load_project_integration
from services.reporting_service.connectors.common import Outcome, now_utc, period_of, record_health, to_result

EXTRACTOR_VERSION = "ga4-v2"
_METRICS = ("sessions", "totalUsers", "screenPageViews", "averageSessionDuration", "bounceRate", "conversions", "totalRevenue")
_KEYS = ("sessions", "users", "pageviews", "avg_session_duration", "bounce_rate", "conversions", "revenue")
_UNITS = {"sessions": "count", "users": "count", "pageviews": "count", "conversions": "count", "revenue": "property_currency",
          "avg_session_duration": "seconds", "bounce_rate": "ratio"}
_EMPTY = {"sessions": None, "users": None, "pageviews": None, "conversions": None, "revenue": None,
          "avg_session_duration": None, "bounce_rate": None, "rows_count": 0}
# GA4 не знает, что считать лидом и органической выручкой: значения общие по всем каналам.
_QUALITY = {"channel_filter": "none_all_channels", "conversions": "ga4_conversions_metric_not_leads",
            "revenue": "total_revenue_not_organic"}


def _load_integration(project_id: str) -> dict[str, Any]:
    return load_project_integration(project_id, "ga4")


def fetch_ga4_summary(project_id: str) -> dict:
    try:
        integration = _load_integration(project_id)
    except Exception as exc:  # noqa: BLE001 - причина разбирается в source_health
        failure = sh.classify_exception(exc)
        return {"available": False, "state": failure.state, "reason": failure.reason}
    property_id = str(integration.get("property_id") or "").strip()
    if not property_id:
        return {"available": False, "state": sh.NOT_CONFIGURED, "reason": "ga4_property_id_missing"}
    return {
        "available": True,
        "state": sh.NOT_VERIFIED,
        "property_id": property_id,
        "auth_mode": integration.get("auth_mode"),
        "account_identifier": integration.get("account_identifier"),
    }


def _load_credentials(project_id: str):
    integration = _load_integration(project_id)
    credentials_payload = dict(integration.get("credentials") or {})
    token_payload = integration.get("token") if isinstance(integration.get("token"), dict) else None
    if not credentials_payload:
        raise ValueError("ga4_credentials_missing")
    return build_google_credentials(
        credentials_payload,
        token_payload,
        scopes=["https://www.googleapis.com/auth/analytics.readonly"],
    )


def _provenance(project_id: str, property_name: str | None, period: tuple[str, str],
                quality: dict[str, Any], reason: str | None = None, currency: str | None = None) -> dict[str, Any]:
    units = {**_UNITS, "revenue": currency or _UNITS["revenue"]}
    return sh.provenance(
        source="ga4", connection_id=f"{project_id}:ga4:{property_name or '-'}", fetched_at=now_utc(), period=period,
        method="property_total", version=EXTRACTOR_VERSION, units=units, quality={**_QUALITY, **quality},
        reason=reason, availability="measured" if reason is None else "unavailable",
    )


def _failure(project_id: str, property_name: str | None, exc: BaseException, period: tuple[str, str]) -> dict[str, Any]:
    failure = sh.classify_exception(exc)
    record_health(project_id, "ga4", failure.state, failure.reason, failure.provider_code)
    aggregate = {**_EMPTY, "period_start": period[0], "period_end": period[1]}
    return to_result(Outcome("ga4", failure.state, aggregate, _provenance(project_id, property_name, period, {}, failure.reason),
                             failure.reason, failure.provider_code))


def _metric_value(row: dict[str, Any], index: int) -> float | None:
    metrics = row.get("metricValues", []) or []
    if len(metrics) <= index:
        return None
    try:
        return float(metrics[index].get("value"))
    except (TypeError, ValueError):
        return None


def _report_body(start_date: date, end_date: date, dimensions: list[str], limit: int) -> dict[str, Any]:
    return {
        "dateRanges": [{"startDate": start_date.isoformat(), "endDate": end_date.isoformat()}],
        "dimensions": [{"name": name} for name in dimensions],
        "metrics": [{"name": name} for name in _METRICS],
        "limit": limit,
    }


def _totals(response: dict[str, Any], start_date: date, end_date: date) -> dict[str, Any]:
    """Итоги свойства отдельным запросом без измерений: пользователи и доли не складываются по строкам."""
    rows = response.get("rows", []) or []
    row = rows[0] if rows else {}
    values = {key: _metric_value(row, index) for index, key in enumerate(_KEYS)} if rows else {key: None for key in _KEYS}
    for key in ("sessions", "users", "pageviews", "conversions"):
        values[key] = None if values[key] is None else int(values[key])
    return {**values, "rows_count": len(rows), "aggregation": "property_total",
            "period_start": start_date.isoformat(), "period_end": end_date.isoformat()}


def _records(response: dict[str, Any], project_id: str, end_date: date) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for row in response.get("rows", []) or []:
        dimensions = row.get("dimensionValues", []) or []
        raw_date = dimensions[0].get("value") if len(dimensions) > 0 else end_date.strftime("%Y%m%d")
        page_path = dimensions[1].get("value") if len(dimensions) > 1 else None
        row_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if len(raw_date) == 8 else end_date.isoformat()
        values = {key: _metric_value(row, index) for index, key in enumerate(_KEYS)}
        records.append({"project_id": project_id, "date": row_date, "page_path": page_path,
                        **{key: (None if value is None else (int(value) if key in ("sessions", "users", "pageviews", "conversions") else value))
                           for key, value in values.items()}, "raw_data": row})
    return records


def _quality_of(response: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    metadata = response.get("metadata") if isinstance(response.get("metadata"), dict) else {}
    quality = {"sampling": bool(metadata.get("samplingMetadatas")),
               "data_loss_from_other_row": bool(metadata.get("dataLossFromOtherRow")),
               "timezone": metadata.get("timeZone")}
    return quality, metadata.get("currencyCode")


def fetch_ga4_rows(project_id: str, start_date: date, end_date: date, row_limit: int = 500) -> dict[str, Any]:
    period = period_of(start_date, end_date)
    property_name: str | None = None
    try:
        integration = _load_integration(project_id)
        property_name = str(integration.get("property_id") or "").strip()
        if not property_name:
            raise ValueError("ga4_property_id_missing")
        creds = _load_credentials(project_id)
        if not property_name.startswith("properties/"):
            property_name = f"properties/{property_name}"
        service = build("analyticsdata", "v1beta", credentials=creds, cache_discovery=False)
        totals = service.properties().runReport(property=property_name, body=_report_body(start_date, end_date, [], 1)).execute()
    except Exception as exc:  # noqa: BLE001 - причина разбирается в source_health
        return _failure(project_id, property_name, exc, period)
    aggregate = _totals(totals, start_date, end_date)
    state = sh.HEALTHY if aggregate["rows_count"] else sh.NO_DATA
    reason = None if state == sh.HEALTHY else "no_rows_for_period"
    record_health(project_id, "ga4", state, reason, None)
    try:
        body = _report_body(start_date, end_date, ["date", "pagePath"], row_limit)
        detail = service.properties().runReport(property=property_name, body=body).execute()
        records, coverage = _records(detail, project_id, end_date), "limited"
    except Exception:  # noqa: BLE001 - итоги получены, разрез по страницам недоступен
        records, coverage = [], "unavailable"
    quality, currency = _quality_of(totals)
    quality["detail_coverage"] = coverage
    outcome = Outcome("ga4", state, aggregate, _provenance(project_id, property_name, period, quality, None, currency),
                      reason, None, records, {"detail_coverage": coverage})
    result = to_result(outcome)
    if coverage == "unavailable":
        result.update(status="partial", reason="ga4_detail_unavailable")
    return result
