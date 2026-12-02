"""AL-11 на настоящем PostgreSQL: outbox в транзакции бизнес-записи, аренда, inbox, миграция.

Запуск (нужен PostgreSQL с правом создавать БД и пакеты psycopg2, alembic):

    TEST_PG_ADMIN_URL=postgresql://user:pass@127.0.0.1:5432/postgres pytest tests/integration/test_event_outbox_postgres.py

Без переменной тесты пропускаются. Каждый тест работает в собственной временной БД.
"""
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sa = pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg2")
pytest.importorskip("alembic")

from sqlalchemy.orm import Session  # noqa: E402

from services.event_envelope import EnvelopeDraft, build_envelope  # noqa: E402
from services.event_inbox import claim_inbox  # noqa: E402
from services.event_outbox import claim_event, enqueue_event, finish_event, publish_event  # noqa: E402
from services.event_resilience import ResilientConsumerConfig  # noqa: E402

ADMIN_URL = os.environ.get("TEST_PG_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_PG_ADMIN_URL is not set")

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "11111111-1111-4111-8111-111111111111"
# Строки получают available_at = NOW() сервера БД, поэтому «сейчас» теста берётся с запасом от реальных часов.
# Значение пересчитывается перед каждым тестом (фикстура `fresh_now`): при общем прогоне модуль импортируется
# за минуты до своих тестов, и время импорта успевает оказаться раньше available_at новых строк.
NOW = datetime.now(timezone.utc) + timedelta(seconds=30)


@pytest.fixture(autouse=True)
def fresh_now():
    global NOW
    NOW = datetime.now(timezone.utc) + timedelta(seconds=30)


CONFIG = ResilientConsumerConfig("it-consumer", "it.queue", "audit.crawl.completed")

ALEMBIC_RUNNER = (
    "import os, sys\n"
    "from alembic import command\n"
    "from alembic.config import Config\n"
    "cfg = Config('alembic.ini')\n"
    "cfg.set_main_option('sqlalchemy.url', os.environ['SEO_TEST_DSN'].replace('%', '%%'))\n"
    "getattr(command, sys.argv[1])(cfg, *sys.argv[2:])\n"
)


class TempDatabase:
    def __init__(self):
        self.name = "al11_" + uuid.uuid4().hex[:12]
        base = sa.engine.make_url(ADMIN_URL)
        self.url = base.set(database=self.name).render_as_string(hide_password=False)

    def __enter__(self):
        admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.execute(sa.text(f'CREATE DATABASE "{self.name}"'))
        admin.dispose()
        self.engine = sa.create_engine(self.url)
        return self

    def __exit__(self, *exc):
        self.engine.dispose()
        admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)'))
        admin.dispose()

    def alembic(self, *args, check=True):
        env = {**os.environ, "SEO_TEST_DSN": self.url, "PYTHONPATH": str(ROOT)}
        result = subprocess.run(
            [sys.executable, "-c", ALEMBIC_RUNNER, *args], cwd=ROOT / "database", env=env,
            capture_output=True, text=True, timeout=120,
        )
        if check and result.returncode != 0:
            raise AssertionError(f"alembic {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}")
        return result

    def scalar(self, sql, **params):
        with self.engine.begin() as conn:
            return conn.execute(sa.text(sql), params).scalar()

    def run(self, sql, **params):
        with self.engine.begin() as conn:
            conn.execute(sa.text(sql), params)


@pytest.fixture(scope="module")
def template():
    """Миграции прогоняются один раз на модуль; тесты берут БД как копию."""
    with TempDatabase() as database:
        database.alembic("upgrade", "head")
        database.run("CREATE TABLE public.it_effect (id text PRIMARY KEY)")
        database.engine.dispose()
        yield database


@pytest.fixture()
def db(template):
    name = "al11c_" + uuid.uuid4().hex[:12]
    admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}" TEMPLATE "{template.name}"'))
    clone = TempDatabase.__new__(TempDatabase)
    clone.name = name
    clone.url = sa.engine.make_url(template.url).set(database=name).render_as_string(hide_password=False)
    clone.engine = sa.create_engine(clone.url)
    yield clone
    clone.engine.dispose()
    with admin.connect() as conn:
        conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def draft(aggregate="task-1", event_type="TaskCreated", **override):
    payloads = {
        "TaskCreated": {"task_id": aggregate, "project_id": PROJECT, "task_type": "audit", "url": "https://e.test/"},
        "CrawlCompleted": {"audit_id": aggregate, "root_url": "https://e.test/", "mode": "full", "summary": {}},
    }
    values = dict(event_type=event_type, aggregate_id=aggregate, payload=payloads[event_type], occurred_at=NOW, project_id=PROJECT)
    values.update(override)
    return EnvelopeDraft(**values)


def outbox_rows(db):
    with db.engine.begin() as conn:
        return conn.execute(sa.text("SELECT event_id, status, attempts, error_code FROM public.event_outbox ORDER BY created_at, event_id")).fetchall()


# --- атомарность -----------------------------------------------------------------------------------------------

def test_event_and_business_row_commit_together(db):
    with Session(db.engine) as session:
        session.execute(sa.text("INSERT INTO public.it_effect VALUES ('task-1')"))
        envelope = publish_event(session, "management", draft())
        session.commit()
    assert db.scalar("SELECT COUNT(*) FROM public.it_effect") == 1
    (row,) = outbox_rows(db)
    assert str(row.event_id) == envelope["event_id"] and row.status == "pending" and row.attempts == 0


def test_rollback_removes_both_business_row_and_event(db):
    with Session(db.engine) as session:
        session.execute(sa.text("INSERT INTO public.it_effect VALUES ('task-1')"))
        publish_event(session, "management", draft())
        session.rollback()
    assert db.scalar("SELECT COUNT(*) FROM public.it_effect") == 0
    assert outbox_rows(db) == []


def test_invalid_event_aborts_before_any_write(db):
    from services.event_outbox import OutboxError

    with Session(db.engine) as session:
        with pytest.raises(OutboxError):
            publish_event(session, "management", draft(payload={"task_id": "x"}))
        session.rollback()
    assert outbox_rows(db) == []


def test_stored_envelope_matches_what_relay_will_send(db):
    with Session(db.engine) as session:
        envelope = publish_event(session, "audit", draft("a1", "CrawlCompleted", correlation_id="corr"))
        session.commit()
    stored = db.scalar("SELECT envelope FROM public.event_outbox")
    assert stored == envelope
    assert db.scalar("SELECT routing_key FROM public.event_outbox") == "audit.crawl.completed"
    assert db.scalar("SELECT producer FROM public.event_outbox") == "audit"


def test_same_business_event_is_stored_once_and_returns_first_id(db):
    with Session(db.engine) as session:
        first = enqueue_event(session, "management", build_envelope(draft()))
        again = enqueue_event(session, "management", build_envelope(draft()))
        session.commit()
    assert first == again and len(outbox_rows(db)) == 1


def test_next_aggregate_version_is_a_new_event(db):
    with Session(db.engine) as session:
        enqueue_event(session, "management", build_envelope(draft()))
        enqueue_event(session, "management", build_envelope(draft(aggregate_version=2)))
        session.commit()
    assert len(outbox_rows(db)) == 2


def test_envelope_cannot_be_rewritten_but_delivery_fields_can(db):
    with Session(db.engine) as session:
        publish_event(session, "management", draft())
        session.commit()
    with pytest.raises(sa.exc.DBAPIError) as caught:
        db.run("UPDATE public.event_outbox SET envelope = '{}'::jsonb")
    assert "EVENT_OUTBOX_ENVELOPE_IMMUTABLE" in str(caught.value)
    db.run("UPDATE public.event_outbox SET attempts = 3")
    assert db.scalar("SELECT attempts FROM public.event_outbox") == 3


# --- аренда ------------------------------------------------------------------------------------------------------

def enqueue(db, aggregate):
    with Session(db.engine) as session:
        publish_event(session, "management", draft(aggregate))
        session.commit()


def test_claim_publish_cycle(db):
    enqueue(db, "t1")
    with Session(db.engine) as session:
        event = claim_event(session, now=NOW)
        assert event is not None and event.attempt == 1 and event.routing_key == "management.task.created"
        assert finish_event(session, event, now=NOW + timedelta(seconds=1)) is True
        session.commit()
    (row,) = outbox_rows(db)
    assert row.status == "published" and row.attempts == 1
    with Session(db.engine) as session:
        assert claim_event(session, now=NOW + timedelta(hours=1)) is None


def test_leased_row_is_invisible_until_lease_expires_then_taken_over(db):
    enqueue(db, "t1")
    with Session(db.engine) as session:
        first = claim_event(session, now=NOW, lease_seconds=60)
        session.commit()
    with Session(db.engine) as session:
        assert claim_event(session, now=NOW + timedelta(seconds=59)) is None
    with Session(db.engine) as session:
        second = claim_event(session, now=NOW + timedelta(seconds=61))
        session.commit()
    assert second is not None and second.event_id == first.event_id
    assert second.lease_token != first.lease_token and second.attempt == 2
    assert second.envelope == first.envelope, "повтор отправляет тот же конверт с тем же event_id"


def test_stale_relay_cannot_mark_event_after_takeover(db):
    enqueue(db, "t1")
    with Session(db.engine) as session:
        old = claim_event(session, now=NOW)
        session.commit()
    with Session(db.engine) as session:
        new = claim_event(session, now=NOW + timedelta(seconds=120))
        session.commit()
    with Session(db.engine) as session:
        assert finish_event(session, old, now=NOW + timedelta(seconds=121)) is False
        assert finish_event(session, new, now=NOW + timedelta(seconds=121)) is True
        session.commit()
    assert outbox_rows(db)[0].status == "published"


def test_expired_lease_cannot_be_marked_published_by_its_own_relay(db):
    enqueue(db, "t1")
    with Session(db.engine) as session:
        event = claim_event(session, now=NOW, lease_seconds=60)
        session.commit()
    with Session(db.engine) as session:
        assert finish_event(session, event, now=NOW + timedelta(seconds=61)) is False
        session.rollback()


def test_failure_returns_event_with_backoff_and_error_code(db):
    enqueue(db, "t1")
    with Session(db.engine) as session:
        event = claim_event(session, now=NOW)
        assert finish_event(session, event, now=NOW, error_code="publisher_unavailable") is True
        session.commit()
    (row,) = outbox_rows(db)
    assert row.status == "pending" and row.error_code == "publisher_unavailable" and row.attempts == 1
    with Session(db.engine) as session:
        assert claim_event(session, now=NOW + timedelta(seconds=1)) is None, "backoff ещё не прошёл"
    with Session(db.engine) as session:
        retry = claim_event(session, now=NOW + timedelta(seconds=3))
        session.commit()
    assert retry is not None and retry.event_id == event.event_id and retry.attempt == 2


def test_events_are_claimed_in_creation_order(db):
    for name in ("a", "b", "c"):
        enqueue(db, name)
        time.sleep(0.01)
    seen = []
    for _ in range(3):
        with Session(db.engine) as session:
            seen.append(claim_event(session, now=NOW).envelope["aggregate_id"])
            session.commit()
    assert seen == ["a", "b", "c"]


def test_two_relays_never_claim_the_same_row_concurrently(db):
    enqueue(db, "t1")
    enqueue(db, "t2")
    first_session, second_session = Session(db.engine), Session(db.engine)
    try:
        first = claim_event(first_session, now=NOW)
        second = claim_event(second_session, now=NOW)  # первая транзакция ещё открыта: строка пропускается, не ждёт
        assert first is not None and second is not None and first.event_id != second.event_id
        assert claim_event(Session(db.engine), now=NOW) is None
    finally:
        first_session.rollback()
        second_session.rollback()
        first_session.close()
        second_session.close()


# --- inbox ---------------------------------------------------------------------------------------------------------

def claim(session, event_id="e1"):
    return claim_inbox(session, CONFIG, event_id, "CrawlCompleted", {"k": "v"}, {"queue_name": "it.queue"})


def test_duplicate_delivery_claims_once(db):
    with Session(db.engine) as session:
        assert claim(session) is True
        session.commit()
    with Session(db.engine) as session:
        assert claim(session) is False
        session.commit()
    assert db.scalar("SELECT COUNT(*) FROM public.processed_events") == 1


def test_rollback_of_effect_also_removes_inbox_row_so_retry_runs_again(db):
    with Session(db.engine) as session:
        assert claim(session) is True
        session.execute(sa.text("INSERT INTO public.it_effect VALUES ('effect')"))
        session.rollback()
    assert db.scalar("SELECT COUNT(*) FROM public.processed_events") == 0
    with Session(db.engine) as session:
        assert claim(session) is True
        session.commit()


def test_effect_and_inbox_row_commit_together(db):
    with Session(db.engine) as session:
        assert claim(session) is True
        session.execute(sa.text("INSERT INTO public.it_effect VALUES ('effect')"))
        session.commit()
    assert db.scalar("SELECT COUNT(*) FROM public.it_effect") == 1
    assert db.scalar("SELECT COUNT(*) FROM public.processed_events") == 1


def test_same_event_for_another_consumer_is_not_a_duplicate(db):
    other = ResilientConsumerConfig("other-consumer", "other.queue", "audit.crawl.completed")
    with Session(db.engine) as session:
        assert claim(session) is True
        assert claim_inbox(session, other, "e1", "CrawlCompleted", {}, {}) is True
        session.commit()


def test_concurrent_deliveries_run_the_effect_exactly_once(db):
    """Вторая доставка ждёт коммита первой и затем видит конфликт; эффект выполняется один раз."""
    first = Session(db.engine)
    assert claim(first) is True
    outcome = {}

    def second_delivery():
        with Session(db.engine) as session:
            outcome["claimed"] = claim(session)
            session.commit()

    worker = threading.Thread(target=second_delivery)
    worker.start()
    time.sleep(0.5)
    assert worker.is_alive(), "вторая доставка должна ждать, пока первая не завершит транзакцию"
    first.execute(sa.text("INSERT INTO public.it_effect VALUES ('effect')"))
    first.commit()
    first.close()
    worker.join(timeout=10)
    assert outcome == {"claimed": False}
    assert db.scalar("SELECT COUNT(*) FROM public.it_effect") == 1


def test_concurrent_delivery_after_rollback_takes_over(db):
    first = Session(db.engine)
    assert claim(first) is True
    outcome = {}

    def second_delivery():
        with Session(db.engine) as session:
            outcome["claimed"] = claim(session)
            session.commit()

    worker = threading.Thread(target=second_delivery)
    worker.start()
    time.sleep(0.5)
    first.rollback()
    first.close()
    worker.join(timeout=10)
    assert outcome == {"claimed": True}


def test_successful_claim_resolves_open_failed_event(db):
    db.run(
        "INSERT INTO public.failed_events (id, event_id, consumer_name, event_name, routing_key, payload, error, attempt, "
        "retry_policy, resolved, failed_at, metadata, created_at, updated_at) VALUES "
        "('f1','e1','it-consumer','CrawlCompleted','audit.crawl.completed','{}','boom',1,'[]',false,NOW(),'{}',NOW(),NOW())"
    )
    with Session(db.engine) as session:
        assert claim(session) is True
        session.commit()
    assert db.scalar("SELECT resolved FROM public.failed_events WHERE id='f1'") is True


# --- миграция ------------------------------------------------------------------------------------------------------

def test_downgrade_refuses_to_drop_unsent_events_then_succeeds_after_publish(db):
    enqueue(db, "t1")
    refused = db.alembic("downgrade", "20261110_001_legacy_map_unproven", check=False)
    assert refused.returncode != 0 and "EVENT_OUTBOX_DOWNGRADE_WOULD_LOSE_EVENTS" in refused.stderr + refused.stdout
    assert db.scalar("SELECT COUNT(*) FROM public.event_outbox") == 1
    with Session(db.engine) as session:
        finish_event(session, claim_event(session, now=NOW), now=NOW)
        session.commit()
    db.alembic("downgrade", "20261110_001_legacy_map_unproven")
    assert db.scalar("SELECT to_regclass('public.event_outbox') IS NULL") is True
    assert db.scalar("SELECT to_regprocedure('public.protect_event_outbox_envelope()') IS NULL") is True
    db.alembic("upgrade", "head")
    assert db.scalar("SELECT to_regclass('public.event_outbox') IS NOT NULL") is True


@pytest.mark.parametrize("sql", [
    "INSERT INTO public.event_outbox (event_id, producer, event_type, routing_key, aggregate_id, aggregate_version, envelope, status) "
    "VALUES (gen_random_uuid(),'p','TaskCreated','k','a',1,'{}','bogus')",
    "INSERT INTO public.event_outbox (event_id, producer, event_type, routing_key, aggregate_id, aggregate_version, envelope, status) "
    "VALUES (gen_random_uuid(),'p','TaskCreated','k','a',1,'{}','published')",
    "INSERT INTO public.event_outbox (event_id, producer, event_type, routing_key, aggregate_id, aggregate_version, envelope, status) "
    "VALUES (gen_random_uuid(),'p','TaskCreated','k','a',1,'{}','leased')",
    "INSERT INTO public.event_outbox (event_id, producer, event_type, routing_key, aggregate_id, aggregate_version, envelope) "
    "VALUES (gen_random_uuid(),'p','TaskCreated','k','a',0,'{}')",
])
def test_table_constraints_reject_inconsistent_rows(db, sql):
    with pytest.raises(sa.exc.IntegrityError):
        db.run(sql)
