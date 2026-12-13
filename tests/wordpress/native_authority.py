"""Native AR-4 integration: migrated PostgreSQL authority → Gateway → real WordPress.

Identity/session HTTP and UI are tested separately; this is not staging/browser E2E.
"""
from datetime import datetime, timedelta, timezone
import os
import time
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from database.models import DomainAuthorization, Project, User, Workspace, WorkspaceMember
from services.audit_service.db.models import CrawlResult
from services.client_api_gateway.hitl_executor import HITLExecutor
from services.management_service.approval_policy import ApprovalError, DecisionRequest, UserActor
from services.management_service.approval_service import ApprovalService
from services.management_service.execution_service import ExecutionService
from services.management_service.execution_preparation import ExecutionPreparation
from services.management_service.execution_verification import ExecutionVerification
from services.client_api_gateway.public_verifier import PublicVerifier
from services.management_service.migrations.runner import migrate
from services.management_service.models import Task, TaskStatus, TaskType
from services.management_service import block_proposals
from services.semantic_service.proposals.model import ExternalEntity, RecommendationVersion
from services.semantic_service.proposals.repository import row_from_version
from shared.hitl_execution import BlockDraft, BlockInspection, ExecutionError, ExecutionRequest, PreparationFailure, WordPressBinding
from shared.hitl_rollback import RollbackRequest, bind_rollback_hash, make_rollback_command
from shared.hitl_verification import PublicObservation, VerificationReport
from shared.page_evidence import seal_evidence
from tests.fixtures.management_proposal import PROJECT_ID, TASK_ID, management_proposal_fixture
from tests.wordpress.native import NativeWordPress


async def run_authority(wp: NativeWordPress, target_factory, public_reader) -> None:
    # The admin URL is created here; never use an inherited shared TEST_PG_ADMIN_URL.
    os.environ["TEST_PG_ADMIN_URL"] = wp.start_postgres()
    from tests.wordpress.field_matrix import php_value
    theme = wp.php("echo get_stylesheet();")
    await run_approved_field(wp, target_factory, public_reader, "title")
    try:
        wp.php("switch_theme('twentytwentyfive');")
        for field in ("h1", "internal_link"):
            await run_approved_field(wp, target_factory, public_reader, field)
    finally:
        wp.php("switch_theme(" + php_value(theme) + ");")


async def run_approved_field(wp: NativeWordPress, target_factory, public_reader, field: str) -> None:
    from tests.wordpress.field_matrix import php_value
    from tests.integration.test_migrations_postgres import TempDatabase
    now = datetime.now(timezone.utc)
    actor_id, workspace_id = str(uuid4()), str(uuid4())
    entity_id = int(wp.php("$id=wp_insert_post(['post_type'=>'post','post_status'=>'publish','post_name'=>'approved-catalog','post_title'=>'Мастерская обуви','post_content'=>'Мастерская обуви. Изготавливаем зимнюю обувь и кожаные ботинки ручной работы.']); update_post_meta($id,'_seo_master_meta_title','Мастерская обуви'); echo $id;"))
    # A page has no adjacent-post navigation pointing to the new destination.
    kind = "page" if field == "internal_link" else "post"
    if field != "title":
        wp.php(f"wp_update_post(['ID'=>{entity_id},'post_type'=>'{kind}','post_name'=>'approved-{field}']);")
    url = wp.php(f"echo get_permalink({entity_id});")
    request, _, _ = management_proposal_fixture(target_url=url)
    evidence = seal_evidence({"schema_version": "page_evidence_v1", "audit_id": "native-audit", "project_id": PROJECT_ID,
        "url": url, "final_url": url, "status_code": 200, "facts": request["facts"], "jsonld_blocks": 0})
    _, _, version = management_proposal_fixture(target_url=url, entity=ExternalEntity(kind=kind, id=str(entity_id)),
        evidence_override=[{"evidence_id": evidence["evidence_id"], "sha256": evidence["content_hash"]}])
    task_type = TaskType.UPDATE_META
    expected = "Мастерская зимней обуви"
    original = "Мастерская обуви"
    if field != "title":
        target = target_factory(PROJECT_ID)
        prefix = '<!-- wp:paragraph --><p>Мастерская обуви</p><!-- /wp:paragraph -->\n'
        destination = None
        if field == "h1":
            task_type = TaskType.UPDATE_CONTENT
            original = prefix + ('<!-- wp:heading {"level":1,"className":"seo-master-managed-h1"} -->\n'
                '<h1 class="wp-block-heading seo-master-managed-h1">Мастерская обуви</h1>\n<!-- /wp:heading -->')
            expected = original.replace("Мастерская обуви</h1>", "Мастерская зимней обуви</h1>")
            draft = BlockDraft(field=field, entity_id=entity_id, entity_kind=kind, text="Мастерская зимней обуви")
        else:
            task_type = TaskType.ADD_INTERNAL_LINKS
            destination = int(wp.php("echo wp_insert_post(['post_type'=>'post','post_status'=>'publish',"
                "'post_name'=>'approved-boots','post_title'=>'Зимние ботинки']);"))
            href = wp.php(f"echo get_permalink({destination});")
            original = prefix + ('<!-- wp:paragraph {"className":"seo-master-managed-link"} -->\n'
                '<p class="seo-master-managed-link">Зимние ботинки</p>\n<!-- /wp:paragraph -->')
            expected = original.replace("Зимние ботинки", f'<a href="{href}">Зимние ботинки</a>')
            draft = BlockDraft(field=field, entity_id=entity_id, entity_kind=kind, text="Зимние ботинки",
                               destination_id=destination, destination_url=href)
        wp.php(f"wp_update_post(wp_slash(['ID'=>{entity_id},'post_content'=>" + php_value(original) + "]));")
    with TempDatabase() as database:
        database.alembic("upgrade", "head")
        with database.engine.connect() as conn:
            migrate(conn, expected_role=database.engine.url.username or "")
        with Session(database.engine) as session:
            session.add(User(id=actor_id, email="native@example.test", hashed_password="fixture", is_active=True))
            session.add(Workspace(id=workspace_id, name="Native AR4", owner_id=actor_id, kind="personal"))
            session.flush()
            session.add(WorkspaceMember(workspace_id=workspace_id, user_id=actor_id, role="owner"))
            session.add(Project(id=PROJECT_ID, name="Native AR4", url="http://wordpress.test/", status="active",
                owner_id=actor_id, workspace_id=workspace_id, origin="http://wordpress.test", path_prefix="/"))
            session.flush()
            session.add(DomainAuthorization(id=str(uuid4()), project_id=PROJECT_ID, workspace_id=workspace_id, status="verified",
                scope_origin="http://wordpress.test", scope_path_prefix="/", challenge_hash="0" * 64, subject_user_id=actor_id,
                issued_at=now - timedelta(days=1), expires_at=now - timedelta(hours=23), verified_at=now))
            session.add(Task(id=UUID(TASK_ID), project_id=UUID(PROJECT_ID), task_type=task_type, status=TaskStatus.PENDING, url=url))
            if field == "title":
                session.add(row_from_version(version))
            session.add(CrawlResult(audit_id="native-audit", project_id=PROJECT_ID, root_url=url, mode="full", status="completed",
                created_at=now, updated_at=now, crawled_at=now, pages=[{"url": url, "page_evidence": evidence}]))
            session.commit()
            if field == "title":
                approval_id = str(ApprovalService(session).prepare(version, metadata={}).id)
            else:
                async def post(endpoint, headers, payload):
                    nonlocal version
                    assert not session.in_transaction()
                    if endpoint.endswith("/block-preview"):
                        assert set(headers) == {"X-Internal-API-Key"}
                        return await target.inspect_block(BlockInspection.model_validate(payload))
                    assert endpoint.endswith("/wordpress/proposals") and set(headers) == {"X-Block-Proposal-Key"}
                    version = RecommendationVersion.model_validate(payload)
                    with Session(database.engine) as writer:
                        writer.add(row_from_version(version))
                        writer.commit()
                    return payload

                with patch.object(block_proposals, "_post", post), patch.object(
                        block_proposals.settings, "BLOCK_PROPOSAL_KEY", uuid4().hex):
                    pending = await block_proposals.prepare_block(session, UserActor(actor_id), PROJECT_ID, TASK_ID, draft)
                    assert pending["status"] == "pending" and pending["content_hash"] == version.content_hash
                    approval_id = pending["approval_id"]
                    try:
                        await block_proposals.prepare_block(session, UserActor(actor_id), PROJECT_ID, TASK_ID, draft)
                    except ApprovalError as exc:
                        assert exc.code == "task_preview_or_execution_immutable"
                    else:
                        raise AssertionError("existing review replaced")
        references = ExecutionRequest(operation_id=str(uuid4()), task_id=TASK_ID, approval_id=approval_id,
            recommendation_version_id=version.version_id, content_hash=version.content_hash)
        actor = UserActor(actor_id)
        async def authority(method, path, payload=None):
            with Session(database.engine) as session:
                service = ExecutionService(session)
                try:
                    if path == "/context":
                        return service.context(ExecutionRequest.model_validate(payload), actor)
                    if path == "/queue":
                        return service.queue(ExecutionRequest.model_validate(payload), actor)
                    if path == "/reserve":
                        return service.reserve(ExecutionRequest.model_validate({key: payload[key] for key in ExecutionRequest.model_fields}),
                            actor, WordPressBinding.model_validate(payload["binding"]), payload["before"], preparation_lease=payload["lease_id"],
                            public_baseline=PublicObservation.model_validate(payload["public_baseline"]) if payload.get("public_baseline") else None)
                    if path == "/verification/claim":
                        return ExecutionVerification(session).claim(payload["operation_id"])
                    if path.startswith("/verification/"):
                        return ExecutionVerification(session).report(path.split("/")[2], VerificationReport.model_validate(payload))
                    operation_id = path.split("/")[1]
                    if method == "GET":
                        return service.read(operation_id, actor)
                    if path.endswith("/rollback/queue"):
                        return service.queue_rollback(operation_id, RollbackRequest.model_validate(payload), actor)
                    if path.endswith("/begin"):
                        return service.begin(operation_id, actor, preparation_lease=payload["lease_id"])
                    if path.endswith("/preparation/claim"):
                        return ExecutionPreparation(session).claim(operation_id, actor)
                    if path.endswith("/preparation/ready"):
                        return ExecutionPreparation(session).ready(operation_id, payload["lease_id"])
                    if path.endswith("/preparation/fail"):
                        return ExecutionPreparation(session).fail(operation_id, PreparationFailure.model_validate(payload))
                    if path.endswith("/finish"):
                        return service.finish(operation_id, receipt=payload["receipt"])
                    raise AssertionError("unknown native authority call")
                except ApprovalError as error:
                    raise HTTPException(error.http_status, error.code) from error
        executor = HITLExecutor("Bearer fixture-session-tested-separately", authority=authority, target_factory=target_factory, public_reader=public_reader)
        def persisted():
            if field != "title":
                return wp.php(f"echo get_post_field('post_content',{entity_id},'raw');")
            return wp.php("echo get_post_meta(" + str(entity_id) + ", '_seo_master_meta_title', true);")
        try:
            await executor.execute(references)
        except HTTPException as error:
            assert error.status_code == 409
        else:
            raise AssertionError("unapproved operation reached CMS")
        assert persisted() == original
        with Session(database.engine) as session:
            decision = DecisionRequest(approval_id=approval_id, recommendation_version_id=version.version_id, content_hash=version.content_hash)
            ApprovalService(session).decide(TASK_ID, actor, decision, "approve")
        assert persisted() == original  # Approval alone has zero CMS effects.
        result = await executor.execute(references)
        assert result["state"] == "applied_unverified" and persisted() == expected, (field, result["state"], result.get("preparation"))
        assert await executor.execute(references) == result
        with database.engine.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM public.management_changelog WHERE source='hitl_executor_v1'")) == 1
            assert conn.scalar(text("SELECT metadata->'record'->>'actor_id' FROM public.management_changelog")) == actor_id
        verifier = PublicVerifier(authority=authority, reader=public_reader)
        verified = await verifier.once(references.operation_id)
        assert verified["state"] == "verified" and verified["verification"]["last_result"]["observation"]["status"] == 200, (field, verified["verification"]["last_result"])
        if field != "title":
            record = result["record"]
            receipt = await target.status(record)
            intent = {**references.model_dump(), "project_id": PROJECT_ID, "operation_id": str(uuid4()),
                "original_operation_id": references.operation_id, "original_binding": target.binding.model_dump(),
                "original_receipt_id": receipt["receipt_id"], "original_request_hash": receipt["request_hash"],
                "original_proposal_hash": receipt["proposal_hash"], "expected_current": record["after"],
                "restore_before": record["before"], "reason": "Check neighboring block drift"}
            command, restored = make_rollback_command(intent, target.binding, record["after"])
            command.update(target_url=url, authorization_deadline=int(time.time()) + 60)
            bind_rollback_hash(command)
            probe = {**intent, "operation_type": "rollback", "command": command, "before": record["after"], "after": restored}
            await target.dry_run(probe)
            drift = expected.replace("<p>Мастерская обуви", "<p>Ручная правка")
            assert drift != expected
            wp.php(f"wp_update_post(wp_slash(['ID'=>{entity_id},'post_content'=>" + php_value(drift) + "]));")
            try:
                await target.dry_run(probe)
            except ExecutionError as exc:
                assert "cms_request_rejected:409" in str(exc), str(exc)
            else:
                raise AssertionError("rollback accepted drift")
            assert persisted() == drift
            wp.php(f"wp_update_post(wp_slash(['ID'=>{entity_id},'post_content'=>" + php_value(expected) + "]));")
        rollback_request = RollbackRequest(operation_id=str(uuid4()), reason="Native acceptance: restore exact before")
        rolled_back = await executor.rollback(references.operation_id, rollback_request)
        assert rolled_back["state"] == "rollback_applied_unverified" and persisted() == original, (field, rolled_back["state"], rolled_back.get("preparation"))
        assert rolled_back["record"]["after"] == result["record"]["before"]
        assert (await verifier.once(rollback_request.operation_id))["state"] == "rollback_verified"
        assert (await executor.rollback(references.operation_id, rollback_request))["state"] == "rollback_verified"
        with Session(database.engine) as session:
            assert session.get(Task, UUID(TASK_ID)).status == TaskStatus.CANCELLED
        print(f"PASS native {field}: approval, exact apply, signed receipt, anonymous verified, exact rollback and rollback_verified.")
