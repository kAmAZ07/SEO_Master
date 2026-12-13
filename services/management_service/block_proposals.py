"""Prepare a managed WordPress block for the existing approval workflow."""

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy.orm import Session

from services.management_service.approval_policy import ApprovalError, UserActor
from services.management_service.approval_service import ApprovalService
from services.management_service.config import settings
from services.management_service.execution_service import ExecutionService
from services.management_service.models import TaskType
from services.management_service.proposal_handoff import audit_page
from services.management_service.task_access import accessible_task, check_target, require_editable
from services.semantic_service.proposals.builder import ChangeSpec, build_version
from services.semantic_service.proposals.model import (
    BlockPreview, ChangeMode, EvidenceRef, ExternalEntity, OperationType, RecommendationVersion, canonical_json,
)
from services.semantic_service.proposals.validators import validate_version
from shared.hitl_execution import BlockDraft, BlockInspection
from shared.projects.roles import Permission


async def _post(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False) as client:
            response = await client.post(url, headers=headers, json=payload)
        if response.status_code == 409:
            raise ApprovalError("wordpress_preview_conflict_or_manual_required")
        if response.status_code != 200:
            raise ApprovalError("wordpress_preview_unavailable", 503)
        data = response.json()
    except httpx.RequestError:
        raise ApprovalError("wordpress_preview_unavailable", 503) from None
    if not isinstance(data, dict):
        raise ApprovalError("wordpress_preview_invalid", 502)
    return data


async def prepare_block(db: Session, actor: UserActor, project_id: str, task_id: str,
                        draft: BlockDraft) -> dict[str, str]:
    approvals = ApprovalService(db)
    link = draft.field == "internal_link"

    def authorize() -> tuple[str, EvidenceRef, list[str]]:
        task = accessible_task(db, task_id, actor, Permission.MANAGE, lock=True)
        if str(task.project_id) != project_id:
            raise ApprovalError("task_not_found", 404)
        require_editable(db, task)
        if task.task_type != (TaskType.ADD_INTERNAL_LINKS if link else TaskType.UPDATE_CONTENT):
            raise ApprovalError("wordpress_task_type_mismatch")
        scope = approvals.project_scope(project_id, actor, Permission.MANAGE)
        check_target(scope, task.url)
        if draft.destination_url is not None:
            check_target(scope, draft.destination_url)
        ExecutionService(db, fresh_days=settings.DOMAIN_VERIFICATION_FRESH_DAYS).ownership_deadline(project_id, scope)
        envelope, facts = audit_page(approvals.latest_audit_page(project_id, task.url), project_id=project_id, url=task.url)
        ref = EvidenceRef(evidence_id=envelope["evidence_id"], sha256=envelope["content_hash"])
        return task.url, ref, list(facts.h1)

    try:
        context = authorize()
        url, ref, headings = context
        key = settings.BLOCK_PROPOSAL_KEY
        if min(len(key), len(settings.INTERNAL_API_KEY)) < 32 or key == settings.INTERNAL_API_KEY:
            raise ApprovalError("block_producer_unconfigured", 503)
        latest = approvals.latest_version(project_id, url, draft.field)
        previous = RecommendationVersion.model_validate(latest["payload"]) if latest else None
        db.rollback()  # Never hold task or authorization locks while calling another service.
        inspection = BlockInspection(**draft.model_dump(), project_id=project_id, target_url=url)
        data = await _post(settings.CLIENT_GATEWAY_URL.rstrip("/") + "/internal/wordpress/block-preview",
                           {"X-Internal-API-Key": settings.INTERNAL_API_KEY}, inspection.model_dump())
        before = data.pop("before")
        if (link and before is not None) or (not link and (not isinstance(before, str) or headings != [before])):
            raise ApprovalError("wordpress_audit_mismatch")
        preview = BlockPreview(destination_id=draft.destination_id, **data)
        after = canonical_json({"anchor": draft.text, "position": "body", "target_url": draft.destination_url}) if link else draft.text
        spec = ChangeSpec("body.internal_link:1" if link else "body.h1", ChangeMode.SET, before, after,
                          provider="editor", model="manual_input")
        version = build_version(project_id=project_id, task_id=task_id, target_url=url,
            entity=ExternalEntity(kind=draft.entity_kind, id=str(draft.entity_id)), evidence=[ref],
            operation=OperationType(draft.field), specs=[spec], now=datetime.now(timezone.utc),
            new_id=lambda: str(uuid4()), prompt_version=None, previous=previous, block_preview=preview)
        if authorize() != context:
            raise ApprovalError("wordpress_audit_mismatch")
        db.rollback()
        stored = RecommendationVersion.model_validate(await _post(
            settings.SEMANTIC_SERVICE_URL.rstrip("/") + "/internal/wordpress/proposals",
            {"X-Block-Proposal-Key": key}, version.model_dump(mode="json")))
        if stored.content_hash != version.content_hash or validate_version(stored):
            raise ApprovalError("wordpress_preview_invalid", 502)
        if authorize() != context:
            raise ApprovalError("wordpress_audit_mismatch")
        approval = approvals.prepare(stored, metadata={})
        return {"approval_id": str(approval.id), "recommendation_version_id": stored.version_id,
                "content_hash": stored.content_hash, "status": "pending"}
    except ApprovalError:
        db.rollback()
        raise
    except (ValueError, KeyError, TypeError):
        db.rollback()
        raise ApprovalError("wordpress_preview_invalid", 422) from None
