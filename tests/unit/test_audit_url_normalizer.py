"""AL-8: нормализация URL обхода, политика url-norm-v1 (services/audit_service/crawler/url_normalizer.py, ТЗ §7.1)."""
import random

import pytest

from services.audit_service.crawler.url_normalizer import (
    NORMALIZATION_VERSION,
    UrlNormalizationError,
    normalize_link,
    normalize_url,
)


def url_of(raw):
    return normalize_url(raw).url


def test_policy_version_is_fixed():
    assert NORMALIZATION_VERSION == "url-norm-v1"


@pytest.mark.parametrize("raw, expected, reasons", [
    ("https://example.com/a", "https://example.com/a", ()),
    ("HTTPS://Example.COM/a", "https://example.com/a", ("scheme_lowercased", "host_normalized")),
    ("https://example.com:443/a", "https://example.com/a", ("default_port_removed",)),
    ("http://example.com:80/", "http://example.com/", ("default_port_removed",)),
    ("https://example.com", "https://example.com/", ("empty_path_to_root",)),
    ("https://example.com/a#top", "https://example.com/a", ("fragment_removed",)),
    ("https://example.com/a#", "https://example.com/a", ("fragment_removed",)),
    ("https://example.com./a", "https://example.com/a", ("host_normalized",)),
    ("http://пример.рф/страница", "http://xn--e1afmkfd.xn--p1ai/%D1%81%D1%82%D1%80%D0%B0%D0%BD%D0%B8%D1%86%D0%B0",
     ("host_normalized", "escapes_normalized")),
    ("https://example.com/a b", "https://example.com/a%20b", ("escapes_normalized",)),
    ("https://example.com/%7euser", "https://example.com/~user", ("escapes_normalized",)),
    ("https://example.com/a%2fb", "https://example.com/a%2Fb", ("escapes_normalized",)),
    ("https://example.com/a/./b/../c", "https://example.com/a/c", ("dot_segments_resolved",)),
    ("https://example.com/a/b/..", "https://example.com/a/", ("dot_segments_resolved",)),
    ("https://example.com/../a", "https://example.com/a", ("dot_segments_resolved",)),
    ("https://example.com/a?q=ё", "https://example.com/a?q=%D1%91", ("escapes_normalized",)),
    ("https://example.com/a;jsessionid=AB12/c", "https://example.com/a/c", ("session_params_removed",)),
    ("https://[2001:db8::1]/a", "https://[2001:db8::1]/a", ()),
])
def test_normalization_and_reasons(raw, expected, reasons):
    result = normalize_url(raw)
    assert result.url == expected
    assert result.reasons == reasons
    assert result.original == raw


@pytest.mark.parametrize("raw", [
    "https://example.com/a",
    "https://example.com/A",
    "https://example.com/a/",
    "https://example.com/a//b",
    "https://example.com/a%2Fb",
    "https://example.com/a?b=1&a=2",
    "https://example.com/a?id=7",
    "https://example.com/a?utm=1&ref=home&source=x",
])
def test_distinct_pages_are_never_merged(raw):
    """Регистр пути, завершающий слеш, пустые сегменты, зарезервированные escape и значимые параметры сохраняются."""
    assert normalize_url(raw).url == raw.replace("%2f", "%2F")


def test_trailing_slash_and_case_make_three_different_pages():
    assert len({url_of("https://x.test/a"), url_of("https://x.test/a/"), url_of("https://x.test/A")}) == 3


def test_query_order_is_kept_because_it_can_matter():
    assert url_of("https://x.test/a?b=1&a=2") != url_of("https://x.test/a?a=2&b=1")


@pytest.mark.parametrize("raw, expected, removed", [
    ("https://x.test/a?utm_source=x&b=1", "https://x.test/a?b=1", True),
    ("https://x.test/a?UTM_Medium=x", "https://x.test/a", True),
    ("https://x.test/a?b=1&gclid=abc&c=2", "https://x.test/a?b=1&c=2", True),
    ("https://x.test/a?fbclid=1&yclid=2&msclkid=3", "https://x.test/a", True),
    ("https://x.test/a?PHPSESSID=abc&k=v", "https://x.test/a?k=v", True),
    ("https://x.test/a?%75tm_source=x", "https://x.test/a", True),
    ("https://x.test/a?utm=1", "https://x.test/a?utm=1", False),
    ("https://x.test/a?myutm_source=1", "https://x.test/a?myutm_source=1", False),
    ("https://x.test/a?ref=newsletter&sid=7", "https://x.test/a?ref=newsletter&sid=7", False),
    ("https://x.test/a?q=gclid", "https://x.test/a?q=gclid", False),
])
def test_only_listed_tracking_and_session_params_are_removed(raw, expected, removed):
    result = normalize_url(raw)
    assert result.url == expected
    assert ("tracking_params_removed" in result.reasons) is removed


def test_empty_pairs_in_query_are_left_alone():
    assert url_of("https://x.test/a?a=1&&b=2") == "https://x.test/a?a=1&&b=2"


@pytest.mark.parametrize("raw, code", [
    ("", "invalid_url"),
    ("   ", "invalid_url"),
    ("/relative/path", "scheme_not_allowed"),
    ("ftp://x.test/", "scheme_not_allowed"),
    ("javascript:alert(1)", "scheme_not_allowed"),
    ("https://user:pass@x.test/", "userinfo_not_allowed"),
    ("https://x.test:8080/", "port_not_allowed"),
    ("https://x.test/%zz", "invalid_escape"),
    ("https://x.test/a%", "invalid_escape"),
    ("https://x.test/a?q=%G1", "invalid_escape"),
    ("https://2130706433/", "host_blocked"),
    ("https://localhost/", "host_blocked"),
    ("https://x.test/\ud800", "invalid_characters"),
    ("https://x.test/" + "a" * 2100, "invalid_url"),
])
def test_unsafe_or_malformed_addresses_are_rejected_with_a_stable_code(raw, code):
    with pytest.raises(UrlNormalizationError) as caught:
        normalize_url(raw)
    assert caught.value.code == code


def test_non_string_input_is_rejected():
    with pytest.raises(UrlNormalizationError):
        normalize_url(None)  # type: ignore[arg-type]


@pytest.mark.parametrize("href, expected", [
    ("/b", "https://x.test/b"),
    ("b", "https://x.test/dir/b"),
    ("../up", "https://x.test/up"),
    ("?page=2", "https://x.test/dir/page?page=2"),
    ("#section", None),
    ("mailto:a@b.c", None),
    ("tel:+700000", None),
    ("javascript:void(0)", None),
    ("data:text/html,x", None),
    ("", None),
    ("   ", None),
    ("//cdn.x.test/lib", "https://cdn.x.test/lib"),
    ("https://x.test/c?utm_source=a", "https://x.test/c"),
    ("ftp://x.test/f", None),
    ("https://user@x.test/", None),
])
def test_links_are_resolved_against_the_page(href, expected):
    link = normalize_link("https://x.test/dir/page", href)
    assert (link.url if link else None) == expected


def test_idempotent_on_generated_addresses():
    """Нормализованный адрес при повторной нормализации не меняется и причин не даёт."""
    rng = random.Random(8)
    pieces = ["a", "B", "%7e", "%2F", "%41", "ё", " ", "..", ".", "", "x y", "q=1", "utm_source=z", "gclid=1", "k=%D1%91"]
    for _ in range(400):
        path = "/" + "/".join(rng.choice(pieces) for _ in range(rng.randint(0, 5)))
        query = "&".join(rng.choice(pieces[10:]) for _ in range(rng.randint(0, 3)))
        raw = f"HTTPS://Host{rng.randint(0, 3)}.TEST:443{path}" + (f"?{query}" if query else "") + rng.choice(["", "#f"])
        try:
            first = normalize_url(raw)
        except UrlNormalizationError:
            continue
        again = normalize_url(first.url)
        assert again.url == first.url, raw
        assert again.reasons == (), raw


def test_path_case_is_never_changed():
    for raw in ["https://x.test/CamelCase/Path", "https://x.test/UPPER?Key=Val", "https://x.test/%C3%89"]:
        assert normalize_url(raw).url.split("?")[0].replace("%c3", "%C3") == raw.split("?")[0].replace("%c3", "%C3")
