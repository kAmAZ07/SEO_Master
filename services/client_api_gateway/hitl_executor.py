"""One executor: read-only preflight, authoritative linearization, one exact apply.

An unknown outcome is reconciled through CMS status, never a second blind apply.
Transport credentials and endpoint bindings are server-owned, not caller payload.
"""
import asyncio
import json
import os
import re
from typing import Any, Awaitable, Protocol

import httpx
from fastapi import HTTPException

from services.client_api_gateway.config import settings
from services.client_api_gateway.wordpress_v2 import WordPressV2
from shared.hitl_execution import ExecutionError, ExecutionRequest, PreparationError, RecoveryError, RecoveryReport, UUID_PATTERN, WordPressBinding, canonical
from shared.cms_http import CMSHttpClient
from shared.hitl_rollback import RollbackRequest
from shared.hitl_verification import block_matches
from services.client_api_gateway.public_verifier import PublicPageReader, PublicReadError

CONFIRMED_STATES = frozenset({"applied_unverified", "no_op", "verifying", "verified", "verification_failed",
    "rollback_applied_unverified", "rollback_verifying", "rollback_verified", "rollback_verification_failed", "rollback_in_progress", "rolled_back"})


def wordpress_target(project_id: str, binding: WordPressBinding | None = None, *, http: CMSHttpClient | None = None) -> WordPressV2:
    try:
        raw = settings.WORDPRESS_V2_TARGETS_JSON or ""
        if len(raw) > 1_048_576:
            raise ValueError()
        targets = json.loads(raw)
        target = targets[project_id]
        if not isinstance(target, dict) or set(target) != {"base_url", "site_id", "key_id", "secret_ref", "receipt_secret_ref"}:
            raise ValueError()
        configured = WordPressBinding.model_validate({key: target[key] for key in ("base_url", "site_id", "key_id")})
        if binding is not None and binding != configured:
            raise ExecutionError("cms_integration_invalidated")
        secrets = []
        for name in ("secret_ref", "receipt_secret_ref"):
            reference = target[name]
            if not isinstance(reference, str) or not reference.startswith("env:") or not reference[4:].isidentifier():
                raise ValueError()
            secrets.append(os.environ.get(reference[4:], ""))
        return WordPressV2(project_id, configured, *secrets, http=http)
    except (ValueError, KeyError, TypeError):
        raise HTTPException(503, "wordpress_v2_binding_unconfigured") from None


class Authority(Protocol):
    def __call__(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Awaitable[dict[str, Any]]: ...


class TargetFactory(Protocol):
    def __call__(self, project_id: str, binding: WordPressBinding | None = None) -> WordPressV2: ...


async def authority_request(method: str, path: str, payload: dict[str, Any] | None = None,
                            *, authorization: str | None = None) -> dict[str, Any]:
    key = settings.MANAGEMENT_EXECUTOR_API_KEY or ""
    internal_key = settings.INTERNAL_API_KEY or ""
    if len(key) < 32 or len(internal_key) < 32:
        raise HTTPException(503, "executor_identity_unconfigured")
    headers = {"X-Internal-API-Key": internal_key, "X-Executor-Key": key}
    if authorization is not None:
        headers["Authorization"] = authorization
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
            response = await client.request(method, settings.MANAGEMENT_SERVICE_URL.rstrip("/") + "/internal/executions" + path,
                                            json=payload, headers=headers)
        data = response.json()
    except (httpx.RequestError, ValueError):
        raise HTTPException(503, "execution_authority_unavailable") from None
    if response.status_code >= 400:
        detail = data.get("detail", "execution_authority_rejected") if isinstance(data, dict) else "execution_authority_rejected"
        raise HTTPException(response.status_code, detail)
    if not isinstance(data, dict):
        raise HTTPException(502, "execution_authority_invalid")
    return data


class HITLExecutor:
    def __init__(self, authorization: str, *, authority: Authority | None = None, target_factory: TargetFactory | None = None,
                 public_reader: PublicPageReader | None = None):
        if (not authorization.lower().startswith("bearer ") or not authorization[7:].strip() or len(authorization) > 8192):
            raise HTTPException(401, "user_session_required")
        self.authorization = authorization
        self.authority = authority or self._authority
        self.target_factory = target_factory or wordpress_target
        self.public_reader = public_reader or PublicPageReader()

    async def read(self, operation_id: str) -> dict[str, Any]:
        return await self.authority("GET", "/" + operation_id)

    async def cancel(self, operation_id: str) -> dict[str, Any]:
        return await self.authority("POST", "/" + operation_id + "/cancel")

    async def _authority(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return await authority_request(method, path, payload, authorization=self.authorization)

    async def execute(self, references: ExecutionRequest) -> dict[str, Any]:
        operation_id = references.operation_id
        try:
            operation = await self.authority("GET", "/" + operation_id)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            operation = await self.authority("POST", "/queue", references.model_dump())
        record = operation["record"]
        if record.get("operation_type", "apply") != "apply":
            raise HTTPException(409, "execution_operation_type_conflict")
        return await self._execute_operation(references, operation)

    async def rollback(self, original_id: str, request: RollbackRequest) -> dict[str, Any]:
        # Queue is idempotent but still authorizes this explicit user request.
        operation = await self.authority("POST", "/" + original_id + "/rollback/queue", request.model_dump())
        record = operation["record"]
        if (record.get("operation_type") != "rollback" or record.get("original_operation_id") != original_id
                or record.get("reason") != request.reason or record.get("operation_id") != request.operation_id):
            raise HTTPException(502, "execution_authority_invalid")
        refs = ExecutionRequest.model_validate({key: record[key] for key in ExecutionRequest.model_fields})
        return await self._execute_operation(refs, operation)

    async def _execute_operation(self, references: ExecutionRequest, operation: dict[str, Any]) -> dict[str, Any]:
        record = operation["record"]
        operation_id = references.operation_id
        if any(record.get(key) != value for key, value in references.model_dump().items()):
            raise HTTPException(409, "execution_idempotency_conflict")
        if operation["state"] in CONFIRMED_STATES:
            return operation
        if operation["state"] in {"applying", "outcome_unknown", "needs_reconciliation"}:
            return await StatusReconciler(authority=self.authority, target_factory=self.target_factory).once(operation_id) or operation
        if operation["state"] in {"rejected", "unsupported", "conflict", "failed_before_apply", "cancelled"}:
            return operation
        claimed = await self.authority("POST", "/" + operation_id + "/preparation/claim")
        operation, token = claimed["operation"], claimed["lease_id"]
        if token is None:
            return operation
        if not isinstance(token, str) or re.fullmatch(UUID_PATTERN, token) is None:
            raise HTTPException(502, "preparation_claim_invalid")
        record = operation["record"]
        try:
            binding = WordPressBinding.model_validate(record["binding"]) if "binding" in record else None
            target = self.target_factory(record["project_id"], binding)
            if record.get("operation_type") == "rollback" and record["version"].get("operation_type") == "internal_link":
                current = await target.preflight(record["version"], reverse_link=True)
            else:
                current = await target.preflight(record["version"])
            if operation.get("prepared", True) and current != record["before"]:
                raise ExecutionError("cms_precondition_conflict")
            public_baseline = None
            if record.get("operation_type", "apply") == "apply" and not operation.get("public_baseline"):
                try:
                    if record["version"].get("operation_type") in {"h1", "internal_link"}:
                        observed = await self.public_reader.read_version(record["version"])
                        if not block_matches(record["version"], observed.facts, original=True):
                            raise ExecutionError("cms_precondition_conflict")
                    else:
                        observed = await self.public_reader.read(record["version"]["target"]["url"])
                except PublicReadError:
                    raise ExecutionError("public_baseline_unavailable") from None
                if observed.status != 200 or observed.facts is None:
                    raise ExecutionError("public_baseline_unavailable")
                public_baseline = observed.model_dump(mode="json")
            operation = await self.authority("POST", "/reserve", {**references.model_dump(),
                "binding": target.binding.model_dump(), "before": current, "lease_id": token, "public_baseline": public_baseline})
            await target.dry_run(operation["record"])
            operation = await self.authority("POST", "/" + operation_id + "/preparation/ready", {"lease_id": token})
            if operation["state"] != "ready":
                return operation
            # begin is a fresh authorization/lease check, not an HTTP success guess.
            begun = await self.authority("POST", "/" + operation_id + "/begin", {"lease_id": token})
            if (begun.get("state") != "applying" or canonical(begun.get("record")) != canonical(operation["record"])
                    or begun.get("record_hash") != operation.get("record_hash")):
                raise HTTPException(502, "execution_authority_invalid")
            operation = begun
        except Exception as exc:
            error = preparation_error(exc)
            try:
                return await self.authority("POST", "/" + operation_id + "/preparation/fail", {"lease_id": token, "error_code": error})
            except Exception:
                # begin may have committed despite a lost response. Its state/lease
                # fence rejects downgrade to pre-write failure; never dispatch apply.
                raise exc
        try:
            receipt = await target.apply(operation["record"])
        except BaseException:
            try:
                await asyncio.shield(self.authority("POST", "/" + operation_id + "/finish", {"receipt": None}))
            except Exception:
                pass  # Durable state stays applying and is reconciled via CMS status only.
            raise
        return await self.authority("POST", "/" + operation_id + "/finish", {"receipt": receipt})


def preparation_error(exc: Exception) -> PreparationError:
    code = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
    if code.startswith("execution_authority_"):
        return "authority_unavailable"
    if any(marker in code for marker in ("precondition", "dry_run_conflict", "target_url_mismatch")):
        return "cms_precondition_conflict"
    if any(marker in code for marker in ("unsupported", "managed_cms_target_required")):
        return "cms_unsupported"
    if any(marker in code for marker in ("binding", "integration", "key_unconfigured", "pairing")) or code.startswith(("cms_request_rejected:401", "cms_request_rejected:403")):
        return "integration_changed"
    if "expired" in code:
        return "authorization_expired"
    if any(marker in code for marker in ("signature", "snapshot", "response_invalid", "duplicate_json")):
        return "cms_contract_invalid"
    if isinstance(exc, HTTPException) and exc.status_code in {401, 403, 409}:
        return "authorization_rejected"
    return "cms_unavailable"


class StatusReconciler:
    """Recovery can call status only. It has no reserve/begin/preflight/apply branch."""
    def __init__(self, *, authority: Authority | None = None, target_factory: TargetFactory | None = None):
        self.authority = authority or authority_request
        self.target_factory = target_factory or wordpress_target

    async def once(self, operation_id: str | None = None) -> dict[str, Any] | None:
        claim = await self.authority("POST", "/recovery/claim", {"operation_id": operation_id})
        operation, token = claim.get("operation"), claim.get("lease_id")
        if operation is None and token is None:
            return None
        if not isinstance(operation, dict):
            raise HTTPException(502, "recovery_claim_invalid")
        if token is None:
            return operation
        if not isinstance(token, str) or re.fullmatch(UUID_PATTERN, token) is None:
            raise HTTPException(502, "recovery_claim_invalid")
        record = operation["record"]
        receipt: dict[str, Any] | None = None
        error: RecoveryError | None = None
        try:
            target = self.target_factory(record["project_id"], WordPressBinding.model_validate(record["binding"]))
        except (ExecutionError, HTTPException, ValueError, TypeError):
            error = "integration_changed"
        else:
            try:
                receipt = await target.status(record)
            except ExecutionError as exc:
                code = str(exc)
                if code == "cms_operation_not_found":
                    error = "operation_not_found"
                elif any(marker in code for marker in ("receipt", "signature", "response_invalid", "duplicate_json")):
                    error = "receipt_invalid"
                elif code.startswith("cms_request_rejected:401") or code == "cms_redirect_forbidden":
                    error = "integration_changed"
                else:
                    error = "cms_unavailable"
            except Exception:
                error = "cms_unavailable"
        report = RecoveryReport(lease_id=token, receipt=receipt, error_code=error)
        return await self.authority("POST", "/recovery/" + record["operation_id"] + "/report", report.model_dump())
