"""AL-11: versioned envelope событий (общий код services/event_envelope.py).

Модуль используют audit, management, semantic и reporting; эти тесты исполняются в профиле
services/semantic_service, чей контракт FFScoreRecalculated они же и проверяют.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from services.event_envelope import (
    EVENT_SPECS,
    EnvelopeDraft,
    EnvelopeError,
    build_envelope,
    encode_envelope,
    read_envelope,
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
PROJECT = "11111111-1111-4111-8111-111111111111"

PAYLOADS = {
    "TaskCreated": {"task_id": "t1", "project_id": PROJECT, "task_type": "audit", "url": "https://e.test/"},
    "CrawlCompleted": {"audit_id": "a1", "root_url": "https://e.test/", "mode": "full", "summary": {"pages": 3}},
    "FFScoreRecalculated": {
        "ff_score_id": "f1", "formula_version": "ff-2", "status": "complete",
        "components": {"eeat": 0.5}, "inputs": {"eeat": 0.5},
    },
}


def draft(event_type="TaskCreated", **override):
    values = {
        "event_type": event_type, "aggregate_id": "agg-1", "payload": PAYLOADS.get(event_type, PAYLOADS["TaskCreated"]),
        "occurred_at": NOW, "project_id": PROJECT,
    }
    values.update(override)
    return EnvelopeDraft(**values)


@pytest.mark.parametrize("event_type", sorted(EVENT_SPECS))
def test_build_envelope_has_every_contract_field(event_type):
    envelope = build_envelope(draft(event_type, correlation_id="corr", causation_id="cause"))
    spec = EVENT_SPECS[event_type]
    assert uuid.UUID(envelope["event_id"]).version == 4
    assert envelope["event_type"] == envelope["event_name"] == event_type
    assert envelope["event_version"] == spec.event_version
    assert envelope["payload_schema"] == spec.payload_schema
    assert envelope["aggregate_id"] == "agg-1" and envelope["aggregate_version"] == 1
    assert envelope["occurred_at"] == envelope["produced_at"] == NOW.isoformat()
    assert envelope["correlation_id"] == "corr" and envelope["causation_id"] == "cause"
    assert envelope["project_id"] == PROJECT
    assert envelope["payload"] == PAYLOADS[event_type]


@pytest.mark.parametrize("event_type", sorted(EVENT_SPECS))
def test_round_trip_through_json_is_not_legacy(event_type):
    envelope = build_envelope(draft(event_type))
    parsed = read_envelope(json.loads(encode_envelope(envelope)))
    assert parsed.legacy is False
    assert parsed.event_id == envelope["event_id"]
    assert parsed.payload == PAYLOADS[event_type]


def test_event_id_is_kept_when_given_and_unique_otherwise():
    fixed = str(uuid.uuid4())
    assert build_envelope(draft(event_id=fixed))["event_id"] == fixed
    assert build_envelope(draft())["event_id"] != build_envelope(draft())["event_id"]


@pytest.mark.parametrize("override, code", [
    ({"event_type": "Unknown"}, "event_type_unknown"),
    ({"aggregate_id": ""}, "field_missing"),
    ({"aggregate_version": 0}, "version_invalid"),
    ({"aggregate_version": True}, "version_invalid"),
    ({"event_id": "not-a-uuid"}, "uuid_invalid"),
    ({"occurred_at": datetime(2026, 11, 30, 12, 0)}, "timestamp_naive"),
    ({"payload": []}, "payload_not_object"),
    ({"payload": {"task_id": "t1"}}, "payload_field_missing"),
    ({"payload": {**PAYLOADS["TaskCreated"], "extra": float("nan")}}, "payload_not_json"),
    ({"payload": {**PAYLOADS["TaskCreated"], "extra": object()}}, "payload_not_json"),
])
def test_build_envelope_rejects_invalid_draft(override, code):
    with pytest.raises(EnvelopeError) as caught:
        build_envelope(draft(**override))
    assert caught.value.code == code


def test_build_envelope_rejects_oversized_payload():
    big = {**PAYLOADS["TaskCreated"], "blob": "x" * (8 * 1024 * 1024)}
    with pytest.raises(EnvelopeError) as caught:
        build_envelope(draft(payload=big))
    assert caught.value.code == "envelope_too_large"


def test_timezone_offsets_are_preserved_and_parseable():
    moment = NOW.astimezone(timezone(timedelta(hours=3)))
    envelope = build_envelope(draft(occurred_at=moment))
    assert datetime.fromisoformat(read_envelope(envelope).occurred_at) == NOW


def test_read_envelope_rejects_wrong_version_and_broken_fields():
    envelope = build_envelope(draft("FFScoreRecalculated"))
    for field, value, code in [
        ("event_version", 1, "event_version_unsupported"),
        ("event_version", "2", "version_invalid"),
        ("event_id", "x", "uuid_invalid"),
        ("occurred_at", "yesterday", "timestamp_invalid"),
        ("occurred_at", "2026-11-30T12:00:00", "timestamp_naive"),
        ("aggregate_version", 0, "version_invalid"),
        ("payload_schema", None, "field_missing"),
    ]:
        with pytest.raises(EnvelopeError) as caught:
            read_envelope({**envelope, field: value})
        assert caught.value.code == code, field


def test_read_envelope_accepts_z_suffix():
    envelope = build_envelope(draft())
    assert read_envelope({**envelope, "occurred_at": "2026-11-30T12:00:00Z"}).occurred_at == "2026-11-30T12:00:00Z"


def test_read_envelope_rejects_non_object():
    with pytest.raises(EnvelopeError) as caught:
        read_envelope([])  # type: ignore[arg-type]
    assert caught.value.code == "envelope_not_object"


def test_legacy_message_without_event_version_is_marked_not_rejected():
    legacy = {"event_id": "legacy-1", "event_name": "CrawlCompleted", "produced_at": "2026-11-01T00:00:00+00:00",
              "audit_id": "a1", "project_id": PROJECT}
    parsed = read_envelope(legacy)
    assert parsed.legacy is True and parsed.event_type == "CrawlCompleted"
    assert parsed.occurred_at == "2026-11-01T00:00:00+00:00"
    assert parsed.payload["audit_id"] == "a1" and parsed.project_id == PROJECT


def test_legacy_message_still_needs_event_type_and_id():
    with pytest.raises(EnvelopeError):
        read_envelope({"event_id": "x"})
    with pytest.raises(EnvelopeError):
        read_envelope({"event_name": "TaskCreated"})


def test_encoding_is_canonical_and_stable():
    a = encode_envelope({"b": 1, "a": {"z": 2, "y": "ё"}})
    assert a == b'{"a":{"y":"\xd1\x91","z":2},"b":1}'
