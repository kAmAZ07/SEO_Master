"""AL-14: HTTP-слой анализа и перелинковки, событие CrawlCompleted и чтение FF-Score (services/semantic_service/, ТЗ §9.2).

Без сети и БД: сессия подменена, результат анализа проверяется вместе со строкой, которая пишется в таблицу.
"""
import asyncio
import contextlib

import pytest
from fastapi.testclient import TestClient

from services.semantic_service import main
from services.semantic_service.analysis import pipeline
from services.semantic_service.events import crawl_completed_handler
from services.semantic_service.scoring import assemble
from services.semantic_service.scoring.assemble import StoredAnalysis

URL = "https://s.test/"
REF_OK = {"text": "seo аудит сайта цены", "url": "https://c.test/a", "fetched_at": "2026-11-30", "license": "permitted"}


class Recorder:
    def __init__(self):
        self.rows, self.commits = [], 0

    def add(self, row):
        self.rows.append(row)

    async def commit(self):
        self.commits += 1


@pytest.fixture()
def recorder(monkeypatch):
    rec = Recorder()

    @contextlib.asynccontextmanager
    async def fake_session():
        yield rec

    monkeypatch.setattr(pipeline, "get_session", fake_session)
    return rec


@pytest.fixture()
def client():
    return TestClient(main.app)


def analyze(client, **body):
    return client.post("/semantic/analyze", json={"root_url": URL, "project_id": "p1", **body})


def test_full_analysis_with_reference_corpus_is_stored_without_texts(client, recorder):
    response = analyze(client, content_text="seo аудит сайта", keywords=["seo аудит", "цены"], reference_corpus=[REF_OK])
    data = response.json()
    assert response.status_code == 200
    assert data["keyword_coverage"]["coverage"] == 50.0 and data["content_gap"]["status"] == "ok"
    assert data["semantic_distance"]["status"] == "ok" and data["inputs"]["unavailable"] == []
    assert data["inputs"]["reference"]["provenance_complete"] is True and data["inputs"]["text_source"] == "content_text"
    assert data["keyword_suggestions"]["frequency_source"] is None
    row = recorder.rows[0]
    assert recorder.commits == 1 and row.content_gap["gap"] == data["content_gap"]["gap"]
    assert "цены" not in str(row.inputs["reference"])


def test_analysis_without_reference_or_keywords_reports_absence_not_numbers(client, recorder):
    data = analyze(client, content_text="seo аудит сайта").json()
    assert data["content_gap"]["gap"] is None and data["semantic_distance"]["semantic_distance"] is None
    assert data["keyword_coverage"]["coverage"] is None
    assert data["inputs"]["unavailable"] == ["keywords", "serp_top10_texts"]


def test_legacy_serp_texts_still_work_but_are_marked(client, recorder):
    data = analyze(client, content_text="seo аудит", keywords=["seo"], serp_top10_texts=["seo аудит текст"]).json()
    assert data["inputs"]["reference"]["origin"] == "serp_top10_texts_legacy"
    assert data["inputs"]["reference"]["provenance_complete"] is False and data["semantic_distance"]["n"] == 1


def test_page_text_is_preferred_over_meta_and_meta_only_is_labelled(client, recorder):
    pages = [{"title": "Заголовок", "description": "Описание", "text": "Основной текст страницы"}]
    assert analyze(client, pages=pages).json()["inputs"]["text_source"] == "pages_text"
    meta = analyze(client, pages=[{"title": "Заголовок"}]).json()
    assert meta["inputs"]["text_source"] == "pages_meta_only"
    assert analyze(client).json()["inputs"]["unavailable"][-1] == "target_text"


@pytest.mark.parametrize("body", [
    {"reference_corpus": [{"text": "x"}] * 51}, {"keywords": ["a"] * 501}, {"serp_top10_texts": ["x"] * 51},
    {"keyword_source": "volume_api"}, {"reference_corpus": [{"url": "https://a.test"}]},
])
def test_request_limits_are_enforced(client, recorder, body):
    assert analyze(client, **body).status_code == 422


def test_gsc_keyword_source_is_a_label_not_a_volume(client, recorder):
    data = analyze(client, content_text="запрос один", keywords=["запрос один"], keyword_source="gsc_queries").json()
    assert data["inputs"]["keywords"]["source"] == "gsc_queries"
    assert "volume" not in str(data["keyword_suggestions"])


# --- перелинковка ------------------------------------------------------------------------------

def page(path, **fields):
    return {"url": f"https://s.test{path}", "status_code": 200, **fields}


def test_internal_links_endpoint_returns_manual_suggestions(client):
    body = {"root_url": URL, "pages": [page("/", text="Мы делаем SEO аудит сайта"), page("/a", h1="SEO аудит сайта")]}
    data = client.post("/semantic/internal-links", json=body).json()
    assert data["status"] == "ok" and data["suggestions"][0]["execution_mode"] == "manual"


@pytest.mark.parametrize("body", [
    {"root_url": "not a url", "pages": []}, {"root_url": URL, "pages": [page("/")] * 201},
    {"root_url": URL, "pages": [{"url": "https://s.test/", "links": ["x"] * 501}]},
    {"root_url": URL, "pages": [{"url": "https://s.test/", "text": "x" * 50_001}]},
])
def test_internal_links_limits(client, body):
    assert client.post("/semantic/internal-links", json=body).status_code == 422


def test_internal_links_with_too_few_pages_is_unavailable_not_an_error(client):
    data = client.post("/semantic/internal-links", json={"root_url": URL, "pages": [page("/")]}).json()
    assert data["status"] == "unavailable" and data["suggestions"] == []


# --- событие -----------------------------------------------------------------------------------

def test_crawl_completed_event_uses_page_text_and_reference_and_stays_idempotent():
    rec = Recorder()
    event = {"event_name": "CrawlCompleted", "event_id": "e1", "payload": {
        "project_id": "p1", "root_url": URL, "mode": "full",
        "pages": [{"title": "T", "text": "Основной текст страницы про аудит"}],
        "keywords": ["аудит"], "reference_corpus": [REF_OK]}}
    asyncio.run(crawl_completed_handler._handle_event(rec, event))
    asyncio.run(crawl_completed_handler._handle_event(rec, event))
    first, second = rec.rows
    assert first.analysis_id == second.analysis_id == "analysis-e1"
    assert first.inputs["text_source"] == "pages_text" and first.keyword_coverage["coverage"] == 100.0


# --- чтение результата в FF-Score ----------------------------------------------------------------

def stored(analysis):
    return StoredAnalysis(semantic_distance=analysis["semantic_distance"], keyword_coverage=analysis["keyword_coverage"])


def test_ff_score_reads_new_unavailable_reasons_instead_of_placeholders():
    result = pipeline.analyze_content(root_url=URL, content_text="", keywords=["a"], reference_corpus=[REF_OK])
    readings = assemble._semantic_distance(stored(result)), assemble._keyword_coverage(stored(result))
    assert [r.reason for r in readings] == ["target_text_missing", "target_text_missing"]
    assert all(r.value is None for r in readings)
    ok = pipeline.analyze_content(root_url=URL, content_text="seo аудит", keywords=["seo"], reference_corpus=[REF_OK])
    assert assemble._semantic_distance(stored(ok)).value is not None and assemble._keyword_coverage(stored(ok)).value == 100.0
