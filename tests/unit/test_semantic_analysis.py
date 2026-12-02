"""AL-14: ключевые слова, покрытие, эталонный корпус, Content Gap и внутренняя перелинковка (services/semantic_service/analysis/, ТЗ §9.2).

Чистые функции без сети и БД. Контрольные примеры посчитаны вручную и закреплены версиями методов.
"""
import time

import pytest

from services.semantic_service.analysis import internal_links as il
from services.semantic_service.analysis.content_gap import analyze_content_gap
from services.semantic_service.analysis.keyword_coverage import (
    count_phrase,
    keyword_coverage,
)
from services.semantic_service.analysis.keywords import (
    extract_keywords,
    import_keywords,
)
from services.semantic_service.analysis.reference_corpus import (
    MAX_ITEMS,
    prepare_reference,
)
from services.semantic_service.analysis.semantic_distance import serp_minus_10_distance
from services.semantic_service.analysis.text import normalize, tokens

FULL = {"url": "https://a.test/p", "fetched_at": "2026-11-30", "license": "provided_by_user_with_permission"}


def ref(*texts, **extra):
    return prepare_reference([{"text": t, **extra} for t in texts])


# --- нормализация и токены ---------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("Ёлка", ["елка"]), ("SEO-аудит", ["seo", "аудит"]), ("ﬁnance", ["finance"]), ("  A  b\n", ["a", "b"]),
    ("", []), (None, []), (123, []), ("!!! ???", []),
])
def test_tokens_follow_text_norm_v1(raw, expected):
    assert tokens(raw) == expected


@pytest.mark.parametrize("raw", ["Ёлка ФИНАНС", "ﬁnance Ё", "plain"])
def test_normalize_is_idempotent(raw):
    assert normalize(normalize(raw)) == normalize(raw)


def test_hostile_long_text_is_processed_quickly_and_bounded():
    started = time.monotonic()
    assert len(tokens("a" * 500_000)) == 1
    assert len(tokens("слово " * 100_000)) <= 33_400
    assert time.monotonic() - started < 2


# --- импорт и извлечение -------------------------------------------------------------------------

def test_import_dedupes_by_tokens_and_reports_rejections():
    result = import_keywords(["SEO аудит", "seo-аудит", "", None, "x" * 130, "a b c d e f g h i"])
    assert [p["phrase"] for p in result["phrases"]] == ["SEO аудит"]
    assert result["duplicates"] == 1
    assert {r["reason"] for r in result["rejected"]} == {"empty_or_not_text", "too_long", "too_many_words"}


@pytest.mark.parametrize("value", ["abc", 5, {"a": "b"}, object()])
def test_non_list_inputs_are_ignored_not_iterated_character_by_character(value):
    assert import_keywords(value)["phrases"] == []
    assert prepare_reference(value, value).origin == "none"


def test_import_limit_and_unknown_source():
    result = import_keywords([f"фраза {i}" for i in range(250)])
    assert len(result["phrases"]) == 200 and result["truncated"] is True
    with pytest.raises(ValueError, match="keyword_source_unsupported"):
        import_keywords(["a"], source="volume_api")
    assert import_keywords(None)["phrases"] == []


TEXT = ("SEO аудит сайта помогает найти ошибки. SEO аудит сайта делает специалист. "
        "Интернет-магазин шин. Интернет магазин шин. Один раз упомянуто редкое слово.")


def test_extraction_control_example_and_no_volume():
    result = extract_keywords(TEXT)
    assert [(p["phrase"], p["occurrences"]) for p in result["phrases"]] == [("seo аудит сайта", 2), ("интернет магазин шин", 2)]
    assert result["version"] == "kw_extract_v1" and result["frequency_source"] is None
    assert "volume" not in result and all("volume" not in p for p in result["phrases"])


def test_extraction_is_deterministic_and_respects_params():
    assert extract_keywords(TEXT) == extract_keywords(TEXT)
    assert extract_keywords(TEXT, min_count=3)["phrases"] == []
    assert len(extract_keywords("слово слово " * 5 + "дело дело " * 5, top_n=1)["phrases"]) == 1


def test_extraction_has_no_stopword_edges_or_numbers_only():
    phrases = extract_keywords("для сайт для сайт 2024 2024 при сайт при сайт")["phrases"]
    assert [p["phrase"] for p in phrases] == ["сайт"]


def test_extraction_scales_on_large_text():
    started = time.monotonic()
    extract_keywords(" ".join(f"слово{i % 3000} раз{i % 777}" for i in range(30_000)))
    assert time.monotonic() - started < 5


# --- покрытие ------------------------------------------------------------------------------------

def test_coverage_control_example():
    result = keyword_coverage(TEXT, ["SEO аудит", "интернет-магазин", "цены"])
    assert result["coverage"] == 66.67 and result["present"] == ["SEO аудит", "интернет-магазин"]
    assert result["missing"] == ["цены"] and result["total"] == 3 and result["status"] == "ok"
    assert [i["count"] for i in result["items"]] == [2, 2, 0]


@pytest.mark.parametrize("text,keywords,reason", [
    ("текст", [], "keywords_missing"), ("текст", None, "keywords_missing"),
    ("", ["фраза"], "target_text_missing"), (None, ["фраза"], "target_text_missing"), ("!!!", ["фраза"], "target_text_missing"),
])
def test_coverage_without_inputs_is_unavailable_not_zero(text, keywords, reason):
    result = keyword_coverage(text, keywords)
    assert result["coverage"] is None and result["status"] == "unavailable" and result["reason"] == reason


@pytest.mark.parametrize("text,phrase,expected", [
    ("аудитория сайта", "аудит", 0), ("аудита нет", "аудит", 0), ("Аудит АУДИТ", "аудит", 2),
    ("ёлка", "елка", 1), ("a a a", "a a", 1), ("a b", "a b c", 0),
])
def test_phrase_matching_rules(text, phrase, expected):
    assert count_phrase(tokens(text), tokens(phrase)) == expected


# --- эталонный корпус ----------------------------------------------------------------------------

def test_reference_with_full_provenance_is_complete():
    corpus = ref("один текст", "другой текст", **FULL)
    assert corpus.origin == "reference_corpus" and corpus.provenance_complete is True
    assert len(corpus.items) == 2 and all(i["provenance_complete"] for i in corpus.items)
    assert corpus.meta()["provenance_complete"] is True


def test_provenance_requires_url_date_and_license():
    corpus = prepare_reference([{"text": "a b", **FULL}, {"text": "c d", "url": FULL["url"]}])
    flags = [i["provenance_complete"] for i in corpus.items]
    assert flags == [True, False] and corpus.provenance_complete is False


@pytest.mark.parametrize("override", [
    {"url": "ftp://a.test/"}, {"url": "javascript:alert(1)"}, {"fetched_at": "вчера"}, {"license": ""},
    {"license": "x" * 201}, {"license": 5},
])
def test_invalid_provenance_fields_are_not_complete(override):
    item = prepare_reference([{"text": "a b", **{**FULL, **override}}]).items[0]
    assert item["provenance_complete"] is False


def test_legacy_serp_texts_are_accepted_but_marked_without_provenance():
    corpus = prepare_reference(None, ["один", "два"])
    assert corpus.origin == "serp_top10_texts_legacy" and corpus.provenance_complete is False and len(corpus.items) == 2


def test_explicit_reference_beats_legacy_and_empty_is_none():
    assert prepare_reference([{"text": "новый"}], ["старый"]).origin == "reference_corpus"
    empty = prepare_reference([], [])
    assert empty.origin == "none" and not empty.token_lists


def test_reference_rejects_duplicates_empty_and_oversized_and_caps_items():
    texts = [{"text": "Один"}, {"text": "один"}, {"text": " "}, {"text": 5}, {"text": "x" * 100_001}]
    corpus = prepare_reference(texts)
    assert len(corpus.items) == 1 and corpus.duplicates == 1
    assert {r["reason"] for r in corpus.rejected} == {"text_missing", "text_too_long"}
    many = prepare_reference([{"text": f"текст {i}"} for i in range(MAX_ITEMS + 3)])
    assert len(many.items) == MAX_ITEMS and many.truncated is True


def test_reference_meta_does_not_carry_texts():
    meta = ref("секретный текст конкурента", **FULL).meta()
    assert "секретный" not in str(meta)


# --- расстояние ----------------------------------------------------------------------------------

def test_distance_control_examples():
    two = ref("seo аудит сайта цены", "seo аудит цены тарифы")
    result = serp_minus_10_distance("seo аудит сайта", two)
    assert (result["semantic_distance"], result["similarity_avg"], result["similarity_min"], result["n"]) == (32.16, 0.7217, 0.5774, 2)
    assert serp_minus_10_distance("a b c", ref("a b c"))["semantic_distance"] == 0.0
    assert serp_minus_10_distance("a b", ref("x y"))["semantic_distance"] == 100.0
    assert result["version"] == "tf_cosine_v1" and result["params"] == {"top_n_reference": 10, "weight_avg": 0.7, "weight_min": 0.3}


@pytest.mark.parametrize("target,corpus,reason", [
    ("текст", prepare_reference(), "reference_corpus_missing"), ("", ref("a b"), "target_text_missing"),
])
def test_distance_without_inputs_is_none_not_100(target, corpus, reason):
    result = serp_minus_10_distance(target, corpus)
    assert result["semantic_distance"] is None and result["status"] == "unavailable" and result["reason"] == reason


def test_distance_uses_at_most_ten_references():
    assert serp_minus_10_distance("a b", ref(*[f"a b w{i}" for i in range(12)]))["n"] == 10


# --- Content Gap ---------------------------------------------------------------------------------

def gap(target="seo аудит сайта", corpus=None, keywords=("seo аудит", "цены", "тарифы")):
    return analyze_content_gap(target, corpus or ref("seo аудит сайта цены", "seo аудит цены тарифы"), list(keywords))


def test_gap_control_example_orders_missing_by_reference_share():
    result = gap()
    assert result["gap"] == 50.0 and result["avg_serp_coverage"] == 83.33 and result["status"] == "ok"
    assert [(m["phrase"], m["reference_docs"], m["reference_share"]) for m in result["missing_keywords"]] == [
        ("цены", 2, 1.0), ("тарифы", 1, 0.5)]
    assert result["target_coverage"]["coverage"] == 33.33
    assert result["explanation"]["reference_docs"] == 2 and result["explanation"]["provenance_complete"] is False
    assert len(result["suggestions"]) == 2


def test_gap_keeps_legacy_keys():
    assert {"target_coverage", "avg_serp_coverage", "gap", "suggestions"} <= set(gap())


@pytest.mark.parametrize("kwargs,reason", [
    ({"corpus": prepare_reference()}, "reference_corpus_missing"),
    ({"keywords": ()}, "keywords_missing"),
    ({"target": ""}, "target_text_missing"),
])
def test_gap_without_inputs_is_unavailable_not_zero(kwargs, reason):
    result = gap(**kwargs)
    assert result["gap"] is None and result["status"] == "unavailable" and result["reason"] == reason
    assert result["missing_keywords"] == [] and result["avg_serp_coverage"] is None


def test_gap_is_never_negative_and_no_gap_gives_no_suggestions():
    result = gap(target="seo аудит сайта цены тарифы", keywords=("seo аудит", "цены"))
    assert result["gap"] == 0.0 and result["missing_keywords"] == [] and result["suggestions"] == []


# --- внутренняя перелинковка ---------------------------------------------------------------------

ROOT = "https://s.test/"


def page(path, **fields):
    return {"url": f"https://s.test{path}", "status_code": 200, "title": "", "text": "", "links": [], **fields}


BASE = [
    page("/", text="Мы делаем SEO аудит сайта. " + "заполнитель " * 25 + "Мы организуем доставка шин по России"),
    page("/audit", title="SEO аудит сайта | Сайт", h1="SEO аудит сайта", text="другое"),
    page("/delivery", title="Доставка шин — условия | Сайт", text="прочее"),
]


def links(pages, **kw):
    return il.suggest_internal_links(pages, ROOT, **kw)


def test_links_control_example_is_manual_and_explained():
    result = links(BASE)
    assert result["status"] == "ok" and result["version"] == "internal_links_v1"
    first = result["suggestions"][0]
    assert (first["source_url"], first["target_url"], first["anchor"]) == ("https://s.test/", "https://s.test/audit", "seo аудит сайта")
    assert first["phrase_origin"] == "h1" and first["execution_mode"] == "manual"
    assert first["manual_reason"] == "cms_plugin_has_no_internal_link_write" and "seo аудит сайта" in first["context"]
    assert {s["target_url"] for s in result["suggestions"]} == {"https://s.test/audit", "https://s.test/delivery"}


def test_links_do_not_match_other_word_forms():
    pages = [page("/", text="Мы организуем доставку шин"), BASE[2]]
    assert links(pages)["suggestions"] == []


def test_links_are_deterministic_and_input_order_independent():
    assert links(BASE) == links(list(reversed(BASE)))


@pytest.mark.parametrize("override,reason", [
    ({"status_code": 404}, "status_not_200"), ({"status_code": 301}, "status_not_200"), ({"status_code": None}, "status_not_200"),
    ({"noindex": True}, "noindex"), ({"canonical": "https://s.test/other"}, "non_canonical"),
    ({"url": "https://evil.test/audit"}, "outside_project_origin"), ({"url": "javascript:alert(1)"}, "url_invalid"),
])
def test_ineligible_pages_never_become_targets(override, reason):
    pages = [BASE[0], {**BASE[1], **override}, BASE[2]]
    result = links(pages)
    assert all(s["target_url"] != "https://s.test/audit" for s in result["suggestions"])
    assert reason in {r["reason"] for r in result["rejected_pages"]}


def test_forbidden_and_self_and_existing_and_duplicate_are_excluded():
    assert all(s["target_url"] != "https://s.test/audit" for s in links(BASE, forbidden_urls=["https://s.test/audit#x"])["suggestions"])
    own = [page("/audit", title="SEO аудит сайта", h1="SEO аудит сайта", text="SEO аудит сайта"), BASE[2]]
    assert links(own)["suggestions"] == []
    linked = [{**BASE[0], "links": ["https://S.test/audit#top"]}, BASE[1], BASE[2]]
    assert all(s["target_url"] != "https://s.test/audit" for s in links(linked)["suggestions"])
    duplicated = links(BASE + [BASE[1]])
    assert "duplicate_page" in {r["reason"] for r in duplicated["rejected_pages"]}


def test_per_source_limit_and_minimum_distance():
    targets = [page(f"/t{i}", h1=f"тема номер{i} слово") for i in range(6)]
    text = " ".join(f"тема номер{i} слово " + "заполнитель " * 25 for i in range(6))
    result = links([page("/src", text=text)] + targets)
    mine = [s for s in result["suggestions"] if s["source_url"] == "https://s.test/src"]
    assert len(mine) == il.MAX_PER_SOURCE
    positions = sorted(s["position"]["token_index"] for s in mine)
    assert all(b - a >= il.MIN_GAP_TOKENS for a, b in zip(positions, positions[1:], strict=False))
    adjacent = links([page("/src", text="тема номер0 слово тема номер1 слово")] + targets[:2])
    assert len(adjacent["suggestions"]) == 1


def test_total_limit_is_reported():
    pages = [page(f"/p{i}", h1=f"уникальная тема{i} раздел", text=" ".join(f"уникальная тема{j} раздел" for j in range(60)))
             for i in range(60)]
    result = links(pages)
    assert len(result["suggestions"]) == il.MAX_TOTAL and result["truncated"] is True


@pytest.mark.parametrize("pages,root,reason", [
    (None, ROOT, "fewer_than_two_eligible_pages"), ([BASE[0]], ROOT, "fewer_than_two_eligible_pages"),
    ([None, "x", 5], ROOT, "fewer_than_two_eligible_pages"), (BASE, "ftp://s.test", "root_url_invalid"),
    (BASE, None, "root_url_invalid"),
])
def test_links_unavailable_states(pages, root, reason):
    result = il.suggest_internal_links(pages, root)
    assert result["status"] == "unavailable" and result["reason"] == reason and result["suggestions"] == []


@pytest.mark.parametrize("raw,expected", [
    ("HTTPS://S.Test:443/a#frag", "https://s.test/a"), ("http://s.test:8080", "http://s.test:8080/"),
    ("https://s.test/a?x=1#y", "https://s.test/a?x=1"), ("ftp://s.test/", None), ("//s.test/", None),
    ("javascript:alert(1)", None), (None, None), (5, None),
])
def test_canonical_url(raw, expected):
    assert il.canonical_url(raw) == expected
