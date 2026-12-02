"""AL-14: основной текст и внутренние ссылки страниц для анализа Semantic (services/audit_service/page_evidence.py, ТЗ §9.2).

Проверяются `corpus_fields` и сборка событийного текста в `services/audit_service/main.py`; сеть и БД не нужны.
"""
import pytest

from services.audit_service import main as audit_main
from services.audit_service.page_evidence import MAX_PAGE_LINKS, MAX_PAGE_TEXT_CHARS, corpus_fields

HTML = """<html><head><title>T</title><meta name="Robots" content="index, NoIndex">
<link rel="canonical" href="/main"><script>var secret = 1;</script><style>.a{}</style></head>
<body><nav>меню</nav><main><h1>Заголовок</h1><p>Основной текст страницы.</p>
<a href="/a#x">A</a><a href="https://S.test/b">B</a><a href="https://other.test/c">C</a>
<a href="mailto:x@y.z">M</a><a href="javascript:void(0)">J</a><a href="/a">dup</a></main><footer>подвал</footer></body></html>"""


def fields(html=HTML, **page):
    return corpus_fields({"url": "https://s.test/p", "html": html, **page})


def test_main_text_excludes_scripts_styles_and_chrome_outside_main():
    result = fields()
    assert result["text"] == "Заголовок Основной текст страницы. A B C M J dup"
    assert "secret" not in result["text"] and "меню" not in result["text"] and "подвал" not in result["text"]


def test_links_are_same_site_absolute_deduped_without_fragments():
    assert fields()["links"] == ["https://s.test/a", "https://S.test/b"]


def test_links_resolve_against_final_url_and_are_capped():
    many = "".join(f'<a href="/p{i}">x</a>' for i in range(MAX_PAGE_LINKS + 20))
    assert len(fields(f"<body>{many}</body>")["links"]) == MAX_PAGE_LINKS
    assert fields('<body><a href="b">x</a></body>', final_url="https://s.test/dir/a")["links"] == ["https://s.test/dir/b"]


def test_noindex_and_canonical_are_read_from_head():
    result = fields()
    assert result["noindex"] is True and result["canonical"] == "https://s.test/main"
    plain = fields("<html><head></head><body>текст</body></html>")
    assert plain["noindex"] is False and plain["canonical"] is None


@pytest.mark.parametrize("page", [{}, {"html": ""}, {"html": None}, {"html": 5}])
def test_no_html_gives_no_fields_instead_of_empty_text(page):
    assert corpus_fields({"url": "https://s.test/", **page}) == {}


def test_text_is_bounded_and_truncation_is_reported():
    result = fields("<body>" + "слово " * 10_000 + "</body>")
    assert len(result["text"]) == MAX_PAGE_TEXT_CHARS and result["text_truncated"] is True
    assert fields("<body>коротко</body>")["text_truncated"] is False


def test_compact_pages_carry_text_and_links_but_not_html():
    compact = audit_main._compact_pages([{"url": "https://s.test/p", "status_code": 200, "html": HTML, "title": "T"}])[0]
    assert "html" not in compact and compact["text"].startswith("Заголовок") and compact["links"][0] == "https://s.test/a"


def test_content_snapshot_uses_page_text_and_never_findings():
    pages = audit_main._compact_pages([{"url": "https://s.test/p", "status_code": 200, "html": HTML, "title": "T"}])
    snapshot = audit_main._build_content_snapshot(pages)
    assert snapshot.startswith("Заголовок Основной текст") and "Отсутствует" not in snapshot


def test_content_snapshot_falls_back_to_meta_without_html():
    pages = audit_main._compact_pages([{"url": "https://s.test/", "title": "Заголовок", "description": "Описание", "h1": "Н1"}])
    assert audit_main._build_content_snapshot(pages) == "Заголовок\nОписание\nН1"
