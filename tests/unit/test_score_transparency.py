"""AL-10: прозрачность score в API Gateway и в истории Reporting (ТЗ §9.4, AC-06)."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.api_gateway.score_view import INPUT_ORDER, ff_score_view
from services.reporting_service.events.score_metrics import ScoreMetricsError, score_metrics
from services.semantic_service.scoring.ff_score_calculator import calculate_ff_score
from services.semantic_service.scoring.persistence import ff_row_fields
from services.semantic_service.scoring.readings import make_reading, unavailable

STAMP = "2026-11-30T10:00:00Z"


def _readings(**overrides):
    base = {
        "freshness_days_since_update": make_reading("freshness_days_since_update", 18, source="crawl"),
        "serp_shift": make_reading("serp_shift", -2.0, source="serp"),
        "link_velocity": make_reading("link_velocity", 3.0, source="links"),
        "semantic_distance": make_reading("semantic_distance", 30.0, availability="derived", source="semantic_analysis", observed_at=STAMP),
        "keyword_coverage": make_reading("keyword_coverage", 60.0, availability="derived", source="semantic_analysis", observed_at=STAMP),
        "eeat_score": make_reading("eeat_score", 70.0, availability="derived", source="eeat_v1"),
        "cwv_grade": make_reading("cwv_grade", "good", availability="measured", source="audit_summary"),
        "broken_links_count": make_reading("broken_links_count", 2, availability="derived", source="audit_findings"),
        "schema_errors_count": make_reading("schema_errors_count", 1, availability="derived", source="audit_findings"),
    }
    base.update(overrides)
    return base


def _row(result):
    return SimpleNamespace(
        score_id="ff-1", created_at=datetime(2026, 11, 30, tzinfo=timezone.utc), **ff_row_fields(result)
    )


def test_control_example_reproduces_formula():
    result = calculate_ff_score(_readings())
    # freshness: 0.5*90 + 0.3*70 + 0.2*60 = 78; familiarity: 0.5*70 + 0.3*60 + 0.2*70 = 67;
    # quality: 90 - 12*0.6 - 5*0.4 = 80.8; итог: 0.3*78 + 0.4*67 + 0.3*80.8 = 74.44
    assert result["components"]["freshness"]["score"] == 78.0
    assert result["components"]["familiarity"]["score"] == 67.0
    assert result["components"]["quality"]["score"] == 80.8
    assert result["ff_score"] == 74.44


def test_view_exposes_units_sources_freshness_and_weights():
    view = ff_score_view(_row(calculate_ff_score(_readings())), STAMP)
    assert [i["name"] for i in view["inputs"]] == list(INPUT_ORDER)
    distance = next(i for i in view["inputs"] if i["name"] == "semantic_distance")
    assert (distance["unit"], distance["source"], distance["observedAt"], distance["counted"]) == (
        "percent", "semantic_analysis", STAMP, True
    )
    assert view["weights"] == {"freshness": 0.3, "familiarity": 0.4, "quality": 0.3}
    assert view["thresholds"] == {"rescue_lt": 40.0, "growth_gt": 60.0}
    assert view["mode"]["heuristic"] is True and view["scoreId"] == "ff-1"
    assert view["componentDetails"]["quality"]["status"] == "available"


def test_missing_input_is_not_masked_and_cwv_proxy_is_not_counted():
    readings = _readings(
        link_velocity=unavailable("link_velocity", "not_provided"),
        cwv_grade=make_reading("cwv_grade", "good", availability="proxy", source="audit_summary", reason="inp_missing_fid_used"),
    )
    view = ff_score_view(_row(calculate_ff_score(readings)), STAMP)
    assert view["total"] is None and view["status"] == "insufficient_data"
    velocity = next(i for i in view["inputs"] if i["name"] == "link_velocity")
    assert velocity["value"] is None and velocity["reason"] == "not_provided" and velocity["counted"] is False
    cwv = next(i for i in view["inputs"] if i["name"] == "cwv_grade")
    assert cwv["availability"] == "proxy" and cwv["counted"] is False
    assert view["componentDetails"]["freshness"]["missingInputs"] == ["link_velocity"]
    assert view["componentDetails"]["quality"]["missingReasons"] == {"cwv_grade": "excluded_proxy"}


def test_legacy_row_has_no_fabricated_inputs():
    row = SimpleNamespace(
        score_id="old", ff_score=55.0, status="legacy_estimated", formula_version="legacy",
        components={"freshness": 50, "familiarity": 60, "quality": 55}, inputs={"x": 1}, thresholds={},
    )
    view = ff_score_view(row, STAMP)
    assert view["legacyEstimated"] is True and "inputs" not in view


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
