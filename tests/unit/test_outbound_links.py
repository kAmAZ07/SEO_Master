"""AL-9: аудит исходящих ссылок и честный ответ по входящим (services/api_gateway/routes/protected/backlinks_routes.py, ТЗ §14.4).

Сеть не используется: страница отдаётся через httpx.MockTransport.
"""
import asyncio

import httpx
import pytest

from services.api_gateway.routes.protected import backlinks_routes as routes

PAGE = "https://site.example/page"


def _scan(monkeypatch, html, status=200):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda request: httpx.Response(status, text=html))
        return real(*args, **kwargs)

    monkeypatch.setattr(routes.httpx, "AsyncClient", factory)
    return asyncio.run(routes._analyze_outbound_links(PAGE))


def test_outbound_rows_do_not_look_like_inbound_links(monkeypatch):
    html = (
        '<a href="https://other.example/a" rel="nofollow">Other</a>'
        '<a href="https://www.site.example/own">own</a><a href="/relative">r</a>'
        '<a href="https://other.example/a">dup</a>'
    )
    result = _scan(monkeypatch, html)
    assert result["scope"] == "outbound" and result["source"] == "live_html_scan"
    assert result["truncated"] is False
    assert len(result["items"]) == 1
    row = result["items"][0]
    assert row["href"] == "https://other.example/a" and row["pageUrl"] == PAGE
    assert row["type"] == "nofollow"
    assert not {"sourceUrl", "targetUrl", "domainAuthority"} & set(row)


def test_truncation_is_reported_instead_of_hidden(monkeypatch):
    html = "".join(f'<a href="https://e{i}.example/">x</a>' for i in range(routes.OUTBOUND_LINK_LIMIT + 1))
    result = _scan(monkeypatch, html)
    assert len(result["items"]) == routes.OUTBOUND_LINK_LIMIT
    assert result["truncated"] is True


def test_exactly_at_limit_is_not_truncated(monkeypatch):
    html = "".join(f'<a href="https://e{i}.example/">x</a>' for i in range(routes.OUTBOUND_LINK_LIMIT))
    assert _scan(monkeypatch, html)["truncated"] is False


def test_failed_page_load_raises(monkeypatch):
    with pytest.raises(httpx.HTTPStatusError):
        _scan(monkeypatch, "", status=500)


def test_inbound_without_source_is_not_configured_not_an_empty_success():
    envelope = routes._backlinks_envelope([])
    assert envelope == {"status": "not_configured", "reason": "no_inbound_link_source", "coverage": None, "items": []}


def test_inbound_rows_carry_stated_coverage():
    envelope = routes._backlinks_envelope([{"id": "1"}])
    assert envelope["status"] == "partial" and envelope["coverage"] == "source_defined_partial"
    assert envelope["items"] == [{"id": "1"}]
