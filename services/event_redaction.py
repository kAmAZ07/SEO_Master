"""Маскирование секретов в контексте неудачных событий (ТЗ §15.1: «failed_events с redacted context»).

Маскируются значения по имени ключа (пароль, токен, подпись, cookie и подобные), типичные формы секретов
в тексте (заголовки Authorization, пароль в адресе подключения, параметры запроса, JWT) и слишком глубокие
или большие структуры. Результат безопасен для хранения и показа оператору. Если что-то замаскировано,
`redact_value` сообщает об этом: событие с изменённым телом нельзя воспроизводить как исходное.
"""
from __future__ import annotations

import re
from typing import Any

MASK = "[REDACTED]"
MAX_DEPTH = 8
MAX_ITEMS = 200
MAX_TEXT = 8192

_SECRET_WORDS = frozenset({
    "password", "passwd", "pwd", "secret", "secrets", "token", "authorization", "apikey", "cookie", "cookies",
    "signature", "hmac", "credential", "credentials", "bearer", "otp", "passphrase",
})
_SECRET_PAIRS = frozenset({("api", "key"), ("private", "key"), ("access", "key"), ("session", "id"), ("secret", "key")})
_NEUTRAL_WORDS = frozenset({"count", "limit", "budget", "usage", "used", "ttl", "expires", "expiry", "total", "max"})
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_TEXT_RULES = (
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 " + MASK),
    (re.compile(r"(?i)(://[^\s/:@]+):[^\s/@]+@"), r"\1:" + MASK + "@"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"), MASK),
    (re.compile(r"(?i)([?&;,\s](?:[\w-]*(?:token|key|secret|password|passwd|signature|sig|auth)[\w-]*))=[^&\s;,\"']+"),
     r"\1=" + MASK),
    (re.compile(r"(?i)((?:password|passwd|secret|token|api[_-]?key|authorization)\s*[:=]\s*)[^\s,;\"']+"),
     r"\1" + MASK),
)


def redact_text(text: str, limit: int = MAX_TEXT) -> str:
    """Маскирует секреты в строке и ограничивает её длину."""
    result = text
    for pattern, replacement in _TEXT_RULES:
        result = pattern.sub(replacement, result)
    return result[:limit]


def _is_secret_key(key: object) -> bool:
    """Ключ называет секрет. Разбор по словам: `passed` и `shipping` секретами не считаются, `apiKey` и `x-api-key` считаются."""
    if not isinstance(key, str):
        return False
    words = [word.lower() for word in _WORD.findall(key)]
    if _NEUTRAL_WORDS.intersection(words):
        return False
    pairs = zip(words, words[1:], strict=False)
    return bool(_SECRET_WORDS.intersection(words)) or any(pair in _SECRET_PAIRS for pair in pairs)


def _redact_mapping(value: dict, depth: int) -> tuple[dict, bool]:
    result: dict = {}
    changed = False
    for index, (key, item) in enumerate(value.items()):
        if index >= MAX_ITEMS:
            result["_truncated"] = True
            return result, True
        if _is_secret_key(key):
            result[str(key)] = MASK
            changed = True
            continue
        cleaned, inner = _walk(item, depth + 1)
        result[str(key)] = cleaned
        changed = changed or inner
    return result, changed


def _redact_sequence(value: list | tuple, depth: int) -> tuple[list, bool]:
    result: list = []
    changed = False
    for index, item in enumerate(value):
        if index >= MAX_ITEMS:
            result.append("[TRUNCATED]")
            return result, True
        cleaned, inner = _walk(item, depth + 1)
        result.append(cleaned)
        changed = changed or inner
    return result, changed


def _walk(value: Any, depth: int) -> tuple[Any, bool]:
    if depth > MAX_DEPTH:
        return "[TRUNCATED]", True
    if isinstance(value, dict):
        return _redact_mapping(value, depth)
    if isinstance(value, (list, tuple)):
        return _redact_sequence(value, depth)
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        cleaned = redact_text(value)
        return cleaned, cleaned != value
    return value, False


def redact_value(value: Any) -> tuple[Any, bool]:
    """Копия структуры без секретов и флаг «что-то изменено»."""
    return _walk(value, 0)
