"""Actual installed ZIP: CMS field/rollback/public HTML, not browser approval E2E."""
from copy import deepcopy
from hashlib import sha256
from html import escape
import json
import time
from unittest.mock import patch
from uuid import uuid4

from services.client_api_gateway.public_verifier import PublicPageReader
from services.client_api_gateway.wordpress_v2 import WordPressV2, verify_signed
from services.semantic_service.proposals.model import ExternalEntity
from shared.hitl_execution import ExecutionError, ExecutionRequest, WordPressBinding, bind_proposal_hash, make_command
from shared.hitl_rollback import bind_rollback_hash, make_rollback_command
from shared.hitl_verification import json_value
from shared.netpolicy import NetPolicy, SafeHttpClient
from tests.fixtures.management_proposal import PROJECT_ID, TASK_ID, management_proposal_fixture
from tests.wordpress.native import NativeWordPress

META = {'title': '_seo_master_meta_title', 'description': '_seo_master_meta_description', 'jsonld': '_seo_master_schema_jsonld'}


async def run_heading_contract(wp: NativeWordPress, target: WordPressV2, backend, resolver) -> None:
    reader = PublicPageReader(http=SafeHttpClient(policy=NetPolicy(allow_private_hosts=frozenset({'wordpress.test'})),
                                                 resolver=resolver, network_backend=backend))
    theme = wp.php("echo get_stylesheet();")
    wp.php("switch_theme('twentytwentyfive');")
    ledger_count = "global $wpdb; echo (int)$wpdb->get_var('SELECT COUNT(*) FROM '.$wpdb->prefix.'seo_master_operations_v2');"
    original_operations = wp.php(ledger_count)
    heading = ('<!-- wp:heading {"level":1,"className":"seo-master-managed-h1"} -->\n'
               '<h1 class="wp-block-heading seo-master-managed-h1">Цена &amp; «качество»</h1>\n'
               '<!-- /wp:heading -->')
    content = '<!-- wp:paragraph --><p>Цена &amp; «качество»</p><!-- /wp:paragraph -->\n' + heading
    try:
        entity = int(wp.php("echo wp_insert_post(wp_slash(" + php_value({
            "post_type": "page", "post_status": "publish", "post_name": "managed-heading",
            "post_title": "Title from WordPress", "post_content": content,
        }) + "));"))
        url = wp.php(f"echo get_permalink({entity});")
        payload = {"project_id": PROJECT_ID, "site_id": wp.site_id, "entity_id": entity,
                   "target_url": url, "challenge": "a" * 64}
        route = "/seo-master/v2/target-bound/heading-snapshot"
        result = await target.call(route, payload)
        verify_signed(result, wp.receipt_secret)
        assert result["kind"] == "heading_snapshot_v1" and result["challenge"] == payload["challenge"]
        assert result["target_url"] == url and result["entity_id"] == entity
        assert result["heading"] == "Цена & «качество»"
        assert result["post_content_sha256"] == sha256(content.encode()).hexdigest()
        observed = await target.heading_snapshot(entity, url)
        assert observed.heading == result["heading"] and observed.post_content_sha256 == result["post_content_sha256"]
        public = await reader.check_managed_heading(url, observed.heading)
        assert public.facts is not None and observed.heading in public.facts.h1
        with patch.object(target, "call", return_value=result):
            try:
                await target.heading_snapshot(entity, url)
            except ExecutionError as exc:
                assert str(exc) == "cms_heading_snapshot_invalid"
            else:
                raise AssertionError("Replayed heading snapshot was accepted")

        async def forged(_route, fresh_request):
            return {**result, "challenge": fresh_request["challenge"], "heading": "Untrusted"}

        with patch.object(target, "call", side_effect=forged):
            try:
                await target.heading_snapshot(entity, url)
            except ExecutionError as exc:
                assert str(exc) == "cms_signature_invalid"
            else:
                raise AssertionError("Altered heading snapshot was accepted")
        original = await target.call("/seo-master/v2/snapshot", {
            "project_id": PROJECT_ID, "site_id": wp.site_id, "entity_id": entity,
        })
        assert set(original["snapshot"]["fields"]) == set(META)
        assert wp.php(f"echo get_post_field('post_content',{entity},'raw');") == content

        async def reject(data, error_code, request_route=route):
            try:
                await target.call(request_route, data)
            except ExecutionError as exc:
                assert str(exc).endswith(":" + error_code), str(exc)
            else:
                raise AssertionError("Unexpected heading snapshot")

        dry_run_route = "/seo-master/v2/target-bound/heading-dry-run"
        replacement = 'Новая цена & "детали"'
        before_hash = sha256(content.encode()).hexdigest()
        dry_run_payload = {**payload, "before_sha256": before_hash, "replacement": replacement}
        preview = await target.call(dry_run_route, dry_run_payload)
        verify_signed(preview, wp.receipt_secret)
        expected = content.removesuffix(heading) + heading.replace("Цена &amp; «качество»", escape(replacement, quote=False))
        after_hash = sha256(expected.encode()).hexdigest()
        assert preview["kind"] == "heading_dry_run_v1"
        assert preview["post_content_sha256"] == before_hash
        assert preview["expected_post_content_sha256"] == after_hash
        dry_run = await target.heading_dry_run(entity, url, observed, replacement)
        assert dry_run.before == observed
        assert dry_run.after.heading == replacement and dry_run.after.post_content_sha256 == after_hash
        no_op = await target.heading_dry_run(entity, url, observed, observed.heading)
        assert no_op.before == no_op.after == observed
        await reject({**dry_run_payload, "replacement": "<em>Разметка</em>"}, "invalid_schema", dry_run_route)
        await reject({**dry_run_payload, "replacement": "seo-master-managed-h1"}, "unsupported_managed_heading", dry_run_route)
        await reject({**dry_run_payload, "before_sha256": "0" * 64}, "precondition_conflict", dry_run_route)
        assert wp.php(f"echo get_post_field('post_content',{entity},'raw');") == content
        drifted = content.replace("<p>Цена &amp; «качество»</p>", "<p>Изменённый соседний блок</p>")
        wp.php(f"wp_update_post(wp_slash(['ID'=>{entity},'post_content'=>" + php_value(drifted) + "]));")
        current = await target.heading_snapshot(entity, url)
        assert current.heading == observed.heading and current.post_content_sha256 != before_hash
        await reject(dry_run_payload, "precondition_conflict", dry_run_route)
        assert wp.php(f"echo get_post_field('post_content',{entity},'raw');") == drifted

        await reject({**payload, "target_url": "http://wordpress.test/other/"}, "target_url_conflict")
        await reject({**payload, "project_id": str(uuid4())}, "scope_mismatch")
        await reject({**payload, "site_id": str(uuid4())}, "scope_mismatch")
        destination = int(wp.php("echo wp_insert_post(['post_type'=>'post','post_status'=>'publish',"
                                 "'post_name'=>'link-destination','post_title'=>'Destination']);"))
        destination_url = wp.php(f"echo get_permalink({destination});")
        link_route = "/seo-master/v2/target-bound/link-dry-run"
        link_payload = {**payload, "destination_id": destination, "destination_url": destination_url,
                        "anchor": "Цена & «качество»"}
        block = ('<!-- wp:paragraph {"className":"seo-master-managed-link"} -->\n'
                 '<p class="seo-master-managed-link">Цена &amp; «качество»</p>\n<!-- /wp:paragraph -->')
        source = content + "\n" + block
        wp.php(f"wp_update_post(wp_slash(['ID'=>{entity},'post_content'=>" + php_value(source) + "]));")
        link = await target.link_dry_run(entity, url, destination, destination_url, link_payload["anchor"])
        rendered = f'<a href="{destination_url}">Цена &amp; «качество»</a>'
        candidate = content + "\n" + block.replace("Цена &amp; «качество»", rendered)
        assert link.post_content_sha256 == sha256(source.encode()).hexdigest()
        assert link.expected_post_content_sha256 == sha256(candidate.encode()).hexdigest()
        assert wp.php(f"echo get_post_field('post_content',{entity},'raw');") == source
        await reject({**link_payload, "destination_id": entity}, "invalid_schema", link_route)
        await reject({**link_payload, "anchor": "Другой текст"}, "unsupported_managed_link", link_route)
        await reject({**link_payload, "destination_url": "https://other.invalid/"}, "target_url_conflict", link_route)
        wp.php(f"wp_update_post(['ID'=>{destination},'post_status'=>'draft']);")
        await reject(link_payload, "target_not_found", link_route)
        wp.php(f"wp_update_post(['ID'=>{destination},'post_status'=>'publish']);")
        replay = await target.call(link_route, link_payload)
        with patch.object(target, "call", return_value=replay):
            try:
                await target.link_dry_run(entity, url, destination, destination_url, link_payload["anchor"])
            except ExecutionError as exc:
                assert str(exc) == "cms_link_dry_run_invalid"
            else:
                raise AssertionError("Replayed link preview was accepted")
        # Install the independently calculated candidate as a fixture, not a Gateway write.
        original_page = await reader.read(url)
        assert original_page.facts is not None and destination_url not in original_page.facts.links
        for invalid_link in (candidate, source + "\n" + block, content):
            wp.php(f"wp_update_post(wp_slash(['ID'=>{entity},'post_content'=>" + php_value(invalid_link) + "]));")
            if invalid_link == candidate:
                page = await reader.read(url)
                assert page.facts is not None and page.facts.links.count(destination_url) == 1
            await reject(link_payload, "unsupported_managed_link", link_route)
        print("PASS signed internal link preview: exact candidate, unchanged source, replay and ambiguous target denials")
        for case, invalid in {
            "duplicate": heading + "\n" + heading,
            "nested": '<!-- wp:group --><div class="wp-block-group">' + heading + '</div><!-- /wp:group -->',
            "nested-inside-heading": heading.replace("Цена &amp; «качество»", "<!-- wp:paragraph --><p>Блок</p><!-- /wp:paragraph -->"),
            "formatting": heading.replace("Цена &amp; «качество»", "<em>Цена</em>"),
            "wrong-level": heading.replace('{"level":1,', '{"level":2,'),
            "missing-close": heading.removesuffix('<!-- /wp:heading -->'),
            "unmarked": '<h1>Unmanaged heading</h1>',
        }.items():
            # The editor repairs malformed blocks on save. Exercise the exact historical bytes.
            stored = wp.php("global $wpdb; $wpdb->update($wpdb->posts, ['post_content'=>" + php_value(invalid)
                            + f"], ['ID'=>{entity}]); echo hash('sha256', get_post_field('post_content',{entity},'raw'));")
            assert stored == sha256(invalid.encode()).hexdigest(), case
            try:
                await reject(payload, "unsupported_managed_heading")
            except AssertionError as exc:
                raise AssertionError(f"Managed heading denial failed for {case}") from exc
        wp.php(f"wp_update_post(wp_slash(['ID'=>{entity},'post_content'=>" + php_value(source) + "]));")
        # A separate request loads this fixture hook inside the WordPress process.
        wp.php("file_put_contents(WPMU_PLUGIN_DIR.'/fixture-heading-theme.php', "
               "'<?php add_filter(\"stylesheet\", static fn() => \"unknown-theme\");');")
        try:
            await reject(payload, "unsupported_managed_heading")
            await reject(link_payload, "unsupported_managed_link", link_route)
        finally:
            wp.php("unlink(WPMU_PLUGIN_DIR.'/fixture-heading-theme.php');")
        assert wp.php(ledger_count) == original_operations
    finally:
        wp.php("switch_theme(" + php_value(theme) + ");")
    print("PASS AR-12 signed H1 snapshot and dry-run: exact URL and replacement bytes, no-op, drift/shape/theme denials, no post or ledger write")


async def run_field_matrix(wp: NativeWordPress, target: WordPressV2, binding: WordPressBinding, backend, resolver) -> None:
    reader = PublicPageReader(http=SafeHttpClient(policy=NetPolicy(allow_private_hosts=frozenset({'wordpress.test'})),
                                                 resolver=resolver, network_backend=backend))
    cases = 0
    for kind in ('post', 'page'):
        for state in ('missing', 'empty', 'unicode'):
            slug = 'matrix-' + kind + '-' + state
            entity = int(wp.php("echo wp_insert_post(" + php_value({'post_type': kind, 'post_status': 'publish', 'post_name': slug,
                'post_title': 'Original heading', 'post_content': 'Original body'}) + ");"))
            if state != 'missing':
                values = {field: '' if state == 'empty' else ('До & " \\ Юникод' if field != 'jsonld' else '{"@context":"https://schema.org","@type":"WebPage","name":"До"}') for field in META}
                wp.php('$values=' + php_value(values) + '; foreach ($values as $field=>$value) { update_post_meta(' + str(entity) + ', ' + php_value(META) + '[$field], wp_slash($value)); }')
            # Ask WP for the authoritative permalink; no URL guess becomes proof.
            url = wp.php('echo get_permalink(' + str(entity) + ');')
            _, _, model = management_proposal_fixture(entity=ExternalEntity(kind=kind, id=str(entity)), target_url=url)
            version = model.model_dump(mode='json')
            before = await target.preflight(version)
            values = {'title': 'После & " Юникод', 'description': 'Описание & строка " Юникод',
                      'jsonld': '{"@context":"https://schema.org","@type":"WebPage","name":"После & строка"}'}
            initial_public = await reader.read(url)
            for mode in ('set', 'remove'):
                # Direct signed CMS contract: these fixture changes do not claim
                # Semantic generation or a browser/user approval workflow.
                changed = deepcopy(version)
                changed['changes'] = [{'cms_field': field, 'before_state': cell['state'],
                    'before': cell.get('value'), 'mode': mode, 'after': values[field]} for field, cell in before['fields'].items()]
                refs = ExecutionRequest(operation_id=str(uuid4()), task_id=TASK_ID, approval_id=str(uuid4()),
                    recommendation_version_id=model.version_id, content_hash=model.content_hash)
                command, after = make_command(changed, refs, binding, before)
                command.update(target_url=url, authorization_deadline=int(time.time()) + 60)
                bind_proposal_hash(command)
                record = {**refs.model_dump(), 'command': command, 'before': before, 'after': after}
                await target.dry_run(record)
                receipt = await target.apply(record)
                assert await target.status(record) == receipt
                assert await target.preflight(version) == after
                persisted = json.loads(wp.php('$out=[]; foreach (' + php_value(META) + ' as $field=>$key) { $out[$field]=get_post_meta(' + str(entity) + ', $key, false); } echo json_encode($out);'))
                assert persisted == {field: [values[field]] if mode == 'set' else [] for field in META}
                observed = await reader.read(url)
                assert observed.facts is not None
                if mode == 'set':
                    assert observed.facts.titles == (values['title'],)
                    assert observed.facts.descriptions == (values['description'],)
                    assert observed.facts.jsonld == (json_value(values['jsonld']),)
                else:
                    assert observed.facts.descriptions == () and observed.facts.jsonld == ()
                    assert values['title'] not in observed.facts.titles
                intent = {'project_id': PROJECT_ID, 'operation_id': str(uuid4()), 'task_id': TASK_ID,
                    'recommendation_version_id': model.version_id, 'approval_id': refs.approval_id,
                    'reason': 'Disposable native field restoration', 'expected_current': after, 'restore_before': before,
                    'original_binding': binding.model_dump(), 'original_operation_id': refs.operation_id,
                    'original_receipt_id': receipt['receipt_id'], 'original_request_hash': receipt['request_hash'],
                    'original_proposal_hash': receipt['proposal_hash']}
                rollback, restored = make_rollback_command(intent, binding, after)
                rollback.update(target_url=url, authorization_deadline=int(time.time()) + 60)
                bind_rollback_hash(rollback)
                reverse = {**intent, 'operation_type': 'rollback', 'command': rollback, 'before': after, 'after': restored}
                await target.dry_run(reverse)
                restored_receipt = await target.apply(reverse)
                assert await target.status(reverse) == restored_receipt
                assert await target.preflight(version) == before
                actual_public = await reader.read(url)
                assert actual_public.facts == initial_public.facts
                cases += 1
            untouched = json.loads(wp.php('$p=get_post(' + str(entity) + '); echo json_encode([$p->post_title,$p->post_content]);'))
            assert untouched == ['Original heading', 'Original body']
    print(f'PASS installed ZIP field matrix: {cases} post/page x missing/empty/Unicode x set/remove cases; title/description/JSON-LD exact SQL values, signed receipt/status, anonymous HTML, exact rollback; post_title/content unchanged. Core theme only, not Yoast/RankMath or browser E2E.')


def php_value(value) -> str:
    # A literal base64 string prevents PHP/shell interpolation of test text.
    import base64
    encoded = base64.b64encode(json.dumps(value, ensure_ascii=False).encode()).decode('ascii')
    return "json_decode(base64_decode('" + encoded + "'), true)"
