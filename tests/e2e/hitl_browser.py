"""Isolated Compose acceptance with Audit, Semantic, HITL and a signed WordPress connector."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from tests.wordpress.native import NativeWordPress


API_ENTRY = """
from dataclasses import replace
import uvicorn
from services.api_gateway.projects import network
network._POLICY = replace(network._POLICY, allow_private_hosts=frozenset({'wordpress.test'}))
uvicorn.run('services.api_gateway.main:app', host='0.0.0.0', port=8000)
"""

AUDIT_ENTRY = """
from dataclasses import replace
import uvicorn
from services.audit_service import netio
original = netio.build_policy
def fixture_policy(**kwargs):
    return replace(original(**kwargs), allow_private_hosts=frozenset({'wordpress.test'}))
netio.build_policy = fixture_policy
uvicorn.run('services.audit_service.main:app', host='0.0.0.0', port=8001)
"""

CLIENT_ENTRY = """
import asyncio
from pathlib import Path
from shared.netpolicy import NetPolicy, SafeHttpClient
from shared.cms_http import CMSHttpClient
import services.client_api_gateway.hitl_executor as executor
from services.client_api_gateway import public_verifier
original=executor.wordpress_target
def target(project_id,binding=None):
    return original(project_id,binding,http=CMSHttpClient(policy=NetPolicy(allow_private_hosts=frozenset({'wordpress.test'}))))
executor.wordpress_target=target
BaseReader=public_verifier.PublicPageReader
class HeldReader(BaseReader):
    async def read(self,url):
        while Path('/tmp/ar9-hold-public').exists():
            await asyncio.sleep(.1)
        return await super().read(url)
def reader():
    return HeldReader(http=SafeHttpClient(policy=NetPolicy(allow_private_hosts=frozenset({'wordpress.test'}))))
public_verifier.PublicPageReader=reader
def baseline_reader():
    return BaseReader(http=SafeHttpClient(policy=NetPolicy(allow_private_hosts=frozenset({'wordpress.test'}))))
executor.PublicPageReader=baseline_reader
import uvicorn
uvicorn.run('services.client_api_gateway.main:app',host='0.0.0.0',port=8005)
"""


def public_audit(wp: 'NativeWordPress', api: str) -> dict[str, str]:
    from tests.wordpress.app_http import request

    queued = request(api, 'POST', '/api/public/quick-audit', body={'url': 'http://wordpress.test/'})
    claim = queued['claim_token']
    assert claim and queued['audit_id'] == queued['uid']
    wp.private_values.append(claim)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status = request(api, 'GET', '/api/public/audit-status/' + queued['uid'])
        assert claim not in json.dumps(status)
        if status['status'] == 'completed':
            return {'sourceAuditId': queued['uid'], 'claimToken': claim}
        if status['status'] not in {'queued', 'running', 'pending'}:
            raise AssertionError('Public audit did not complete: ' + status['status'])
        time.sleep(1)
    raise TimeoutError('Public audit timed out')


def verify_domain(wp: 'NativeWordPress', api: str, token: str, project_id: str) -> None:
    from tests.wordpress.app_http import request

    path = f'/api/projects/{project_id}/verification'

    def issue() -> str:
        issued = request(api, 'POST', path + '/challenge', token=token, expected=201)
        assert issued['fileUrl'] == 'http://wordpress.test/seo-master-challenge.txt'
        body = issued['fileBody']
        assert isinstance(body, str) and body.startswith('seo-master-site-verification=')
        wp.private_values.append(body.split('=', 1)[1])
        return body

    old, current = issue(), issue()
    assert old != current
    filename = '/var/www/html/seo-master-challenge.txt'
    for body, expected in ((old, False), (current, True)):
        # Exclusive creation in the disposable site. Never use a server-supplied path.
        wp.run('exec', '-i', wp.wp, 'sh', '-ec', 'set -C; cat > "$1"', 'sh', filename, stdin=body)
        try:
            result = request(api, 'POST', path + '/check', token=token)
            assert result['verified'] is expected
            assert result['errorCode'] == (None if expected else 'token_mismatch')
        finally:
            wp.run('exec', wp.wp, 'unlink', filename)
        if not expected:
            time.sleep(6)  # Respect the gateway's five-second verification cooldown.
    print('PASS AC-03: previous challenge rejected, real WordPress HTTP challenge verified.')


def full_audit(api: str, token: str, project_id: str, url: str) -> str:
    from tests.wordpress.app_http import request

    queued = request(api, 'POST', '/api/audit/full', token=token,
                     body={'projectId': project_id, 'url': url, 'maxPages': 1, 'maxDepth': 0})
    audit_id = queued['audit_id']
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        result = request(api, 'GET', '/api/audit/status/' + audit_id, token=token)
        assert result['project_id'] == project_id and result['mode'] == 'full'
        if result['status'] == 'completed':
            return audit_id
        if result['status'] not in {'queued', 'running', 'pending'}:
            raise AssertionError('Full audit did not complete: ' + result['status'])
        time.sleep(1)
    raise TimeoutError('Full audit did not finish in the isolated stack')


def check_report(reporting: str, api: str, token: str, project_id: str, entry: dict[str, str]) -> None:
    from datetime import datetime, timedelta, timezone
    import httpx
    from tests.wordpress.app_http import request

    # Reporting accepts only closed weeks. Use its explicit as_of input, without
    # changing any persisted operation time or asking a live source for future data.
    proposed = datetime.fromisoformat(entry['proposed_at']).astimezone(timezone.utc).date()
    monday = proposed + timedelta(days=7 - proposed.weekday())
    snapshot = {'snapshot_id': entry['operation_id'], 'source': 'management',
                'captured_at': datetime.now(timezone.utc).isoformat()}
    result = request(reporting, 'POST', '/reporting/reports', body={
        'project_id': project_id, 'root_url': 'http://wordpress.test/', 'report_type': 'weekly',
        'as_of': monday.isoformat(), 'include_sources': [],
        'inputs': {'journal': [entry], 'snapshots': {'ledger': snapshot}}})
    path = f"/api/projects/{project_id}/reports/{result['report_id']}"
    manifest = request(api, 'GET', path + '/manifest', token=token)
    assert manifest.pop('verification')['reproducible'] is True
    assert manifest == result['manifest'] and manifest['project_id'] == project_id
    rows = request(api, 'GET', path + '/rows?slice=journal', token=token)
    assert rows['row_count'] == 1
    row = dict(zip(rows['columns'], rows['rows'][0], strict=True))
    for key in ('operation_id', 'task_id', 'recommendation_version_id', 'approval_id', 'state', 'receipt_ref'):
        assert row[key] == entry[key]
    with httpx.Client(timeout=30, trust_env=False, headers={'Authorization': 'Bearer ' + token}) as client:
        for name in ('report', 'journal'):
            response = client.get(api + path + '/csv', params={'slice': name})
            assert response.status_code == 200
            expected = next(f for f in manifest['files'] if f['name'] == name + '.csv')
            assert sha256(response.content).hexdigest() == expected['sha256']
    print('PASS AC-11: weekly report from operation snapshot, manifest, authenticated rows and CSV hashes.')


def run(root: Path, directory: Path, wp: 'NativeWordPress') -> None:
    from uuid import UUID, uuid4
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from services.management_service.proposal_handoff import audit_proposal_request, proposal_result
    from services.management_service.approval_service import ApprovalService
    from services.management_service.migrations.runner import migrate
    from services.management_service.models import Task, TaskStatus, TaskType
    from services.semantic_service.proposals.model import ExternalEntity
    from tests.e2e.compose_stand import ComposeContainers
    from tests.e2e.image_credentials import check_saved_image
    from tests.wordpress.app_http import AppStand, request, roles
    from tests.wordpress.field_matrix import php_value
    containers = ComposeContainers(directory, wp.owner, wp.network, wp.run)
    wp.container_launcher = containers.launch
    print('Compose fixture owner: ' + wp.owner)
    browser_network = wp.owner + '-browser-net'
    wp.run('network', 'create', '--internal', '--label', 'seo.test.owner=' + wp.owner, browser_network)
    wp.resources.append(('network', browser_network))
    with wp:
        os.environ['TEST_PG_ADMIN_URL'] = wp.start_postgres()
        from tests.integration.test_migrations_postgres import TempDatabase
        stand = AppStand(wp)
        stand.build()
        stand.infrastructure()
        for service, dockerfile in (('audit', 'services/audit_service/Dockerfile'),
                                    ('reporting', 'services/reporting_service/Dockerfile'),
                                    ('semantic', 'services/semantic_service/Dockerfile'),
                                    ('frontend', 'docker/frontend.Dockerfile'), ('browser', 'tests/e2e/Dockerfile.browser')):
            image = wp.owner + '-' + service + ':test'
            print('Building fixture image: ' + service)
            wp.resources.append(('image', image))
            wp.run('build', '--file', str(root / dockerfile), '--tag', image,
                '--label', 'seo.test.owner=' + wp.owner, str(root), timeout=900)
            stand.images[service] = image
        with TempDatabase() as database:
            database.alembic('upgrade', 'head')
            with database.engine.connect() as connection:
                migrate(connection, expected_role=database.engine.url.username or '')
            credentials = roles(database, wp, full_stack=True)
            try:
                api = stand.start('api', credentials['api'][2], api_entry=API_ENTRY)
                stand.start('management', credentials['management'][2])
                stand.start('audit', credentials['audit'][2], audit_entry=AUDIT_ENTRY)
                claim = public_audit(wp, api)
                password = secrets.token_urlsafe(24) + 'aA9!'
                wp.private_values.append(password)
                email = 'browser@example.com'
                user = request(api, 'POST', '/api/auth/register', body={'email': email, 'password': password})
                token = user['token']
                wp.private_values.extend([token, user['refreshToken']])
                body = {'name': 'Browser fixture', 'url': 'http://wordpress.test/', **claim}
                project = request(api, 'POST', '/api/projects', token=token, body=body, expected=201)
                assert project['claim']['status'] == 'claimed'
                replay = request(api, 'POST', '/api/projects', token=token, body=body)
                assert replay['id'] == project['id'] and replay['claim']['status'] == 'rejected'
                project_id, task_id = project['id'], str(uuid4())
                request(api, 'POST', '/api/audit/full', token=token, body={'projectId': project_id}, expected=403)
                print('PASS AC-01/03: public audit claimed once, full audit denied until domain verification.')
                verify_domain(wp, api, token, project_id)
                semantic = stand.start('semantic', credentials['semantic'][2])
                wp.php('update_option("seo_master_project_id",' + json.dumps(project_id) + ');')
                entity = int(wp.php("$id=wp_insert_post(['post_type'=>'post','post_status'=>'publish','post_name'=>'browser-approval','post_title'=>'Мастерская зимней обуви']); update_post_meta($id,'_seo_master_meta_title','Мастерская обуви'); echo $id;"))
                url = wp.php('echo get_permalink(' + str(entity) + ');')
                audit_id = full_audit(api, token, project_id, url)
                engine = create_engine(credentials['management'][1], isolation_level='READ COMMITTED', hide_parameters=True)
                with Session(engine) as session:
                    crawl = ApprovalService(session).latest_audit_page(project_id, url)
                    assert crawl['audit_id'] == audit_id
                    session.add(Task(id=UUID(task_id), project_id=UUID(project_id), task_type=TaskType.UPDATE_META,
                        status=TaskStatus.PENDING, url=url))
                    session.commit()
                proposal = audit_proposal_request(crawl, project_id=project_id, task_id=task_id, url=url,
                                                  operation='title')
                proposal.entity = ExternalEntity(kind='post', id=str(entity))
                generated = request(semantic, 'POST', '/semantic/proposals', body=proposal.model_dump(mode='json'))
                version = proposal_result(generated, proposal).version
                assert version and version.changes[0].after == 'Мастерская зимней обуви'
                with Session(engine) as session:
                    approval_id = str(ApprovalService(session).prepare(version, metadata={}).id)
                engine.dispose()
                print('PASS AC-04/07: full crawl, persisted evidence, Semantic proposal and pending approval.')
                stand.start('client', credentials['client'][2], project_id=project_id, client_entry=CLIENT_ENTRY)
                client_name = wp.owner + '-client'
                wp.run('exec', client_name, 'python', '-c', "from pathlib import Path; Path('/tmp/ar9-hold-public').touch()")
                frontend_name = wp.owner + '-frontend'
                wp.run('run', '-d', '--name', frontend_name, '--network', wp.network, '--network-alias', 'frontend',
                    '--label', 'seo.test.owner=' + wp.owner, '--read-only', '--cap-drop', 'ALL',
                    '--security-opt', 'no-new-privileges', '--tmpfs', '/tmp:rw,nosuid,nodev',
                    '--tmpfs', '/var/cache/nginx:rw,nosuid,nodev,uid=101,gid=101', stand.images['frontend'])
                wp.resources.append(('container', frontend_name))
                frontend_info = json.loads(wp.run('inspect', frontend_name))[0]
                assert frontend_info['HostConfig']['ReadonlyRootfs'] is True
                assert set(frontend_info['NetworkSettings']['Networks']) == {browser_network}
                assert wp.run('exec', frontend_name, 'id', '-u').strip() == '101'
                frontend_deadline = time.monotonic() + 30
                while time.monotonic() < frontend_deadline:
                    try:
                        healthy = json.loads(wp.run('exec', frontend_name, 'wget', '-qO-', 'http://127.0.0.1:8080/health', timeout=2))
                        assert healthy['status'] == 'ok'
                        break
                    except (RuntimeError, AssertionError, json.JSONDecodeError):
                        time.sleep(.2)
                else:
                    raise AssertionError('built frontend readiness timed out')
                browser_name = wp.owner + '-browser'
                fixture = {'email': email, 'password': password, 'task_id': task_id, 'approval_id': approval_id,
                    'version_id': version.version_id, 'content_hash': version.content_hash,
                    'before_title': version.changes[0].before, 'after_title': version.changes[0].after}
                wp.run('run', '-d', '--name', browser_name, '--network', wp.network,
                    '--label', 'seo.test.owner=' + wp.owner, '--read-only', '--cap-drop', 'ALL',
                    '--security-opt', 'no-new-privileges', '--tmpfs', '/tmp:rw,nosuid,nodev',
                    '-e', 'HOME=/tmp/browser-home', '-e', 'BROWSER_FIXTURE_JSON=' + json.dumps(fixture), stand.images['browser'])
                wp.resources.append(('container', browser_name))
                browser_info = json.loads(wp.run('inspect', browser_name))[0]
                assert browser_info['HostConfig']['ReadonlyRootfs'] is True
                assert browser_info['HostConfig']['NetworkMode'] == 'container:' + frontend_info['Id']
                assert wp.run('exec', browser_name, 'id', '-u').strip() == '10001'

                def phase(expected: str) -> dict[str, Any]:
                    deadline = time.monotonic() + 180
                    while time.monotonic() < deadline:
                        try:
                            marker = json.loads(wp.run('exec', browser_name, 'cat', '/tmp/phase.json'))
                            if marker['phase'] == expected:
                                print('Browser checkpoint: ' + expected)
                                return marker
                        except (RuntimeError, json.JSONDecodeError):
                            pass
                        if wp.run('inspect', '--format', '{{.State.Running}}', browser_name).strip() != 'true':
                            logs = wp.run('logs', browser_name)
                            for secret in wp.private_values:
                                logs = logs.replace(secret, '[fixture-secret]')
                            raise AssertionError('browser exited before ' + expected + ': ' + logs[-1500:])
                        time.sleep(.2)
                    raise AssertionError('browser checkpoint timed out: ' + expected)

                def resume(name: str) -> None:
                    wp.run('exec', browser_name, 'python', '-c', "from pathlib import Path; Path('/tmp/continue').write_text(" + repr(name) + ')')

                def title() -> str:
                    return wp.php('echo get_post_meta(' + str(entity) + ", '_seo_master_meta_title', true);")

                def ledger_count() -> int:
                    return int(wp.php("global $wpdb; echo $wpdb->get_var($wpdb->prepare(\"SELECT COUNT(*) FROM %i WHERE JSON_UNQUOTE(JSON_EXTRACT(receipt, '$.entity_id'))=%d AND JSON_UNQUOTE(JSON_EXTRACT(receipt, '$.kind'))=%s\", $wpdb->prefix.'seo_master_operations_v2', " + str(entity) + ", 'receipt'));"))

                phase('viewed')
                assert title() == 'Мастерская обуви' and ledger_count() == 0
                resume('viewed')
                phase('priority_changed')
                assert title() == 'Мастерская обуви' and ledger_count() == 0
                assert database.scalar("SELECT metadata->'priority'->>'revision' FROM public.tasks WHERE id=:id", id=task_id) == '3'
                assert database.scalar("SELECT count(*) FROM public.management_changelog WHERE source='priority_v1' AND task_id=:id", id=task_id) == 3
                assert database.scalar("SELECT status::text FROM public.hitl_approvals WHERE task_id=:id", id=task_id) == 'PENDING'
                print('PASS priority: browser estimate, zero override, journal, clear; no approval or CMS mutation')
                resume('priority_changed')
                phase('approved')
                assert title() == 'Мастерская обуви' and ledger_count() == 0
                resume('approved')
                lost = phase('response_lost')
                operation_id = lost['writes'][1]['body']['operation_id']
                assert title() == 'Мастерская зимней обуви' and ledger_count() == 1
                resume('response_lost')
                phase('receipt_checked')
                assert database.scalar("SELECT metadata->>'state' FROM public.management_changelog WHERE id=:id", id=operation_id) in {'applied_unverified', 'verifying'}
                wp.run('exec', client_name, 'python', '-c', "from pathlib import Path; Path('/tmp/ar9-hold-public').unlink()")
                resume('receipt_checked')
                phase('verified')
                assert database.scalar("SELECT metadata->>'state' FROM public.management_changelog WHERE id=:id", id=operation_id) == 'verified'
                assert ledger_count() == 1
                original = request(api, 'GET', f'/api/hitl/tasks/{task_id}/executions/{operation_id}', token=token)
                record = original['record']
                retry_source = """
import asyncio,json,os
from copy import deepcopy
from shared.cms_http import CMSHttpClient
from shared.netpolicy import NetPolicy
from shared.hitl_execution import WordPressBinding,ExecutionError,bind_proposal_hash
from services.client_api_gateway.wordpress_v2 import WordPressV2
record=json.loads(RECORD_LITERAL)
receipt=json.loads(RECEIPT_LITERAL)
binding=WordPressBinding(base_url='http://wordpress.test',site_id=SITE_LITERAL,key_id='fixture')
target=WordPressV2(PROJECT_LITERAL,binding,os.environ['SEO_MASTER_HMAC_SECRET'],os.environ['SEO_MASTER_RECEIPT_SECRET'],http=CMSHttpClient(policy=NetPolicy(allow_private_hosts=frozenset({'wordpress.test'}))))
async def check():
    for _ in range(10):
        assert await target.apply(record)==receipt
    results=await asyncio.gather(*(target.apply(record) for _ in range(10)),return_exceptions=True)
    reconciled=0
    for value in results:
        if isinstance(value,ExecutionError) and str(value)=='cms_request_rejected:503:storage_failure':
            # A transient SQL deadlock is an unknown result, never a success or
            # permission to resend apply. All writes have finished before reads.
            reconciled+=1
            value=await target.status(record)
        elif isinstance(value,BaseException):
            raise value
        assert value==receipt
    assert await target.preflight(record['version'])==record['after']
    changed=deepcopy(record)
    changed['command']['changes'][0]['value']='Different request under the same operation ID'
    bind_proposal_hash(changed['command'])
    try:
        await target.apply(changed)
    except ExecutionError as error:
        assert 'cms_request_rejected:409:idempotency_conflict' in str(error)
    else:
        raise AssertionError('same-id different request was accepted')
    print('PASS CMS retries: sequential apply receipts=10; concurrent apply receipts='+str(10-reconciled)+'; signed status receipts='+str(reconciled)+'; full managed snapshot unchanged')
asyncio.run(check())
print('PASS CMS: one logical mutation; exact receipt; same ID different hash409')
"""
                for key, value in {'RECORD_LITERAL': repr(json.dumps(record)), 'RECEIPT_LITERAL': repr(json.dumps(original['receipt'])),
                    'SITE_LITERAL': repr(wp.site_id), 'PROJECT_LITERAL': repr(project_id)}.items():
                    retry_source = retry_source.replace(key, value)
                print(wp.run('exec', '-i', client_name, 'python', '-B', stdin=retry_source), end='')
                assert ledger_count() == 1
                wp.php('update_post_meta(' + str(entity) + ", '_seo_master_meta_title', 'Manual drift');")
                resume('verified')
                phase('drift_denied')
                assert title() == 'Manual drift' and ledger_count() == 1
                resume('drift_denied')
                phase('rollback_cancelled')
                wp.php('update_post_meta(' + str(entity) + ", '_seo_master_meta_title', 'Мастерская зимней обуви');")
                resume('rollback_cancelled')
                done = phase('done')
                assert title() == 'Мастерская обуви' and ledger_count() == 2
                assert sum(write['path'].endswith('/apply') for write in done['writes']) == 1
                assert database.scalar("SELECT metadata->>'state' FROM public.management_changelog WHERE id=:id", id=operation_id) == 'rolled_back'
                rollback_id = [write['body']['operation_id'] for write in done['writes'] if write['path'].endswith('/rollback')][-1]
                restored = request(api, 'GET', f'/api/hitl/tasks/{task_id}/executions/{rollback_id}', token=token)
                assert restored['state'] == 'rollback_verified'
                assert restored['record']['original_operation_id'] == operation_id
                assert restored['receipt']['original_receipt_id'] == original['receipt']['receipt_id']
                assert restored['receipt']['after_digest'] == original['receipt']['before_digest']
                assert restored['verification']['last_result']['observation']['status'] == 200
                network = json.loads(wp.run('network', 'inspect', browser_network))[0]
                assert network['Internal'] is True
                resume('done')
                assert wp.run('wait', browser_name).strip() == '0'
                print('PASS AR-9 browser slice: real Compose/frontend/apps/signed WordPress; no mutation on view/approval; exact references; lost response without second apply; independent verified; manual drift denial; explicit rollback_verified.')
                reporting = stand.start('reporting', credentials['reporting'][2])
                operation = request(api, 'GET', f'/api/hitl/tasks/{task_id}/executions/{operation_id}', token=token)
                assert operation['state'] == 'rolled_back'
                check_report(reporting, api, token, project_id, {
                    'operation_id': operation_id, 'task_id': task_id, 'approval_id': approval_id,
                    'recommendation_version_id': version.version_id, 'proposed_at': version.created_at,
                    'state': operation['state'], 'receipt_ref': original['receipt']['receipt_id'], 'target': url})
                wp.php("switch_theme('twentytwentyfive');")
                destination = int(wp.php("echo wp_insert_post(['post_type'=>'post','post_status'=>'publish',"
                                         "'post_name'=>'browser-boots','post_title'=>'Зимние ботинки']);"))
                href = wp.php(f"echo get_permalink({destination});")
                for field in ('h1', 'internal_link'):
                    if field == 'h1':
                        source = ('<!-- wp:heading {"level":1,"className":"seo-master-managed-h1"} -->\n'
                                  '<h1 class="wp-block-heading seo-master-managed-h1">Мастерская обуви</h1>\n<!-- /wp:heading -->')
                        # The default single-post template adds a second H1. Use the
                        # stock page template that delegates the heading to content.
                        entity = int(wp.php("$id=wp_insert_post(['post_type'=>'page','post_status'=>'publish',"
                                            "'post_name'=>'browser-heading','post_title'=>'Мастерская']);"
                                            "update_post_meta($id,'_wp_page_template','page-no-title'); echo $id;"))
                        url = wp.php(f"echo get_permalink({entity});")
                        draft = {'entity_kind': 'page', 'entity_id': entity, 'field': field, 'text': 'Мастерская зимней обуви'}
                        task_type = TaskType.UPDATE_CONTENT
                    else:
                        source = ('<!-- wp:paragraph {"className":"seo-master-managed-link"} -->\n'
                                  '<p class="seo-master-managed-link">Зимние ботинки</p>\n<!-- /wp:paragraph -->')
                        entity = int(wp.php("echo wp_insert_post(['post_type'=>'page','post_status'=>'publish',"
                                            "'post_name'=>'browser-catalog','post_title'=>'Каталог']);"))
                        url = wp.php(f"echo get_permalink({entity});")
                        draft = {'entity_kind': 'page', 'entity_id': entity, 'field': field, 'text': 'Зимние ботинки',
                                 'destination_id': destination, 'destination_url': href}
                        task_type = TaskType.ADD_INTERNAL_LINKS
                    wp.php(f"wp_update_post(wp_slash(['ID'=>{entity},'post_content'=>" + php_value(source) + "]));")
                    full_audit(api, token, project_id, url)
                    count_before = ledger_count()
                    block_id = str(uuid4())
                    with Session(engine) as session:
                        session.add(Task(id=UUID(block_id), project_id=UUID(project_id), task_type=task_type,
                                         status=TaskStatus.PENDING, url=url))
                        session.commit()
                    path = f'/api/projects/{project_id}/tasks/{block_id}/wordpress-preview'
                    pending = request(api, 'POST', path, token=token, body=draft)
                    assert pending.pop('status') == 'pending' and ledger_count() == count_before
                    request(api, 'POST', path, token=token, body=draft, expected=409)
                    task_path = '/api/hitl/tasks/' + block_id
                    preview = request(api, 'GET', task_path, token=token)['diff_data']['recommendation_version']
                    assert preview['version_id'] == pending['recommendation_version_id']
                    assert preview['content_hash'] == pending['content_hash']
                    after = preview['changes'][0]['after']
                    if field == 'h1':
                        assert after == draft['text']
                    else:
                        assert json.loads(after) == {'anchor': draft['text'], 'position': 'body', 'target_url': href}
                    request(api, 'POST', task_path + '/approve', token=token, body=pending)
                    assert ledger_count() == count_before
                    apply_id, undo_id = str(uuid4()), str(uuid4())
                    request(api, 'POST', task_path + '/apply', token=token,
                            body={**pending, 'task_id': block_id, 'operation_id': apply_id})

                    def wait_verified(identifier: str, expected: str) -> None:
                        for _ in range(90):
                            state = request(api, 'GET', task_path + '/executions/' + identifier, token=token)['state']
                            if state == expected:
                                return
                            time.sleep(1)
                        raise AssertionError(f'Expected {expected}, observed {state}')

                    wait_verified(apply_id, 'verified')
                    request(api, 'POST', task_path + '/executions/' + apply_id + '/rollback', token=token,
                            body={'operation_id': undo_id, 'reason': 'Restore test block'})
                    wait_verified(undo_id, 'rollback_verified')
                    assert ledger_count() == count_before + 2
                    assert wp.php(f"echo get_post_field('post_content',{entity},'raw');") == source
                    print(f'PASS AR-12 HTTP: scoped {field} preview via API, Management, Client and Semantic, separate approval, verified and rollback_verified.')
                # Check both stdout and stderr. Never include a matched credential or a log excerpt in diagnostics.
                for container in [*stand.apps, frontend_name, browser_name, wp.wp]:
                    output = wp.run('logs', container)
                    if any(value and value in output for value in wp.private_values):
                        raise AssertionError(f'Fixture credential in log of {container}')
                scanned = {}
                for service, image in stand.images.items():
                    history = wp.run('image', 'history', '--no-trunc', '--format', '{{.CreatedBy}}', image)
                    if not history.strip() or any(value and value in history for value in wp.private_values):
                        raise AssertionError(f'Invalid or unsafe build history for {service}')
                    if service != 'browser':
                        with tempfile.TemporaryDirectory(dir=directory) as export:
                            archive = Path(export) / 'image.tar'
                            wp.run('image', 'save', '--output', str(archive), image, timeout=300)
                            layers, config_digest = check_saved_image(archive, wp.private_values)
                            scanned[service] = {'config_digest': config_digest, 'layers': layers}
                            print(f'PASS AR-18 {service}: image config and {layers} layers checked.')
                if set(scanned) != {'api', 'management', 'client', 'semantic', 'audit', 'reporting', 'frontend'}:
                    raise AssertionError('Incomplete application image scan')
                print('E2E_ARTIFACTS ' + json.dumps({
                    'schema': 'e2e-artifacts/v1',
                    'plugin_source_commit': wp.source_commit,
                    'plugin_zip_sha256': sha256(wp.release_package).hexdigest(),
                    'images': scanned,
                }, sort_keys=True))
                print('PASS AR-18: no literal fixture credentials in application, browser or WordPress logs or build history.')
            finally:
                stand.stop_apps()
                for role, _local, _inside in credentials.values():
                    database.run(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--docker-context', default='desktop-linux')
    parser.add_argument('--plugin-revision', default='HEAD')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    from scripts.backend import build_test_environment
    from scripts.project import require_local_docker
    from tests.e2e.sentinel import independent_workload
    from tests.wordpress.native import NativeWordPress, POSTGRES
    from uuid import uuid4
    require_local_docker(args.docker_context)
    previous, previous_directory = dict(os.environ), Path.cwd()
    with tempfile.TemporaryDirectory(prefix='seo-browser-') as directory:
        workspace = Path(directory)
        # Tool OS/Docker context is captured before switching application imports
        # to the private HOME/profile. No application configuration is inherited.
        wp = NativeWordPress(root, project_id=str(uuid4()), site_id=str(uuid4()),
            context=args.docker_context, revision=args.plugin_revision)
        clean = build_test_environment(root, workspace)
        os.environ.clear()
        os.environ.update(clean)
        os.environ['NETPOLICY_PROFILE'] = 'test'
        os.chdir(workspace)
        try:
            with independent_workload(wp.run, POSTGRES):
                run(root, workspace, wp)
        finally:
            os.chdir(previous_directory)
            os.environ.clear()
            os.environ.update(previous)


if __name__ == '__main__':
    main()
