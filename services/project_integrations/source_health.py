"""Состояния подключённых источников и происхождение значений (ТЗ §8.1, §8.4).

Источник сообщает одно из состояний словаря `STATES`. Принятие ключа и HTTP 200 состоянием `healthy` не
считаются: здоровье берётся только из результата настоящей синхронизации. Ошибки разбираются по структурным
полям (HTTP-код, причина провайдера), текст исключения в данные не попадает: в нём бывают URL с токенами.
Модуль не зависит от других сервисов, чтобы работать в каждом образе, где есть `project_integrations`.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

NOT_CONFIGURED = "not_configured"
NOT_VERIFIED = "not_verified"
CONSENT_REQUIRED = "consent_required"
SYNCING = "syncing"
HEALTHY = "healthy"
NO_DATA = "no_data"
STALE = "stale"
QUOTA_EXCEEDED = "quota_exceeded"
FORBIDDEN = "forbidden"
REVOKED = "revoked"
ERROR = "error"

# Словарь ТЗ §8.1 плюс `not_verified`: ключ сохранён, но ни одной синхронизации ещё не было.
STATES = (NOT_CONFIGURED, NOT_VERIFIED, CONSENT_REQUIRED, SYNCING, HEALTHY, NO_DATA, STALE,
          QUOTA_EXCEEDED, FORBIDDEN, REVOKED, ERROR)
USABLE_STATES = frozenset({HEALTHY})
DEFAULT_STALE_DAYS = 7
_QUOTA_REASONS = frozenset({"ratelimitexceeded", "userratelimitexceeded", "quotaexceeded", "dailylimitexceeded",
                            "resource_exhausted", "concurrent_requests_limit_exceeded"})
_TIMEOUTS = frozenset({"TimeoutException", "ReadTimeout", "ConnectTimeout", "WriteTimeout", "PoolTimeout"})
_NETWORK = frozenset({"RequestError", "TransportError", "ConnectError", "NetworkError", "ReadError", "WriteError",
                      "RemoteProtocolError", "ProxyError"})
_YANDEX_CODES = {
    "HOST_NOT_VERIFIED": (FORBIDDEN, "host_not_verified"),
    "INVALID_USER_ID": (FORBIDDEN, "user_id_mismatch"),
    "HOST_NOT_INDEXED": (NO_DATA, "host_not_indexed"),
    "HOST_NOT_LOADED": (NO_DATA, "host_data_not_loaded"),
}
_CODE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")


@dataclass(frozen=True)
class Failure:
    """Классифицированный сбой: состояние, безопасный код причины и код провайдера."""

    state: str
    reason: str
    provider_code: str | None = None
    http_status: int | None = None


def stale_after() -> timedelta:
    """Через сколько дней без новой синхронизации здоровье считается устаревшим (`SOURCE_STALE_DAYS`, 1–90)."""
    raw = (os.getenv("SOURCE_STALE_DAYS") or "").strip()
    if not raw:
        return timedelta(days=DEFAULT_STALE_DAYS)
    try:
        days = int(raw)
    except ValueError as exc:
        raise ValueError("SOURCE_STALE_DAYS: ожидается целое число") from exc
    if not 1 <= days <= 90:
        raise ValueError("SOURCE_STALE_DAYS: допустимо от 1 до 90")
    return timedelta(days=days)


def _google_detail(exc: Any) -> tuple[int | None, str | None, str | None]:
    """HTTP-статус, статус и причина из тела ошибки Google API. Тело читается только как JSON."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        body = json.loads((getattr(exc, "content", b"") or b"{}").decode("utf-8", errors="replace"))
        error = body.get("error", {}) if isinstance(body, dict) else {}
    except (ValueError, AttributeError):
        error = {}
    items = error.get("errors") if isinstance(error, dict) else None
    reason = items[0].get("reason") if isinstance(items, list) and items and isinstance(items[0], dict) else None
    return (int(status) if isinstance(status, (int, str)) and str(status).isdigit() else None,
            error.get("status") if isinstance(error, dict) else None, reason)


def _from_http(status: int | None, provider_status: str | None, reason: str | None) -> Failure:
    code = str(reason or provider_status or "").lower() or None
    if status == 429 or (code or "") in _QUOTA_REASONS:
        return Failure(QUOTA_EXCEEDED, "quota_exceeded", code, status)
    if status == 401:
        return Failure(CONSENT_REQUIRED, "authorization_required", code, status)
    if status == 403:
        return Failure(FORBIDDEN, "access_forbidden", code, status)
    if status == 404:
        return Failure(ERROR, "resource_not_found", code, status)
    if status is not None and status >= 500:
        return Failure(ERROR, "provider_unavailable", code, status)
    return Failure(ERROR, "provider_rejected_request", code, status)


def _json_error_code(response: Any) -> str | None:
    """`error_code` из JSON-тела ответа (Яндекс.Вебмастер). Остальной текст ответа не читается."""
    try:
        body = response.json()
    except (ValueError, AttributeError):
        return None
    code = body.get("error_code") if isinstance(body, dict) else None
    return code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", code) else None


def _from_provider_code(code: str | None) -> Failure | None:
    known = _YANDEX_CODES.get(code or "")
    return Failure(known[0], known[1], (code or "").lower()) if known else None


def _is_revoked(exc: BaseException) -> bool:
    details = " ".join(str(item) for item in getattr(exc, "args", ())).lower()
    return "invalid_grant" in details or "token has been expired or revoked" in details


def classify_exception(exc: BaseException) -> Failure:
    """Состояние источника по исключению. Текст исключения в результат не попадает."""
    name = type(exc).__name__
    if name == "HttpError":
        return _from_http(*_google_detail(exc))
    if name == "RefreshError":
        return Failure(REVOKED, "credentials_revoked", "invalid_grant") if _is_revoked(exc) \
            else Failure(CONSENT_REQUIRED, "authorization_required", None)
    if name == "HTTPStatusError":
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        return _from_provider_code(_json_error_code(response)) or _from_http(status, None, None)
    if name in _TIMEOUTS or isinstance(exc, TimeoutError):
        return Failure(ERROR, "provider_timeout")
    if name in _NETWORK or isinstance(exc, OSError):
        return Failure(ERROR, "provider_unreachable")
    return _from_code(exc)


def _from_code(exc: BaseException) -> Failure:
    """Свои ошибки подключения несут машинный код в сообщении (`gsc_credentials_missing`)."""
    text = str(exc).strip()
    if isinstance(exc, (ValueError, LookupError)) and _CODE.match(text):
        if text.endswith("_missing") or text.endswith("_not_configured"):
            return Failure(NOT_CONFIGURED, text)
        return Failure(ERROR, text)
    if isinstance(exc, LookupError):
        return Failure(NOT_CONFIGURED, "integration_not_configured")
    return Failure(ERROR, "unexpected_error")


def no_data_failure() -> Failure:
    return Failure(NO_DATA, "no_rows_for_period")


def provenance(*, source: str, connection_id: str, fetched_at: datetime, period: tuple[str, str],
               method: str, version: str, units: Mapping[str, str], quality: Mapping[str, Any] | None = None,
               availability: str = "measured", reason: str | None = None) -> dict[str, Any]:
    """Происхождение набора значений источника (ТЗ §8.4). Значения без данных остаются `None`, а не нулём."""
    return {
        "source": source,
        "connection_id": connection_id,
        "fetched_at": fetched_at.astimezone(timezone.utc).isoformat(),
        "period": {"start": period[0], "end": period[1]},
        "aggregation": {"method": method, "version": version},
        "units": dict(units),
        "availability": availability,
        "quality": dict(quality or {}),
        "reason": reason,
    }


def health_record(state: str, reason: str | None, provider_code: str | None, now: datetime | None = None) -> dict[str, Any]:
    """Запись здоровья для `details.health` интеграции."""
    if state not in STATES:
        raise ValueError("source_state_unknown")
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return {"state": state, "reason": reason, "provider_code": provider_code, "checked_at": moment.isoformat()}


def effective_health(details: Mapping[str, Any] | None, now: datetime | None = None) -> dict[str, Any]:
    """Состояние для UI. Нет записи — `not_verified`; успешная запись старше порога — `stale`."""
    record = (details or {}).get("health")
    if not isinstance(record, Mapping) or record.get("state") not in STATES:
        return {"state": NOT_VERIFIED, "reason": "no_sync_yet", "provider_code": None, "checked_at": None}
    result = {key: record.get(key) for key in ("state", "reason", "provider_code", "checked_at")}
    if result["state"] in (HEALTHY, NO_DATA) and _is_old(result["checked_at"], now):
        result.update(state=STALE, reason="last_sync_too_old")
    return result


def _is_old(checked_at: Any, now: datetime | None) -> bool:
    try:
        moment = datetime.fromisoformat(str(checked_at))
    except ValueError:
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - moment) > stale_after()
