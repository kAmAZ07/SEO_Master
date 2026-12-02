from datetime import date
from typing import Any

import httpx

from services.project_integrations import source_health as sh
from services.project_integrations.runtime import load_project_integration
from services.reporting_service.connectors.common import Outcome, now_utc, period_of, record_health, to_result

EXTRACTOR_VERSION = "yandex-v2"
_INDICATORS = ("TOTAL_SHOWS", "TOTAL_CLICKS", "AVG_SHOW_POSITION")
_UNITS = {"shows": "count", "clicks": "count", "ctr": "ratio", "avg_position": "rank"}
_EMPTY = {"shows": None, "clicks": None, "ctr": None, "avg_position": None, "rows_count": 0}
_API = "https://api.webmaster.yandex.net/v4/user/{user_id}/hosts/{host_id}/search-queries/all/history"


def _load_integration(project_id: str) -> dict[str, Any]:
    return load_project_integration(project_id, "yandex")


def fetch_yandex_summary(project_id: str) -> dict:
    try:
        integration = _load_integration(project_id)
    except Exception as exc:  # noqa: BLE001 - причина разбирается в source_health
        failure = sh.classify_exception(exc)
        return {"available": False, "state": failure.state, "reason": failure.reason}
    host_id = str(integration.get("host_id") or "").strip()
    if not host_id:
        return {"available": False, "state": sh.NOT_CONFIGURED, "reason": "yandex_host_id_missing"}
    return {
        "available": True,
        "state": sh.NOT_VERIFIED,
        "host_id": host_id,
        "user_id": integration.get("user_id"),
    }


def _provenance(project_id: str, host_id: str | None, period: tuple[str, str], reason: str | None = None) -> dict[str, Any]:
    quality = {"scope": "all_queries", "device": "ALL", "conversions": "not_provided_by_webmaster"}
    return sh.provenance(
        source="yandex", connection_id=f"{project_id}:yandex:{host_id or '-'}", fetched_at=now_utc(), period=period,
        method="sum_of_daily_values", version=EXTRACTOR_VERSION, units=_UNITS, quality=quality, reason=reason,
        availability="measured" if reason is None else "unavailable",
    )


def _failure(project_id: str, host_id: str | None, exc: BaseException, period: tuple[str, str]) -> dict[str, Any]:
    failure = sh.classify_exception(exc)
    record_health(project_id, "yandex", failure.state, failure.reason, failure.provider_code)
    aggregate = {**_EMPTY, "period_start": period[0], "period_end": period[1]}
    return to_result(Outcome("yandex", failure.state, aggregate, _provenance(project_id, host_id, period, failure.reason),
                             failure.reason, failure.provider_code))


def _series(indicators: dict[str, Any], name: str) -> dict[str, float]:
    """Значения одного показателя по датам. Некорректные точки пропускаются, а не заменяются нулём."""
    points: dict[str, float] = {}
    for item in indicators.get(name) or []:
        if not isinstance(item, dict) or not isinstance(item.get("date"), str):
            continue
        try:
            points[item["date"][:10]] = float(item["value"])
        except (KeyError, TypeError, ValueError):
            continue
    return points


def _records(project_id: str, indicators: dict[str, Any]) -> list[dict[str, Any]]:
    shows, clicks, position = (_series(indicators, name) for name in _INDICATORS)
    records = []
    for day in sorted(set(shows) | set(clicks) | set(position)):
        shown, clicked = shows.get(day), clicks.get(day)
        records.append({
            "project_id": project_id, "date": day, "query": None, "url": None,
            "shows": None if shown is None else int(shown), "clicks": None if clicked is None else int(clicked),
            "ctr": clicked / shown if shown and clicked is not None else None,
            "position": position.get(day),
            "raw_data": {"date": day, "TOTAL_SHOWS": shown, "TOTAL_CLICKS": clicked, "AVG_SHOW_POSITION": position.get(day)},
        })
    return records


def _aggregate(records: list[dict[str, Any]], start_date: date, end_date: date) -> dict[str, Any]:
    shows = sum(r["shows"] for r in records if r["shows"] is not None)
    clicks = sum(r["clicks"] for r in records if r["clicks"] is not None)
    weighted = [(r["position"], r["shows"]) for r in records if r["position"] is not None and r["shows"]]
    weight = sum(w for _, w in weighted)
    return {
        "shows": shows, "clicks": clicks,
        "ctr": round(clicks / shows, 4) if shows else None,
        "avg_position": round(sum(p * w for p, w in weighted) / weight, 4) if weight else None,
        "rows_count": len(records), "aggregation": "sum_of_daily_values",
        "period_start": start_date.isoformat(), "period_end": end_date.isoformat(),
    }


def _request(integration: dict[str, Any], start_date: date, end_date: date) -> dict[str, Any]:
    token = str(integration.get("token") or "").strip()
    user_id = str(integration.get("user_id") or "").strip()
    host_id = str(integration.get("host_id") or "").strip()
    if not token or not user_id or not host_id:
        raise ValueError("yandex_credentials_missing")
    response = httpx.get(
        _API.format(user_id=user_id, host_id=host_id),
        params=[("query_indicator", name) for name in _INDICATORS]
        + [("device_type_indicator", "ALL"), ("date_from", start_date.isoformat()), ("date_to", end_date.isoformat())],
        headers={"Authorization": f"OAuth {token}"},
        timeout=20.0,
    )
    response.raise_for_status()
    return response.json()


def fetch_yandex_rows(project_id: str, start_date: date, end_date: date, row_limit: int = 500) -> dict[str, Any]:
    period = period_of(start_date, end_date)
    host_id: str | None = None
    try:
        integration = _load_integration(project_id)
        host_id = str(integration.get("host_id") or "").strip() or None
        payload = _request(integration, start_date, end_date)
    except Exception as exc:  # noqa: BLE001 - причина разбирается в source_health
        return _failure(project_id, host_id, exc, period)
    indicators = payload.get("indicators") if isinstance(payload, dict) else None
    if not isinstance(indicators, dict):
        return _failure(project_id, host_id, ValueError("yandex_response_shape_unexpected"), period)
    records = _records(project_id, indicators)[:row_limit]
    state = sh.HEALTHY if records else sh.NO_DATA
    reason = None if records else "no_rows_for_period"
    record_health(project_id, "yandex", state, reason, None)
    aggregate = _aggregate(records, start_date, end_date) if records else {**_EMPTY, "period_start": period[0], "period_end": period[1]}
    return to_result(Outcome("yandex", state, aggregate, _provenance(project_id, host_id, period), reason, None, records))
