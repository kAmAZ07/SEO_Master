"""AL-11: Semantic кладёт FFScoreRecalculated в outbox, а не публикует напрямую (services/semantic_service/events)."""
import pytest

from services.semantic_service.events import ff_score_recalculated as module
from services.semantic_service.events.ff_score_recalculated import FFScoreOutcome, enqueue_ffscore_recalculated

PROJECT = "11111111-1111-4111-8111-111111111111"


def outcome(**override):
    values = dict(
        project_id=PROJECT, root_url="https://e.test/", ff_score_id="ff-1", ff_score=71.5,
        components={"eeat": 60.0}, status="complete", formula_version="ff-2",
        inputs={"eeat": 60.0}, eeat_details={"score": 60.0},
    )
    values.update(override)
    return FFScoreOutcome(**values)


@pytest.fixture
def captured(monkeypatch):
    seen = []

    def fake(session, producer, draft):
        seen.append((session, producer, draft))
        return {}

    monkeypatch.setattr(module, "publish_event", fake)
    return seen


def test_draft_is_keyed_by_ff_score_and_carries_the_project(captured):
    session = object()
    enqueue_ffscore_recalculated(session, outcome(), correlation_id="corr-1")
    (got_session, producer, draft), = captured
    assert got_session is session and producer == "semantic"
    assert draft.event_type == "FFScoreRecalculated"
    assert draft.aggregate_id == "ff-1" and draft.project_id == PROJECT and draft.correlation_id == "corr-1"
    assert draft.payload["ff_score_id"] == "ff-1" and draft.payload["formula_version"] == "ff-2"
    assert draft.occurred_at.tzinfo is not None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 101.0])
def test_invalid_score_never_reaches_outbox(captured, bad):
    with pytest.raises(Exception):
        enqueue_ffscore_recalculated(object(), outcome(ff_score=bad))
    assert captured == []
