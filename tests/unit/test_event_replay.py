"""AL-16: воспроизведение failed_events — права, отказы, журнал (без БД: сессия подменена). Исполняется в профиле services/semantic_service."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from services.event_replay import Actor, ReplayError, replay_failed_event


class FakeSession:
    def __init__(self, row, log):
        self.row, self.log = row, log

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def execute(self, statement, params):
        sql = str(statement)
        if "FOR UPDATE" in sql:
            return SimpleNamespace(first=lambda: self.row)
        self.log.append(("audit", json.loads(params["entry"])["outcome"]))

    async def commit(self):
        self.log.append(("commit",))


def run(row, role="admin", actor="u1"):
    log, published = [], []

    async def publish(routing_key, body, headers):
        published.append((routing_key, body, headers))

    result = asyncio.run(replay_failed_event(lambda: FakeSession(row, log), publish, consumer_name="c",
                                             event_id="e1", actor=Actor(actor, role)))
    return result, log, published


def row(**over):
    base = dict(payload={"a": 1}, routing_key="audit.x", event_name="X", resolved=False, metadata={})
    return SimpleNamespace(**{**base, **over})


@pytest.mark.parametrize("role", ["admin", "owner", "ADMIN"])
def test_authorized_roles_publish_same_event_id_and_audit(role):
    result, log, published = run(row(), role=role)
    assert result["outcome"] == "published"
    key, body, headers = published[0]
    assert key == "audit.x" and json.loads(body) == {"a": 1} and headers["event_id"] == "e1"
    assert log == [("audit", "published"), ("commit",)]


@pytest.mark.parametrize("role,actor", [("viewer", "u"), ("editor", "u"), (None, "u"), ("", "u"), ("admin", None), ("admin", "")])
def test_unauthorized_never_touches_db_or_broker(role, actor):
    published = []

    async def publish(*a):
        published.append(a)

    def factory():
        raise AssertionError("БД не должна открываться")

    with pytest.raises(ReplayError) as exc:
        asyncio.run(replay_failed_event(factory, publish, consumer_name="c", event_id="e", actor=Actor(actor, role)))
    assert exc.value.code == "forbidden" and published == []


@pytest.mark.parametrize("failed,code", [
    (None, "not_found"),
    (row(resolved=True), "already_resolved"),
    (row(metadata={"redacted": True}), "redacted"),
    (row(metadata={"payload_redacted": True}), "redacted"),
    (row(payload={}), "redacted"),
    (row(payload=None), "redacted"),
])
def test_refusals_are_audited_and_do_not_publish(failed, code):
    log, published = [], []

    async def publish(*a):
        published.append(a)

    with pytest.raises(ReplayError) as exc:
        asyncio.run(replay_failed_event(lambda: FakeSession(failed, log), publish, consumer_name="c",
                                        event_id="e1", actor=Actor("u", "owner")))
    assert exc.value.code == code and published == []
    assert log == [("audit", code), ("commit",)]


def test_publish_failure_is_not_audited_as_published():
    log = []

    async def publish(*_a):
        raise RuntimeError("broker down")

    with pytest.raises(RuntimeError):
        asyncio.run(replay_failed_event(lambda: FakeSession(row(), log), publish, consumer_name="c",
                                        event_id="e1", actor=Actor("u", "admin")))
    assert log == []
