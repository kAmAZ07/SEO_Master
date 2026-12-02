"""AL-16: маскирование секретов в failed_events (services/event_redaction.py, ТЗ §15.1). Исполняется в профиле services/semantic_service."""
import json

import pytest

from services.event_redaction import (
    MASK,
    MAX_DEPTH,
    MAX_ITEMS,
    MAX_TEXT,
    redact_text,
    redact_value,
)


@pytest.mark.parametrize("key", ["password", "Authorization", "x-api-key", "apiKey", "access_token", "Set-Cookie",
                                 "client_secret", "private_key", "signature", "SessionId", "hmac"])
def test_secret_keys_are_masked(key):
    cleaned, changed = redact_value({key: "value-123", "title": "ok"})
    assert cleaned == {key: MASK, "title": "ok"} and changed


@pytest.mark.parametrize("key", ["passed", "shipping", "bypass", "max_tokens", "token_count", "title", "url", "pinned"])
def test_business_keys_are_not_masked(key):
    cleaned, changed = redact_value({key: "value"})
    assert cleaned == {key: "value"} and not changed


def test_nested_structures_are_cleaned_without_touching_the_input():
    original = {"a": {"list": [{"token": "t1"}, {"n": 1}]}, "b": "x"}
    cleaned, changed = redact_value(original)
    assert cleaned["a"]["list"][0]["token"] == MASK and cleaned["a"]["list"][1] == {"n": 1}
    assert original["a"]["list"][0]["token"] == "t1" and changed


@pytest.mark.parametrize("text", [
    "Authorization: Bearer abcdef123456",
    "connect postgresql://app:hunter2@db.internal:5432/x failed",
    "GET /sync?access_token=abc123&page=2",
    "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl end",
    "password=hunter2 retry",
    "api_key: sk-live-9999",
])
def test_secret_shapes_in_text_are_masked(text):
    cleaned = redact_text(text)
    for leaked in ("abcdef123456", "hunter2", "abc123", "eyJhbGci", "sk-live-9999"):
        assert leaked not in cleaned
    assert MASK in cleaned


def test_plain_text_is_unchanged():
    assert redact_text("Handler failed: KeyError 'title' in page 3") == "Handler failed: KeyError 'title' in page 3"


def test_text_is_truncated():
    assert len(redact_text("x" * (MAX_TEXT + 500))) == MAX_TEXT


def test_depth_and_width_are_bounded():
    deep: dict = {}
    node = deep
    for _ in range(MAX_DEPTH + 5):
        node["n"] = {}
        node = node["n"]
    cleaned, changed = redact_value(deep)
    assert changed and "[TRUNCATED]" in json.dumps(cleaned)
    wide, changed = redact_value({str(i): i for i in range(MAX_ITEMS + 50)})
    assert changed and len(wide) == MAX_ITEMS + 1


def test_bytes_and_non_string_keys_do_not_break_masking():
    cleaned, changed = redact_value({1: b"Bearer abcdef123456", "ok": None, "n": 2.5})
    assert cleaned["1"] == f"Bearer {MASK}" and cleaned["ok"] is None and cleaned["n"] == 2.5 and changed


def test_result_is_json_serialisable():
    cleaned, _ = redact_value({"a": (1, 2), "b": {"c": b"x"}})
    json.dumps(cleaned)
