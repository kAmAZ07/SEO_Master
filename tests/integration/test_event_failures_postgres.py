"""AL-16 на настоящем PostgreSQL: failed_events с маскированием, номера попыток, replay и его журнал.

Запуск: TEST_PG_ADMIN_URL=postgresql://user:pass@127.0.0.1:5432/postgres pytest tests/integration/test_event_failures_postgres.py
Без переменной тесты пропускаются. Каждый тест работает в собственной временной БД с миграциями до head.
"""
import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sa = pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg2")
pytest.importorskip("asyncpg")
pytest.importorskip("alembic")

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from services.event_failures import (  # noqa: E402
    FailureContext,
    record_failure,
    record_failure_sync,
)
from services.event_replay import Actor, ReplayError, replay_failed_event  # noqa: E402
from services.event_resilience import ResilientConsumerConfig  # noqa: E402

ADMIN_URL = os.environ.get("TEST_PG_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_PG_ADMIN_URL is not set")

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ResilientConsumerConfig("it-consumer", "it.queue", "audit.crawl.completed")
ALEMBIC_RUNNER = (
    "import os, sys\n"
    "from alembic import command\n"
    "from alembic.config import Config\n"
    "cfg = Config('alembic.ini')\n"
    "cfg.set_main_option('sqlalchemy.url', os.environ['SEO_TEST_DSN'].replace('%', '%%'))\n"
    "getattr(command, sys.argv[1])(cfg, *sys.argv[2:])\n"
)


@pytest.fixture
def db():
    name = "al16_" + uuid.uuid4().hex[:12]
    url = sa.engine.make_url(ADMIN_URL).set(database=name)
    dsn = url.render_as_string(hide_password=False)
    admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    env = {**os.environ, "SEO_TEST_DSN": dsn, "PYTHONPATH": str(ROOT)}
    result = subprocess.run([sys.executable, "-c", ALEMBIC_RUNNER, "upgrade", "head"], cwd=ROOT / "database",
                            env=env, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr
    engine = sa.create_engine(dsn)
    yield dsn, engine
    engine.dispose()
    with admin.connect() as conn:
        conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def ctx(event_id="e1", error="boom", payload=None, metadata=None):
    return FailureContext(event_id, "CrawlCompleted", payload or {"audit_id": "a1"}, error, metadata or {})


def row(engine, event_id="e1"):
    with engine.connect() as conn:
        return conn.execute(sa.text(
            "SELECT attempt, error, payload, metadata, resolved FROM public.failed_events WHERE event_id = :e"),
            {"e": event_id}).first()


def test_attempts_grow_and_secrets_never_reach_the_table(db):
    dsn, engine = db
    async_engine = create_async_engine(dsn.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    secret_ctx = ctx(error="login failed password=hunter2", payload={"password": "hunter2", "url": "https://e.test/"},
                     metadata={"headers": {"Authorization": "Bearer tok-123"}})

    async def go():
        return [await record_failure(CONFIG, factory, secret_ctx, {}) for _ in range(4)]

    attempts = asyncio.run(go())
    asyncio.run(async_engine.dispose())
    assert attempts == [1, 2, 3, 4]
    stored = row(engine)
    dumped = json.dumps([stored.error, stored.payload, stored.metadata])
    assert "hunter2" not in dumped and "tok-123" not in dumped
    assert stored.metadata["redacted"] is True and stored.payload["url"] == "https://e.test/"
    assert stored.attempt == 4 and stored.resolved is False


def test_sync_variant_uses_the_same_counter_and_parallel_failures_do_not_collide(db):
    _dsn, engine = db
    factory = lambda: Session(engine)  # noqa: E731

    async def go():
        return await asyncio.gather(*(record_failure_sync(CONFIG, factory, ctx(f"p{i}"), {}) for i in range(8)),
                                    *(record_failure_sync(CONFIG, factory, ctx("same"), {}) for _ in range(3)))

    results = asyncio.run(go())
    assert results[:8] == [1] * 8
    assert row(engine, "same").attempt >= 1
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM public.failed_events")).scalar() == 9


def test_replay_publishes_audits_and_refuses_redacted_and_unauthorized(db):
    dsn, engine = db
    async_engine = create_async_engine(dsn.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    published = []

    async def publish(routing_key, body, headers):
        published.append((routing_key, json.loads(body), headers))

    async def go():
        await record_failure(CONFIG, factory, ctx("clean"), {})
        await record_failure(CONFIG, factory, ctx("secret", payload={"token": "abc"}), {})
        replay = lambda event, who: replay_failed_event(  # noqa: E731
            factory, publish, consumer_name=CONFIG.consumer_name, event_id=event, actor=who)
        await replay("clean", Actor("u1", "admin"))
        await replay("clean", Actor("u2", "owner"))
        errors = []
        for event, who in (("secret", Actor("u1", "admin")), ("clean", Actor("u3", "viewer"))):
            try:
                await replay(event, who)
            except ReplayError as exc:
                errors.append(exc.code)
        return errors

    errors = asyncio.run(go())
    asyncio.run(async_engine.dispose())
    assert errors == ["redacted", "forbidden"]
    assert [item[0] for item in published] == ["audit.crawl.completed"] * 2
    assert published[0][2]["event_id"] == "clean" and published[0][1] == {"audit_id": "a1"}
    audit = row(engine, "clean").metadata["replay_audit"]
    assert [entry["actor"] for entry in audit] == ["u1", "u2"] and all(e["outcome"] == "published" for e in audit)
    refused = row(engine, "secret").metadata["replay_audit"]
    assert refused[0]["outcome"] == "redacted"
