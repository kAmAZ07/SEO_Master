"""Restore the synthetic HTTP fixture into its own networkless PostgreSQL."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import secrets
import time
from tempfile import TemporaryDirectory
from pathlib import Path

from cryptography.fernet import Fernet

from services.project_integrations.credentials_vault import CredentialsVault
from services.management_service.execution_service import CMS_WRITE_QUARANTINE_SCHEMA
from shared.hitl_execution import ExecutionError, validate_receipt
from shared.page_evidence import verify_evidence
from shared.recovery_archive import ArchiveError, open_archive, seal_archive
from shared.schema_state import CORE_HEAD, MANAGEMENT_HEAD
from tests.wordpress.native import POSTGRES, NativeWordPress


RESTORE_DB = 'restore_fixture'
CHECKED_TABLES = (
    'public.alembic_version', 'public.management_alembic_version', 'public.users',
    'audit_schema.workspaces', 'audit_schema.domain_authorizations',
    'audit_schema.projects', 'audit_schema.workspace_members', 'audit_schema.crawl_results',
    'audit_schema.project_integrations', 'semantic_schema.recommendation_versions',
    'public.tasks', 'public.hitl_approvals', 'public.hitl_history', 'public.management_changelog',
    'public.management_outbox', 'public.processed_events', 'reporting_schema.reports',
)


def start_restore_target(wp: NativeWordPress, target: str) -> None:
    password = secrets.token_hex(32)
    wp.private_values.append(password)
    try:
        wp.run('run', '-d', '--rm', '--name', target, '--network', 'none',
               '--label', 'seo.test.owner=' + wp.owner, '--tmpfs', '/var/lib/postgresql/data:rw,nosuid',
               '-e', 'POSTGRES_PASSWORD=' + password, '-e', 'POSTGRES_DB=' + RESTORE_DB, POSTGRES)
    except (RuntimeError, KeyboardInterrupt):
        # Docker may create the container before the client reports a failure.
        # Only remove the exact resource carrying this invocation's owner label.
        created = wp.run('container', 'ls', '-a', '--filter', 'name=^/' + target + '$',
                         '--filter', 'label=seo.test.owner=' + wp.owner, '--format', '{{.Names}}').splitlines()
        if created == [target]:
            candidate = json.loads(wp.run('inspect', target))[0]
            if candidate['Name'] == '/' + target and candidate['Config']['Labels']['seo.test.owner'] == wp.owner:
                wp.run('container', 'rm', '--force', candidate['Id'])
        raise
    wp.resources.append(('container', target))


def check_restore(wp: NativeWordPress, source_db: str, *, master_key: str, expected_source_key: str,
                  expected_version_hash: str, operation_id: str, rollback_id: str) -> None:
    if re.fullmatch(r'al4_[0-9a-f]{12}', source_db) is None:
        raise ValueError('restore source is not a disposable fixture database')
    source_name = wp.owner + '-pg'
    source = json.loads(wp.run('inspect', source_name))[0]
    if ('container', source_name) not in wp.resources or source['Config']['Labels']['seo.test.owner'] != wp.owner:
        raise ValueError('restore source does not belong to this fixture')

    # Stop writers before check_restore. Measure backup and recovery separately.
    backup_started = time.monotonic()
    captured = datetime.now(timezone.utc)
    for table, head in (('alembic_version', CORE_HEAD), ('management_alembic_version', MANAGEMENT_HEAD)):
        assert wp.run('exec', source_name, 'psql', '-XAt', '-U', 'postgres', '-d', source_db,
                      '-c', f'SELECT version_num FROM public.{table}').strip() == head
    dump = wp.run('exec', source_name, 'pg_dump', '-U', 'postgres', '-d', source_db,
                  '--no-owner', '--no-privileges', '--encoding=UTF8', timeout=40)
    assert expected_source_key not in dump and master_key not in dump
    historical, rotated = Fernet.generate_key(), Fernet.generate_key()
    archive = seal_archive(dump.encode(), snapshot=captured, key_id='backup-v1', key=historical)
    pin = sha256(archive).hexdigest()
    del dump
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'fixture.enc'
        path.write_bytes(archive)
        del archive
        try:
            open_archive(path.read_bytes(), expected_sha256=pin, keys={'backup-v2': rotated})
        except ArchiveError:
            pass
        else:
            raise AssertionError('missing historical backup key accepted')
        restore_started = time.monotonic()
        recovered = open_archive(path.read_bytes(), expected_sha256=pin,
                                 keys={'backup-v1': historical, 'backup-v2': rotated})
        assert recovered.snapshot == captured
    target = wp.owner + '-restore-pg'
    start_restore_target(wp, target)
    config = json.loads(wp.run('inspect', target))[0]
    assert config['Config']['Labels']['seo.test.owner'] == wp.owner
    assert config['HostConfig']['NetworkMode'] == 'none' and not config['HostConfig']['PortBindings']

    # -h 127.0.0.1 checks the final server, not the entrypoint's transient socket.
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        try:
            wp.run('exec', target, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres', '-d', RESTORE_DB, timeout=5)
            break
        except RuntimeError:
            time.sleep(.25)
    else:
        raise AssertionError('networkless restore PostgreSQL did not start')

    def query(container: str, database: str, sql: str) -> str:
        return wp.run('exec', container, 'psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-U', 'postgres', '-d', database,
                      '-c', sql, timeout=20).strip()

    def snapshot(container: str, database: str) -> dict[str, tuple[int, str]]:
        result = {}
        for table in CHECKED_TABLES:
            rows = query(container, database,
                         f'SELECT row_to_json(t)::text FROM {table} AS t ORDER BY row_to_json(t)::text COLLATE "C"')
            result[table] = (len(rows.splitlines()), sha256(rows.encode()).hexdigest())
        return result

    assert query(target, RESTORE_DB, "SELECT to_regclass('public.management_changelog') IS NULL") == 't'
    before = snapshot(source_name, source_db)
    assert all(count > 0 for count, _ in before.values())
    restore_sql = recovered.data.decode() + f'\nCREATE SCHEMA IF NOT EXISTS {CMS_WRITE_QUARANTINE_SCHEMA};\n'
    wp.run('exec', '-i', target, 'psql', '-Xq', '--single-transaction', '-v', 'ON_ERROR_STOP=1',
           '-U', 'postgres', '-d', RESTORE_DB, stdin=restore_sql, timeout=50)
    assert query(target, RESTORE_DB, f"SELECT to_regnamespace('{CMS_WRITE_QUARANTINE_SCHEMA}') IS NOT NULL") == 't'
    query(target, RESTORE_DB, 'CREATE ROLE seo_restore_inspector NOSUPERUSER NOINHERIT NOLOGIN')
    marker = query(target, RESTORE_DB, f'''SET ROLE seo_restore_inspector;
        DO $$ BEGIN
            BEGIN DROP SCHEMA {CMS_WRITE_QUARANTINE_SCHEMA};
                RAISE EXCEPTION 'unprivileged role removed the quarantine';
            EXCEPTION WHEN insufficient_privilege THEN NULL;
            END;
        END $$;
        SELECT to_regnamespace('{CMS_WRITE_QUARANTINE_SCHEMA}') IS NOT NULL''')
    assert marker.splitlines()[-1] == 't'
    assert snapshot(target, RESTORE_DB) == before
    page = json.loads(query(target, RESTORE_DB,
        "SELECT pages->0->'page_evidence' FROM audit_schema.crawl_results WHERE audit_id='http-audit'"))
    assert verify_evidence(page)

    ciphertext = query(target, RESTORE_DB, 'SELECT encrypted_creds FROM audit_schema.project_integrations')
    try:
        CredentialsVault(Fernet.generate_key().decode()).decrypt(ciphertext)
    except ValueError:
        pass
    else:
        raise AssertionError('rotated credentials key opened a historical envelope')
    assert CredentialsVault(master_key).decrypt(ciphertext) == {'api_key': expected_source_key}
    report = query(target, RESTORE_DB, """GRANT USAGE ON SCHEMA reporting_schema TO seo_restore_inspector;
        GRANT SELECT ON reporting_schema.reports TO seo_restore_inspector;
        SET ROLE seo_restore_inspector;
        SELECT data->>'kind' FROM reporting_schema.reports
        WHERE NOT has_table_privilege(current_user, 'reporting_schema.reports', 'UPDATE')
          AND NOT has_schema_privilege(current_user, 'audit_schema', 'USAGE')""")
    assert report.splitlines()[-1] == 'backup_fixture'
    assert query(target, RESTORE_DB, "SELECT count(*) FROM audit_schema.workspace_members WHERE role='owner'") == '1'
    # Validate the two restored signed receipts against the original commands and
    # the separately retained receipt key. The fixture contains no extra operations.
    operations = json.loads(query(target, RESTORE_DB,
        "SELECT json_object_agg(id, metadata) FROM public.management_changelog WHERE source='hitl_executor_v1'"))
    for identity, status in ((operation_id, 'rolled_back'), (rollback_id, 'rollback_verified')):
        operation = operations[identity]
        record = operation['record']
        assert operation['state'] == status and record['version']['content_hash'] == expected_version_hash
        assert record['version']['evidence'] == [{'evidence_id': page['evidence_id'], 'sha256': page['content_hash']}]
        try:
            validate_receipt(operation['receipt'], record['command'], record['before'], record['after'],
                             secret=secrets.token_hex(32), key_id='fixture')
        except ExecutionError as exc:
            assert str(exc) == 'cms_receipt_signature_invalid'
        else:
            raise AssertionError('rotated receipt key accepted a historical signature')
        validate_receipt(operation['receipt'], record['command'], record['before'], record['after'],
                         secret=wp.receipt_secret, key_id='fixture')
    approved = json.loads(query(target, RESTORE_DB, """
        SELECT json_agg(json_build_array(a.id, h.task_id, h.project_id, h.version_id, h.content_hash))
        FROM public.hitl_history h
        JOIN public.hitl_approvals a ON a.id=h.approval_id AND a.task_id=h.task_id AND a.project_id=h.project_id
        JOIN semantic_schema.recommendation_versions v ON v.version_id::text=h.version_id
          AND v.content_hash=h.content_hash AND v.task_id::text=h.task_id::text AND v.project_id::text=h.project_id::text
        WHERE h.entry_type='approve' AND a.status::text='APPROVED'"""))
    command = operations[operation_id]['record']['command']
    assert approved == [[command['approval_ref'], command['task_id'], command['project_id'],
                         command['proposal_version'], expected_version_hash]]
    print(f'PASS AR-16 isolated PostgreSQL: dump={restore_started-backup_started:.2f}s, '
          f'restore through verification={time.monotonic()-restore_started:.2f}s; '
          'encrypted archive, key rotation denials, schema heads, quarantine, evidence, read-only report, '
          'approval and signed receipts. Local fixture only.')
