"""Нормализация URL для обхода (ТЗ REQ-CRAWL §7.1, политика `url-norm-v1`).

Одна функция служит для seed, ссылок страниц и итоговых адресов после редиректов, поэтому
эквивалентные записи одной страницы дедуплицируются одинаково. Правило: сливать только то, что
эквивалентно по RFC 3986/WHATWG, и не сливать то, что может быть разными страницами.

Что приводится к одному виду:
- схема и хост (регистр, IDNA, точка в конце), порт по умолчанию, фрагмент;
- запись `%xx`: регистр hex-цифр, расшифровка незарезервированных символов, кодирование
  небезопасных и не-ASCII символов в UTF-8;
- сегменты `.` и `..` пути;
- параметры отслеживания и сессий из списка ниже (только он, и только в этой версии политики).

Что не трогается: регистр пути и query, `/a` и `/a/`, порядок и значения прочих параметров,
зарезервированные escape (`%2F`), пустые сегменты (`//`).

Версию политики нужно менять при любом изменении списков или правил: результаты обхода хранят
исходный адрес и причины, поэтому изменение объяснимо.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

from shared.netpolicy import NetPolicy, NetPolicyError, parse_target

NORMALIZATION_VERSION = "url-norm-v1"

TRACKING_PARAM_PREFIXES = ("utm_",)
TRACKING_PARAMS = frozenset({
    "gclid", "gclsrc", "dclid", "gbraid", "wbraid", "fbclid", "msclkid", "yclid", "ysclid", "_openstat",
    "_ga", "_gl", "mc_cid", "mc_eid", "igshid", "twclid", "ttclid",
})
SESSION_PARAMS = frozenset({"phpsessid", "jsessionid"})

_POLICY = NetPolicy()
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_PATH_ENCODE = frozenset('"<>`{}')
_QUERY_ENCODE = frozenset('"<>')
_HEX_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_PATH_SESSION = re.compile(r";(?:" + "|".join(sorted(SESSION_PARAMS)) + r")=[^/?;]*", re.IGNORECASE)
_SKIPPED_SCHEMES = ("mailto:", "tel:", "javascript:", "data:", "#")


class UrlNormalizationError(ValueError):
    """Адрес не может быть нормализован. `code` стабилен и годится для счётчиков и тестов."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class NormalizedUrl:
    original: str  # адрес в том виде, в каком его нашли (после склейки с базой)
    url: str
    reasons: tuple[str, ...] = ()  # почему `url` считается эквивалентом `original`

    @property
    def changed(self) -> bool:
        return self.url != self.original


def _normalize_escapes(text: str, extra_encoded: frozenset[str]) -> str:
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "%":
            match = _HEX_ESCAPE.match(text, index)
            if match is None:
                raise UrlNormalizationError("invalid_escape")
            decoded = chr(int(match.group(1), 16))
            out.append(decoded if decoded in _UNRESERVED else "%" + match.group(1).upper())
            index += 3
            continue
        if ord(char) <= 0x20 or ord(char) >= 0x7F or char in extra_encoded:
            try:
                out.extend(f"%{byte:02X}" for byte in char.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise UrlNormalizationError("invalid_characters") from exc
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _remove_dot_segments(path: str) -> str:
    parts = path.split("/")
    stack: list[str] = []
    for position, segment in enumerate(parts[1:], start=1):
        is_last = position == len(parts) - 1
        if segment == ".":
            if is_last:
                stack.append("")
        elif segment == "..":
            if stack:
                stack.pop()
            if is_last:
                stack.append("")
        else:
            stack.append(segment)
    return "/" + "/".join(stack)


def _is_removable_param(pair: str) -> bool:
    name = unquote(pair.split("=", 1)[0]).lower()
    return name in TRACKING_PARAMS or name in SESSION_PARAMS or name.startswith(TRACKING_PARAM_PREFIXES)


def _clean_query(query: str) -> tuple[str, bool]:
    pairs = query.split("&")
    kept = [pair for pair in pairs if not _is_removable_param(pair)]
    return "&".join(kept), len(kept) != len(pairs)


def _raw_scheme(url: str) -> str:
    return url.split(":", 1)[0]


def _raw_host_and_port(netloc: str) -> tuple[str, str | None]:
    if netloc.startswith("["):
        host, _, rest = netloc.partition("]")
        return host + "]", rest[1:] if rest.startswith(":") else None
    host, _, port = netloc.partition(":")
    return host, port or None


def _host_reasons(url: str, parts, target) -> list[str]:
    reasons = []
    if _raw_scheme(url) != target.scheme:
        reasons.append("scheme_lowercased")
    raw_host, raw_port = _raw_host_and_port(parts.netloc)
    shown_host = f"[{target.host}]" if ":" in target.host else target.host
    if raw_host != shown_host:
        reasons.append("host_normalized")
    default = 443 if target.scheme == "https" else 80
    if raw_port is not None and raw_port.isdigit() and int(raw_port) == default:
        reasons.append("default_port_removed")
    return reasons


def _rebuild(target, path: str, query: str) -> str:
    default = 443 if target.scheme == "https" else 80
    host = f"[{target.host}]" if ":" in target.host else target.host
    netloc = host if target.port == default else f"{host}:{target.port}"
    return f"{target.scheme}://{netloc}{path}" + (f"?{query}" if query else "")


def _split_target(original: str):
    try:
        parts = urlsplit(original)
        # Пробелы и не-ASCII в пути кодируются ниже; для проверки хоста их нужно убрать из рассмотрения.
        return parts, parse_target(f"{parts.scheme}://{parts.netloc}/", _POLICY)
    except (ValueError, NetPolicyError) as exc:
        raise UrlNormalizationError(getattr(exc, "code", "invalid_url")) from exc


def _path_and_query(parts) -> tuple[str, str, list[str]]:
    """Нормализованные путь и запрос и причины правок, в порядке, зафиксированном политикой."""
    path = _PATH_SESSION.sub("", parts.path)
    escaped_path = _normalize_escapes(path or "/", _PATH_ENCODE)
    resolved = _remove_dot_segments(escaped_path)
    query = _normalize_escapes(parts.query, _QUERY_ENCODE)
    cleaned, tracking_removed = _clean_query(query) if query else (query, False)
    checks = (
        (escaped_path != (path or "/") or query != parts.query, "escapes_normalized"),
        (path != parts.path, "session_params_removed"),
        (resolved != escaped_path, "dot_segments_resolved"),
        (tracking_removed, "tracking_params_removed"),
        (not parts.path, "empty_path_to_root"),
    )
    return resolved, cleaned, [reason for happened, reason in checks if happened]


def normalize_url(raw: str) -> NormalizedUrl:
    """Приводит абсолютный http(s)-адрес к каноническому виду. Поднимает UrlNormalizationError."""
    original = raw.strip() if isinstance(raw, str) else ""
    if not original:
        raise UrlNormalizationError("invalid_url")
    parts, target = _split_target(original)
    reasons = _host_reasons(original, parts, target)
    if parts.fragment or original.endswith("#"):
        reasons.append("fragment_removed")
    resolved, cleaned, changes = _path_and_query(parts)
    url = _rebuild(target, resolved, cleaned)
    try:
        parse_target(url, _POLICY)  # итоговый адрес должен пройти ту же политику, что и запрос
    except NetPolicyError as exc:
        raise UrlNormalizationError(exc.code) from exc
    return NormalizedUrl(original=original, url=url, reasons=tuple(dict.fromkeys(reasons + changes)))


def normalize_link(base: str, href: str) -> NormalizedUrl | None:
    """Ссылка со страницы: относительные адреса разрешаются от `base`, не-HTTP схемы пропускаются."""
    if not href or not href.strip():
        return None
    href = href.strip()
    if href.lower().startswith(_SKIPPED_SCHEMES):
        return None
    try:
        return normalize_url(urljoin(base, href))
    except (UrlNormalizationError, ValueError):
        return None
