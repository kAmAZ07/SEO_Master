"""AL-9: коннекторы GSC, GA4 и Яндекс.Вебмастер возвращают состояние и происхождение, а не нули (ТЗ §8.1–8.4).

Провайдеры подменены на уровне клиента; ошибки и ответы создаются настоящими классами googleapiclient и httpx.
Файл исполняется в профиле services/reporting_service.
"""
import json
from datetime import date
from unittest.mock import Mock

import httplib2
import httpx
import pytest
from googleapiclient.errors import HttpError

from services.project_integrations import source_health as sh
from services.reporting_service.connectors import (
    common,
    ga4_connector,
    gsc_connector,
    yandex_connector,
)

START, END = date(2026, 11, 1), date(2026, 11, 28)
SECRET = "tok-SECRET-123"


@pytest.fixture(autouse=True)
def health(monkeypatch):
    log = []
    monkeypatch.setattr(common, "health_sink", lambda project, platform, record: log.append((project, platform, record)))
    return log


def google_error(status, reason=None):
    body = {"error": {"message": f"leaked {SECRET}", "errors": [{"reason": reason}] if reason else []}}
    return HttpError(httplib2.Response({"status": str(status)}), json.dumps(body).encode())


def gsc_service(monkeypatch, handler):
    monkeypatch.setattr(gsc_connector, "_resolve_property_url", Mock(return_value=({}, "https://e.test/")))
    monkeypatch.setattr(gsc_connector, "_load_credentials", Mock(return_value=object()))
    service = Mock()
    service.searchanalytics.return_value.query.side_effect = lambda **kw: Mock(execute=lambda: handler(kw["body"]))
    monkeypatch.setattr(gsc_connector, "build", Mock(return_value=service))


def assert_unavailable(result, state):
    assert result["state"] == state and result["available"] is False and result["status"] == "degraded"
    assert all(value is None for key, value in result["aggregate"].items() if key in ("clicks", "impressions", "sessions", "users", "shows", "revenue"))
    assert result["provenance"]["availability"] == "unavailable" and result["provenance"]["reason"] == result["reason"]
    assert SECRET not in json.dumps(result, default=str)


@pytest.mark.parametrize("error,state", [
    (google_error(401), sh.CONSENT_REQUIRED), (google_error(403, "forbidden"), sh.FORBIDDEN),
    (google_error(403, "rateLimitExceeded"), sh.QUOTA_EXCEEDED), (google_error(500), sh.ERROR),
])
def test_gsc_failure_has_state_provider_code_and_no_numbers(monkeypatch, health, error, state):
    def handler(_body):
        raise error

    gsc_service(monkeypatch, handler)
    result = gsc_connector.fetch_gsc_rows("p1", "https://e.test/", START, END)
    assert_unavailable(result, state)
    assert health[-1][1:] == ("gsc", health[-1][2]) and health[-1][2]["state"] == state


def test_gsc_missing_credentials_is_not_configured_and_not_recorded(monkeypatch, health):
    monkeypatch.setattr(gsc_connector, "_resolve_property_url", Mock(return_value=({}, "https://e.test/")))
    monkeypatch.setattr(gsc_connector, "_load_credentials", Mock(side_effect=ValueError("gsc_credentials_missing")))
    result = gsc_connector.fetch_gsc_rows("p1", "https://e.test/", START, END)
    assert_unavailable(result, sh.NOT_CONFIGURED)
    assert result["reason"] == "gsc_credentials_missing"
    assert health == []


def test_gsc_summary_failure_is_a_state_not_an_exception(monkeypatch):
    def handler(_body):
        raise google_error(403, "forbidden")

    gsc_service(monkeypatch, handler)
    result = gsc_connector.fetch_gsc_summary("p1", "https://e.test/", 14, 0)
    assert result["status"] == "degraded" and result["state"] == sh.FORBIDDEN and result["clicks"] is None


def test_gsc_success_has_provenance_and_records_healthy(monkeypatch, health):
    def handler(body):
        if "dimensions" in body:
            return {"rows": [{"keys": ["2026-11-01", "q", "/"], "clicks": 1, "impressions": 3, "position": 2.0}]}
        return {"rows": [{"clicks": 20, "impressions": 60, "ctr": 1 / 3, "position": 4.2}]}

    gsc_service(monkeypatch, handler)
    result = gsc_connector.fetch_gsc_rows("p1", "https://e.test/", START, END)
    prov = result["provenance"]
    assert result["state"] == sh.HEALTHY and result["available"] and result["status"] == "ok"
    assert prov["connection_id"] == "p1:gsc:https://e.test/" and prov["period"] == {"start": "2026-11-01", "end": "2026-11-28"}
    assert prov["aggregation"]["method"] == "by_property" and prov["quality"]["data_state"] == "final"
    assert prov["units"]["avg_position"] == "rank" and prov["availability"] == "measured"
    assert health[-1][2]["state"] == sh.HEALTHY


def test_gsc_no_rows_is_no_data_not_zero(monkeypatch, health):
    gsc_service(monkeypatch, lambda body: {"rows": []})
    result = gsc_connector.fetch_gsc_rows("p1", "https://e.test/", START, END)
    assert result["state"] == sh.NO_DATA and result["aggregate"]["clicks"] is None and result["status"] == "no_data"
    assert health[-1][2]["state"] == sh.NO_DATA


def test_health_recording_failure_never_breaks_the_read(monkeypatch):
    def broken(*_a):
        raise RuntimeError("db down")

    monkeypatch.setattr(common, "health_sink", broken)
    gsc_service(monkeypatch, lambda body: {"rows": [{"clicks": 1, "impressions": 2, "ctr": 0.5, "position": 3.0}]})
    assert gsc_connector.fetch_gsc_summary("p1", "https://e.test/")["state"] == sh.HEALTHY


# ---- GA4 -------------------------------------------------------------------------------------------------

def ga4_service(monkeypatch, handler):
    monkeypatch.setattr(ga4_connector, "_load_integration", Mock(return_value={"property_id": "123"}))
    monkeypatch.setattr(ga4_connector, "_load_credentials", Mock(return_value=object()))
    service = Mock()
    service.properties.return_value.runReport.side_effect = lambda **kw: Mock(execute=lambda: handler(kw["property"], kw["body"]))
    monkeypatch.setattr(ga4_connector, "build", Mock(return_value=service))
    return service


def metrics(*values):
    return {"metricValues": [{"value": str(value)} for value in values]}


def test_ga4_totals_come_from_a_separate_request_so_users_are_not_summed(monkeypatch):
    calls = []

    def handler(prop, body):
        calls.append((prop, [d["name"] for d in body["dimensions"]]))
        if not body["dimensions"]:
            return {"rows": [metrics(100, 70, 300, 42.5, 0.4, 5, 1234.5)], "metadata": {"currencyCode": "RUB", "timeZone": "Europe/Moscow"}}
        rows = [{"dimensionValues": [{"value": "20261101"}, {"value": "/a"}], **metrics(60, 50, 150, 40, 0.5, 3, 700)},
                {"dimensionValues": [{"value": "20261101"}, {"value": "/b"}], **metrics(40, 40, 150, 46, 0.3, 2, 534.5)}]
        return {"rows": rows}

    ga4_service(monkeypatch, handler)
    result = ga4_connector.fetch_ga4_rows("p1", START, END)
    assert calls[0] == ("properties/123", []) and calls[1][1] == ["date", "pagePath"]
    agg = result["aggregate"]
    assert (agg["sessions"], agg["users"], agg["bounce_rate"], agg["avg_session_duration"]) == (100, 70, 0.4, 42.5)
    assert len(result["records"]) == 2 and result["state"] == sh.HEALTHY
    prov = result["provenance"]
    assert prov["units"]["revenue"] == "RUB" and prov["quality"]["timezone"] == "Europe/Moscow"
    assert prov["quality"]["channel_filter"] == "none_all_channels" and prov["quality"]["revenue"] == "total_revenue_not_organic"
    assert prov["quality"]["conversions"] == "ga4_conversions_metric_not_leads"


def test_ga4_empty_report_is_no_data_with_nulls_not_zeros(monkeypatch):
    ga4_service(monkeypatch, lambda prop, body: {"rows": []})
    result = ga4_connector.fetch_ga4_rows("p1", START, END)
    assert result["state"] == sh.NO_DATA and result["aggregate"]["sessions"] is None and result["aggregate"]["revenue"] is None
    assert result["aggregate"]["bounce_rate"] is None and result["status"] == "no_data"


@pytest.mark.parametrize("error,state", [(google_error(403, "forbidden"), sh.FORBIDDEN), (google_error(429), sh.QUOTA_EXCEEDED),
                                         (google_error(401), sh.CONSENT_REQUIRED)])
def test_ga4_failure_has_null_numbers_and_state(monkeypatch, error, state):
    def handler(_prop, _body):
        raise error

    ga4_service(monkeypatch, handler)
    result = ga4_connector.fetch_ga4_rows("p1", START, END)
    assert_unavailable(result, state)
    assert result["aggregate"]["conversions"] is None and result["aggregate"]["bounce_rate"] is None


def test_ga4_detail_failure_keeps_totals_and_marks_partial(monkeypatch):
    def handler(_prop, body):
        if body["dimensions"]:
            raise google_error(500)
        return {"rows": [metrics(10, 8, 20, 30, 0.5, 1, 9)]}

    ga4_service(monkeypatch, handler)
    result = ga4_connector.fetch_ga4_rows("p1", START, END)
    assert result["status"] == "partial" and result["aggregate"]["sessions"] == 10 and result["records"] == []
    assert result["provenance"]["quality"]["detail_coverage"] == "unavailable"


def test_ga4_missing_property_is_not_configured(monkeypatch):
    monkeypatch.setattr(ga4_connector, "_load_integration", Mock(return_value={"property_id": ""}))
    result = ga4_connector.fetch_ga4_rows("p1", START, END)
    assert_unavailable(result, sh.NOT_CONFIGURED)
    assert result["reason"] == "ga4_property_id_missing"


# ---- Яндекс.Вебмастер --------------------------------------------------------------------------------------

def yandex_http(monkeypatch, status=200, body=None, captured=None):
    monkeypatch.setattr(yandex_connector, "_load_integration",
                        Mock(return_value={"token": SECRET, "user_id": "77", "host_id": "https:e.test:443"}))

    def get(url, params=None, headers=None, timeout=None):
        if captured is not None:
            captured.update(url=url, params=params, headers=headers)
        request = httpx.Request("GET", url)
        return httpx.Response(status, json=body if body is not None else {}, request=request)

    monkeypatch.setattr(yandex_connector.httpx, "get", get)


def series(name, *pairs):
    return {name: [{"date": f"2026-11-{day:02d}T00:00:00.000+03:00", "value": value} for day, value in pairs]}


def test_yandex_uses_documented_request_and_response_shape(monkeypatch):
    captured = {}
    body = {"indicators": {**series("TOTAL_SHOWS", (1, 100), (2, 300)), **series("TOTAL_CLICKS", (1, 10), (2, 20)),
                           **series("AVG_SHOW_POSITION", (1, 2.0), (2, 6.0))}}
    yandex_http(monkeypatch, body=body, captured=captured)
    result = yandex_connector.fetch_yandex_rows("p1", START, END)
    assert captured["url"].endswith("/v4/user/77/hosts/https:e.test:443/search-queries/all/history")
    assert [v for k, v in captured["params"] if k == "query_indicator"] == ["TOTAL_SHOWS", "TOTAL_CLICKS", "AVG_SHOW_POSITION"]
    assert ("device_type_indicator", "ALL") in captured["params"] and captured["headers"]["Authorization"] == f"OAuth {SECRET}"
    agg = result["aggregate"]
    assert (agg["shows"], agg["clicks"], agg["ctr"]) == (400, 30, 0.075)
    assert agg["avg_position"] == 5.0  # (2*100 + 6*300) / 400: вес — показы, а не среднее средних (4.0)
    assert result["state"] == sh.HEALTHY and len(result["records"]) == 2 and SECRET not in json.dumps(result["provenance"])


def test_yandex_empty_indicators_is_no_data(monkeypatch):
    yandex_http(monkeypatch, body={"indicators": {"TOTAL_SHOWS": []}})
    result = yandex_connector.fetch_yandex_rows("p1", START, END)
    assert result["state"] == sh.NO_DATA and result["aggregate"]["shows"] is None and result["aggregate"]["ctr"] is None


@pytest.mark.parametrize("status,code,state,reason", [
    (404, "HOST_NOT_VERIFIED", sh.FORBIDDEN, "host_not_verified"),
    (404, "HOST_NOT_LOADED", sh.NO_DATA, "host_data_not_loaded"),
    (404, "HOST_NOT_INDEXED", sh.NO_DATA, "host_not_indexed"),
    (403, "INVALID_USER_ID", sh.FORBIDDEN, "user_id_mismatch"),
    (401, None, sh.CONSENT_REQUIRED, "authorization_required"),
    (429, None, sh.QUOTA_EXCEEDED, "quota_exceeded"),
    (503, None, sh.ERROR, "provider_unavailable"),
])
def test_yandex_provider_errors_map_to_states(monkeypatch, health, status, code, state, reason):
    yandex_http(monkeypatch, status=status, body={"error_code": code, "error_message": f"x {SECRET}"} if code else {})
    result = yandex_connector.fetch_yandex_rows("p1", START, END)
    assert result["state"] == state and result["reason"] == reason and SECRET not in json.dumps(result, default=str)
    assert result["aggregate"]["shows"] is None and health[-1][2]["state"] == state


@pytest.mark.parametrize("body", [{"queries": []}, {"indicators": []}, [], {"indicators": None}])
def test_yandex_unexpected_shape_is_an_error_not_empty_success(monkeypatch, body):
    yandex_http(monkeypatch, body=body)
    result = yandex_connector.fetch_yandex_rows("p1", START, END)
    assert result["state"] == sh.ERROR and result["reason"] == "yandex_response_shape_unexpected"


def test_yandex_missing_credentials_is_not_configured(monkeypatch):
    monkeypatch.setattr(yandex_connector, "_load_integration", Mock(return_value={"token": "", "user_id": "1", "host_id": "h"}))
    result = yandex_connector.fetch_yandex_rows("p1", START, END)
    assert_unavailable(result, sh.NOT_CONFIGURED)
    assert result["reason"] == "yandex_credentials_missing"


def test_yandex_network_failure_is_an_error_state(monkeypatch):
    monkeypatch.setattr(yandex_connector, "_load_integration", Mock(return_value={"token": "t", "user_id": "1", "host_id": "h"}))

    def get(*_a, **_k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(yandex_connector.httpx, "get", get)
    assert yandex_connector.fetch_yandex_rows("p1", START, END)["reason"] == "provider_unreachable"
