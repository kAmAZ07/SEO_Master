"""AL-9: состояния источников и происхождение значений (services/project_integrations/source_health.py, ТЗ §8.1, §8.4).

Исключения создаются настоящими классами googleapiclient, google-auth и httpx. Файл исполняется в профиле services/reporting_service.
"""
import json
from datetime import datetime, timedelta, timezone

import httplib2
import httpx
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from services.project_integrations import source_health as sh

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def google_error(status, reason=None, provider_status=None):
    body = {"error": {"code": status, "message": "secret token=abc123 leaked", "status": provider_status,
                      "errors": [{"reason": reason}] if reason else []}}
    return HttpError(httplib2.Response({"status": str(status)}), json.dumps(body).encode())


def http_status_error(status):
    request = httpx.Request("GET", "https://api.webmaster.yandex.net/v4/user/1?token=abc123")
    return httpx.HTTPStatusError("boom token=abc123", request=request, response=httpx.Response(status, request=request))


@pytest.mark.parametrize("exc,state,reason", [
    (google_error(401), sh.CONSENT_REQUIRED, "authorization_required"),
    (google_error(403, "forbidden"), sh.FORBIDDEN, "access_forbidden"),
    (google_error(403, "insufficientPermissions"), sh.FORBIDDEN, "access_forbidden"),
    (google_error(403, "rateLimitExceeded"), sh.QUOTA_EXCEEDED, "quota_exceeded"),
    (google_error(403, "dailyLimitExceeded"), sh.QUOTA_EXCEEDED, "quota_exceeded"),
    (google_error(429, None, "RESOURCE_EXHAUSTED"), sh.QUOTA_EXCEEDED, "quota_exceeded"),
    (google_error(404), sh.ERROR, "resource_not_found"),
    (google_error(500), sh.ERROR, "provider_unavailable"),
    (google_error(503), sh.ERROR, "provider_unavailable"),
    (google_error(400), sh.ERROR, "provider_rejected_request"),
    (RefreshError("invalid_grant: Token has been expired or revoked.", {"error": "invalid_grant"}), sh.REVOKED, "credentials_revoked"),
    (RefreshError("something else"), sh.CONSENT_REQUIRED, "authorization_required"),
    (http_status_error(401), sh.CONSENT_REQUIRED, "authorization_required"),
    (http_status_error(403), sh.FORBIDDEN, "access_forbidden"),
    (http_status_error(429), sh.QUOTA_EXCEEDED, "quota_exceeded"),
    (http_status_error(502), sh.ERROR, "provider_unavailable"),
    (httpx.ReadTimeout("t"), sh.ERROR, "provider_timeout"),
    (httpx.ConnectError("refused"), sh.ERROR, "provider_unreachable"),
    (ValueError("gsc_credentials_missing"), sh.NOT_CONFIGURED, "gsc_credentials_missing"),
    (ValueError("ga4_property_id_missing"), sh.NOT_CONFIGURED, "ga4_property_id_missing"),
    (LookupError("gsc integration is not configured for project 1"), sh.NOT_CONFIGURED, "integration_not_configured"),
    (ValueError("Some free text with secret=abc"), sh.ERROR, "unexpected_error"),
    (RuntimeError("password=hunter2"), sh.ERROR, "unexpected_error"),
])
def test_exceptions_map_to_states_without_leaking_text(exc, state, reason):
    failure = sh.classify_exception(exc)
    assert (failure.state, failure.reason) == (state, reason)
    assert "abc123" not in repr(failure) and "hunter2" not in repr(failure) and "secret" not in repr(failure)


def test_provider_code_and_status_are_kept_for_support():
    failure = sh.classify_exception(google_error(403, "rateLimitExceeded"))
    assert failure.provider_code == "ratelimitexceeded" and failure.http_status == 403


def test_every_state_is_in_the_vocabulary_and_no_state_is_duplicated():
    assert len(set(sh.STATES)) == len(sh.STATES)
    for required in ("not_configured", "consent_required", "syncing", "healthy", "no_data", "stale",
                     "quota_exceeded", "forbidden", "revoked", "error"):
        assert required in sh.STATES


def test_health_record_rejects_unknown_state():
    with pytest.raises(ValueError):
        sh.health_record("connected", None, None)


def test_saved_key_without_sync_is_not_verified_never_healthy():
    for details in (None, {}, {"health": None}, {"health": {"state": "bogus"}}, {"health": "healthy"}):
        assert sh.effective_health(details, NOW)["state"] == sh.NOT_VERIFIED


def test_fresh_success_is_kept_and_old_success_becomes_stale():
    fresh = {"health": sh.health_record(sh.HEALTHY, None, None, NOW - timedelta(days=6, hours=23))}
    old = {"health": sh.health_record(sh.HEALTHY, None, None, NOW - timedelta(days=7, seconds=1))}
    assert sh.effective_health(fresh, NOW)["state"] == sh.HEALTHY
    assert sh.effective_health(old, NOW)["state"] == sh.STALE
    no_data_old = {"health": sh.health_record(sh.NO_DATA, "no_rows_for_period", None, NOW - timedelta(days=30))}
    assert sh.effective_health(no_data_old, NOW)["state"] == sh.STALE


def test_errors_are_never_aged_into_stale():
    record = {"health": sh.health_record(sh.FORBIDDEN, "access_forbidden", "forbidden", NOW - timedelta(days=90))}
    assert sh.effective_health(record, NOW)["state"] == sh.FORBIDDEN


def test_corrupt_timestamp_counts_as_stale_not_healthy():
    record = {"health": {"state": sh.HEALTHY, "checked_at": "not-a-date"}}
    assert sh.effective_health(record, NOW)["state"] == sh.STALE


def test_stale_threshold_is_configurable_and_validated(monkeypatch):
    monkeypatch.setenv("SOURCE_STALE_DAYS", "2")
    assert sh.stale_after() == timedelta(days=2)
    for bad in ("0", "91", "x", "1.5"):
        monkeypatch.setenv("SOURCE_STALE_DAYS", bad)
        with pytest.raises(ValueError):
            sh.stale_after()


def test_provenance_has_every_field_required_by_the_spec():
    result = sh.provenance(source="gsc", connection_id="p:gsc:sc-domain:e.test", fetched_at=NOW,
                           period=("2026-11-01", "2026-11-28"), method="by_property", version="gsc-v1",
                           units={"clicks": "count"}, quality={"data_state": "final"})
    assert set(result) == {"source", "connection_id", "fetched_at", "period", "aggregation", "units",
                           "availability", "quality", "reason"}
    assert result["availability"] == "measured" and result["period"] == {"start": "2026-11-01", "end": "2026-11-28"}
    assert result["aggregation"] == {"method": "by_property", "version": "gsc-v1"}



class _Row:
    def __init__(self, platform, details):
        self.platform, self.details = platform, details
        self.creds_hint, self.connected_at, self.updated_at = "h", None, None


@pytest.mark.parametrize("platform", ["gsc", "ga4", "yandex"])
def test_saved_key_is_not_reported_as_connected(platform):
    from services.project_integrations.integrations_service import IntegrationsService

    payload = IntegrationsService().serialize_integration(_Row(platform, {"status": "connected"}))
    assert payload["connected"] is True
    assert payload["status"] == sh.NOT_VERIFIED
    assert payload["health"]["reason"] == "no_sync_yet"


def test_recorded_health_is_exposed_and_other_platforms_are_unchanged():
    from services.project_integrations.integrations_service import IntegrationsService

    service = IntegrationsService()
    record = sh.health_record(sh.FORBIDDEN, "access_forbidden", "403")
    assert service.serialize_integration(_Row("gsc", {"health": record}))["status"] == sh.FORBIDDEN
    assert service.serialize_integration(_Row("tilda", {"status": "connected"}))["status"] == "connected"
