"""Детерминированный корпус для бенчмарка обхода (ТЗ §15.5, AL-12): 1000 HTML-страниц, глубина до 4.

Корпус строится только из числа страниц и версии: два запуска дают побайтово одинаковый сайт.
Версия меняется при любом изменении генерации; результаты бенчмарка привязаны к ней.
Структура: корень → 10 разделов → 10 подразделов в каждом → остальные страницы листьями (глубина 3).
Часть страниц намеренно содержит проблемы SEO, чтобы анализаторы выполняли реальную работу.
"""
from __future__ import annotations

import hashlib

from tests.fixtures.public_site import BASE, Resp, html_page

CORPUS_VERSION = "1"
DEFAULT_PAGES = 1000
SECTIONS = 10
SUBSECTIONS = 10
_LOREM = ("Подробный текст страницы каталога с описанием характеристик, условий доставки и гарантии. " * 40)


def page_paths(pages: int = DEFAULT_PAGES) -> list[str]:
    """Пути всех страниц в порядке создания; первый это корень."""
    if pages < 1:
        raise ValueError("pages must be >= 1")
    paths = ["/"]
    for s in range(SECTIONS):
        paths.append(f"/s{s}/")
    for s in range(SECTIONS):
        for u in range(SUBSECTIONS):
            paths.append(f"/s{s}/u{u}/")
    leaf = 0
    while len(paths) < pages:
        s, u = leaf % SECTIONS, (leaf // SECTIONS) % SUBSECTIONS
        paths.append(f"/s{s}/u{u}/p{leaf}")
        leaf += 1
    return paths[:pages]


def parent_of(path: str) -> str:
    if path == "/":
        raise ValueError("root has no parent")
    if path.endswith("/"):
        return path[:-1].rsplit("/", 1)[0] + "/"
    return path.rsplit("/", 1)[0] + "/"


def build_site(pages: int = DEFAULT_PAGES) -> dict[str, Resp]:
    paths = page_paths(pages)
    by_parent: dict[str, list[str]] = {}
    for path in paths[1:]:
        by_parent.setdefault(parent_of(path), []).append(path)
    site: dict[str, Resp] = {
        "/robots.txt": Resp(body="User-agent: *\nDisallow: /private\n", headers={"content-type": "text/plain"}),
    }
    for index, path in enumerate(paths):
        digest = hashlib.sha256(f"{CORPUS_VERSION}:{path}".encode()).hexdigest()
        title = f"Страница {index}" if index % 25 else "Дубликат заголовка"
        site[path] = Resp(body=html_page(
            title=title,
            description=None if index % 17 == 0 else f"Описание страницы {index}, достаточно длинное для проверки длины в поисковой выдаче.",
            h1s=() if index % 31 == 0 else (f"Заголовок {index}",),
            canonical=f"{BASE}{path}",
            links=by_parent.get(path, []) + ["/"],
            extra=f"<p>{digest}</p><p>{_LOREM}</p>",
        ))
    return site
