"""AL-10: прозрачность FF-Score в API проектов (ТЗ §9.4, AC-06): единицы, источники, свежесть, пропуски."""
from datetime import datetime, timezone
from types import SimpleNamespace

from services.api_gateway.score_view import INPUT_ORDER, ff_score_view

STAMP = "2026-11-30T10:00:00Z"
WEIGHTS = {"freshness": 0.3, "familiarity": 0.4, "quality": 0.3}
THRESHOLDS = {"rescue_lt": 40.0, "growth_gt": 60.0}


def _reading(value, unit, availability="provided", source="request", observed_at=None, reason=None):
    return {"value": value, "unit": unit, "availability": availability, "source": source,
            "observed_at": observed_at, "reason": reason}


def _readings(**overrides):
    readings = {
        "freshness_days_since_update": _reading(18, "days"),
        "serp_shift": _reading(-2.0, "positions"),
        "link_velocity": _reading(3.0, "links_per_period"),
        "semantic_distance": _reading(30.0, "percent", "derived", "semantic_analysis", STAMP),
        "keyword_coverage": _reading(60.0, "percent", "derived", "semantic_analysis", STAMP),
        "eeat_score": _reading(70.0, "score_0_100", "derived", "eeat_v1"),
        "cwv_grade": _reading("good", "grade", "measured", "audit_summary"),
        "broken_links_count": _reading(2, "count", "derived", "audit_findings"),
        "schema_errors_count": _reading(1, "count", "derived", "audit_findings"),
    }
    readings.update(overrides)
    return readings


def _component(score, missing=(), reasons=None):
    return {"status": "available" if score is not None else "unavailable", "score": score, "weight": 0.3,
            "inputs": [], "missing_inputs": list(missing), "missing_reasons": reasons or {}}


def _row(readings, status="complete", total=74.44, components=None):
    comps = components or {"freshness": _component(78.0), "familiarity": _component(67.0), "quality": _component(80.8)}
    stored = {"readings": readings, "coverage": {"components_available": 3}, "partial": None,
              "mode": {"name": "growth", "heuristic": True}, "weights": WEIGHTS, "heuristic": True, "note": "эвристика"}
    return SimpleNamespace(
        score_id="ff-1", created_at=datetime(2026, 11, 30, tzinfo=timezone.utc), ff_score=total, status=status,
        formula_version="ff_score_v1", components=comps, inputs=stored, thresholds=THRESHOLDS,
    )


def test_view_exposes_units_sources_freshness_and_weights():
    view = ff_score_view(_row(_readings()), STAMP)
    assert [i["name"] for i in view["inputs"]] == list(INPUT_ORDER)
    distance = next(i for i in view["inputs"] if i["name"] == "semantic_distance")
    assert (distance["unit"], distance["source"], distance["observedAt"], distance["counted"]) == (
        "percent", "semantic_analysis", STAMP, True
    )
    assert view["weights"] == WEIGHTS and view["thresholds"] == THRESHOLDS
    assert view["mode"]["heuristic"] is True and view["scoreId"] == "ff-1" and view["heuristic"] is True
    assert view["componentDetails"]["quality"]["status"] == "available"


def test_missing_input_is_not_masked_and_cwv_proxy_is_not_counted():
    readings = _readings(
        link_velocity=_reading(None, "links_per_period", "unavailable", None, None, "not_provided"),
        cwv_grade=_reading("good", "grade", "proxy", "audit_summary", None, "inp_missing_fid_used"),
    )
    components = {
        "freshness": _component(None, ["link_velocity"], {"link_velocity": "not_provided"}),
        "familiarity": _component(67.0),
        "quality": _component(None, ["cwv_grade"], {"cwv_grade": "excluded_proxy"}),
    }
    view = ff_score_view(_row(readings, "insufficient_data", None, components), STAMP)
    assert view["total"] is None and view["status"] == "insufficient_data"
    velocity = next(i for i in view["inputs"] if i["name"] == "link_velocity")
    assert velocity["value"] is None and velocity["reason"] == "not_provided" and velocity["counted"] is False
    cwv = next(i for i in view["inputs"] if i["name"] == "cwv_grade")
    assert cwv["availability"] == "proxy" and cwv["counted"] is False
    assert view["componentDetails"]["freshness"]["missingInputs"] == ["link_velocity"]
    assert view["componentDetails"]["quality"]["missingReasons"] == {"cwv_grade": "excluded_proxy"}


def test_unavailable_input_never_carries_a_value():
    bad = _reading(0, "count", "unavailable", None, None, "not_provided")
    view = ff_score_view(_row(_readings(broken_links_count=bad)), STAMP)
    assert next(i for i in view["inputs"] if i["name"] == "broken_links_count")["value"] is None


def test_legacy_row_has_no_fabricated_inputs():
    row = SimpleNamespace(
        score_id="old", ff_score=55.0, status="legacy_estimated", formula_version="legacy",
        components={"freshness": 50, "familiarity": 60, "quality": 55}, inputs={"x": 1}, thresholds={},
    )
    view = ff_score_view(row, STAMP)
    assert view["legacyEstimated"] is True and "inputs" not in view
