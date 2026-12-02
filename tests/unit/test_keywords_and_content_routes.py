"""AL-14: честные поля ключевых слов и результата анализа контента (services/api_gateway/routes/protected/keywords_routes.py, content_routes.py, ТЗ §8.2, §9.2).

Запрос GSC проверяется на SQLite с присоединённой схемой `reporting_schema`: он использует только переносимый SQL.
"""
import datetime as dt
import types

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import GSCData
from services.api_gateway.routes.protected import content_routes as content
from services.api_gateway.routes.protected import keywords_routes as keywords
from services.api_gateway.routes.protected.common import _normalize_keyword_record

DAY = dt.date(2026, 11, 20)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    event.listen(engine, "connect", lambda conn, _: conn.execute("ATTACH DATABASE ':memory:' AS reporting_schema"))
    GSCData.__table__.create(engine)
    session = sessionmaker(engine)()
    yield session
    session.close()


def add(db, query, impressions, position, clicks=0, project="p1", day=DAY):
    db.add(GSCData(project_id=project, date=day, query=query, impressions=impressions, position=position, clicks=clicks))
    db.commit()


def test_search_position_is_weighted_by_impressions_and_volume_is_empty(db):
    add(db, "seo аудит", 900, 2.0, clicks=90)
    add(db, "seo аудит", 100, 12.0, clicks=1, day=dt.date(2026, 11, 21))
    row = keywords._search_keywords_from_gsc(db, "p1", "аудит")[0]
    assert row["position"] == 3.0 and row["impressions"] == 1000 and row["clicks"] == 91
    assert row["volume"] is None and row["volumeSource"] is None and row["impressionsScope"] == "stored_gsc_detail_rows"
    assert row["ctr"] == 0.091


def test_rows_without_position_do_not_distort_the_average(db):
    add(db, "запрос", 100, 4.0)
    add(db, "запрос", 900, None, day=dt.date(2026, 11, 21))
    assert keywords._search_keywords_from_gsc(db, "p1", "запрос")[0]["position"] == 4.0
    add(db, "только без позиции", 50, None)
    assert keywords._search_keywords_from_gsc(db, "p1", "только без")[0]["position"] is None


def test_search_is_scoped_to_the_project_and_orders_ties_deterministically(db):
    add(db, "общий запрос", 10, 1.0, project="other")
    add(db, "б запрос", 5, 1.0)
    add(db, "а запрос", 5, 1.0)
    assert [r["keyword"] for r in keywords._search_keywords_from_gsc(db, "p1", "запрос")] == ["а запрос", "б запрос"]


def test_lookup_returns_impressions_not_volume(db):
    add(db, "точный запрос", 40, 5.0, clicks=2)
    metrics = keywords._lookup_keyword_metrics_from_gsc(db, "p1", "точный запрос")
    assert metrics == {"impressions": 40, "position": 5.0, "clicks": 2} and "volume" not in metrics
    assert keywords._lookup_keyword_metrics_from_gsc(db, "p1", "нет такого") == {}
    assert keywords._lookup_keyword_metrics_from_gsc(db, "p1", "  ") == {}


@pytest.mark.parametrize("data,source", [
    ({"keyword": "a", "volume": 100, "volumeSource": "user_provided"}, "user_provided"),
    ({"keyword": "a", "volume": 100}, "legacy_unverified"), ({"keyword": "a"}, None),
])
def test_tracked_keyword_records_label_the_origin_of_volume(data, source):
    row = types.SimpleNamespace(event_data=data, id="e1", project_id="p1", created_at=None)
    assert _normalize_keyword_record(row)["volumeSource"] == source


# --- результат анализа контента ----------------------------------------------------------------

def result(**analysis):
    base = {"analysis_id": "a1", "keyword_coverage": {"status": "unavailable", "reason": "keywords_missing", "coverage": None},
            "content_gap": {"status": "unavailable", "reason": "reference_corpus_missing", "gap": None},
            "inputs": {"unavailable": ["keywords", "serp_top10_texts"], "reference": {}}}
    return content._semantic_analysis_to_content_result({**base, **analysis}, "один два три", "два")


def test_no_inputs_gives_no_score_no_uniqueness_and_a_reason():
    data = result()
    assert data["score"] is None and data["scoreStatus"] == "unavailable" and data["scoreReason"] == "keywords_missing"
    assert data["uniqueness"] is None and data["contentGap"]["gap"] is None
    assert data["wordCount"] == 3 and data["keywordDensity"] == 33.33
    assert [r["title"] for r in data["recommendations"]] == ["Нет эталонного корпуса"]


def test_available_coverage_becomes_the_score_and_gap_rows_are_exposed():
    data = result(
        keyword_coverage={"status": "ok", "coverage": 66.67, "present": ["a"], "missing": ["b"], "total": 3, "version": "coverage_v1"},
        content_gap={"status": "ok", "gap": 50.0, "missing_keywords": [{"phrase": "b", "reference_docs": 2, "reference_share": 1.0}]},
        inputs={"unavailable": [], "reference": {"provenance_complete": True}, "text_source": "content_text"},
    )
    assert data["score"] == 67 and data["referenceProvenanceComplete"] is True and data["textSource"] == "content_text"
    assert data["contentGap"]["missingKeywords"] == [{"phrase": "b", "referenceDocs": 2, "referenceShare": 1.0}]
    assert [i["title"] for i in data["issues"]] == ["Обнаружены пробелы в семантике"] and "b" in data["issues"][0]["description"]
    assert data["recommendations"][0]["title"] == "Улучшите покрытие ключевых слов"


@pytest.mark.parametrize("payload", [{}, {"keyword_coverage": None, "content_gap": "x", "inputs": []}])
def test_hostile_payload_shapes_do_not_crash(payload):
    data = content._semantic_analysis_to_content_result(payload, "", "")
    assert data["score"] is None and data["wordCount"] == 0 and data["keywordDensity"] == 0.0


def test_local_fallback_does_not_invent_uniqueness():
    assert content._local_content_analysis_result("текст", "", reason="down")["uniqueness"] is None


@pytest.mark.parametrize("value,expected", [(5, 5.0), (0, 0.0), (2.5, 2.5), (None, None), ("7", None), (True, None)])
def test_missing_history_score_stays_missing(value, expected):
    assert content._optional_float(value) == expected
