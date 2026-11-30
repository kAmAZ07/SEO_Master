"""AL-10: метрики FF-Score в истории Reporting (ТЗ §9.4): eeat числом, детали отдельно."""
import pytest

from services.reporting_service.events.score_metrics import ScoreMetricsError, score_metrics

def _payload(**over):
    payload = {
        "schema_version": "ffscore_recalculated/2", "ff_score": 74.44, "status": "complete",
        "formula_version": "ff_score_v1", "components": {"freshness": {}}, "inputs": {},
        "eeat_score": 0.0, "eeat": 0.0, "eeat_details": {"status": "complete", "score": 0.0}, "ff_score_id": "ff-1",
    }
    payload.update(over)
    return payload


def test_reporting_keeps_zero_eeat_and_details():
    metrics = score_metrics(_payload(), "evt-1")
    assert metrics["eeat_score"] == 0.0 and metrics["eeat"] == 0.0
    assert metrics["eeat_details"] == {"status": "complete", "score": 0.0}
    assert metrics["formula_version"] == "ff_score_v1" and metrics["status"] == "complete"


def test_reporting_legacy_eeat_object_is_details_not_number():
    metrics = score_metrics({"ff_score": 50, "eeat": {"score": 40, "breakdown": {}}}, "evt-2")
    assert metrics["eeat_score"] is None and metrics["eeat"] is None
    assert metrics["eeat_details"]["score"] == 40 and metrics["status"] is None


@pytest.mark.parametrize("field,value", [
    ("ff_score", float("nan")), ("ff_score", float("inf")), ("ff_score", 101), ("ff_score", -1),
    ("ff_score", True), ("eeat_score", 120), ("eeat_score", "70"),
])
def test_reporting_rejects_invalid_numbers(field, value):
    with pytest.raises(ScoreMetricsError):
        score_metrics(_payload(**{field: value}), "evt-3")


def test_reporting_rejects_status_mismatch():
    with pytest.raises(ScoreMetricsError):
        score_metrics(_payload(status="insufficient_data"), "evt-4")
    with pytest.raises(ScoreMetricsError):
        score_metrics(_payload(ff_score=None, status="complete"), "evt-5")
