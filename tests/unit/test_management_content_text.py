"""AL-14: текст страниц для семантического анализа в саге (services/management_service/orchestrator.py, ТЗ §9.2).

Находки аудита в контент не входят; берётся основной текст страницы, а без него title, description и h1.
"""
from services.management_service.orchestrator import OptimizationSaga

build = OptimizationSaga._build_content_text


def evidence(text):
    return {"snapshot": {"facts": {"text": text}}}


def test_main_text_wins_over_meta_and_findings_are_ignored():
    result = {"pages": [{"title": "T", "description": "D", "h1": "H", "text": "Основной текст"}],
              "findings": [{"message": "Отсутствует canonical"}]}
    assert build(result) == "Основной текст"


def test_text_from_sealed_evidence_is_used():
    assert build({"pages": [{"title": "T", "page_evidence": evidence("Текст из evidence")}]}) == "Текст из evidence"


def test_meta_fallback_without_text():
    assert build({"pages": [{"title": "T", "description": "D", "h1": "H"}]}) == "T\nD\nH"


def test_hostile_shapes_do_not_crash():
    bad = {"pages": [None, "x", {"page_evidence": "x"}, {"page_evidence": {"snapshot": {"facts": []}}}, {"text": 5}]}
    assert build(bad) == "" and build(None) == "" and build({}) == ""


def test_only_the_first_ten_pages_are_read():
    pages = [{"text": f"p{i}"} for i in range(12)]
    assert build({"pages": pages}).splitlines() == [f"p{i}" for i in range(10)]
