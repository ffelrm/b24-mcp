"""Общее распознавание авторизации в произвольном тексте (только stdlib)."""
from __future__ import annotations

from html import unescape
import re


# Не требуем схему или хост: параметры встречаются в относительных ссылках,
# текстах ошибок и отдельных фрагментах query string.
_PARAMETER_NAMES = frozenset({'auth', 'access_token', 'refresh_token', 'token', 'signature'})
_AUTHORIZATION = re.compile(
    r'\b(?:' + '|'.join(sorted(_PARAMETER_NAMES)) + r')=|/rest/(?:api/)?\d+/[^/\s\'"<>]+',
    re.IGNORECASE,
)
_PARAMETER = re.compile(r'(?<![A-Za-z0-9_%])[A-Za-z0-9_%]+(?==)')
_HEX_DIGITS = frozenset(b'0123456789abcdefABCDEF')
# Кавычка может быть частью query value. Не оставляем за ней хвост токена,
# даже если ради этого приходится скрыть весь HTML-атрибут вместе со ссылкой.
_PART = re.compile(r'\S+')
_MARKER = '<redacted>'


def _decode_parameter_name(name: str) -> str:
    """Раскодировать повторные %-слои ASCII-имени за один проход.

    Стек сворачивает как %2561, так и %25%36%31 в a. Каждая свёртка удаляет
    два байта; длинное имя не приходится сканировать заново на каждом слое.
    Раскодируем только кандидаты перед «=», не всю строку URL.
    """
    if '%' not in name:
        return name.lower()
    decoded = bytearray()
    for char in name.encode('ascii'):
        decoded.append(char)
        while (len(decoded) >= 3 and decoded[-3] == ord('%')
               and decoded[-2] in _HEX_DIGITS and decoded[-1] in _HEX_DIGITS):
            value = int(decoded[-2:], 16)
            del decoded[-3:]
            decoded.append(value)
    return decoded.decode('latin-1').lower()


def contains_authorization(text: str) -> bool:
    """Проверить HTML-разделители и percent-encoding имён, включая повторный."""
    text = unescape(text)
    return bool(_AUTHORIZATION.search(text)) or any(
        _decode_parameter_name(match[0]) in _PARAMETER_NAMES
        for match in _PARAMETER.finditer(text)
    )


def redact_authorization(text: str) -> str:
    """Скрыть фрагменты с авторизацией, сохранив остальной текст и его границы.

    Заменяем весь непробельный фрагмент, чтобы не оставить часть значения в URL.
    HTML-сущности декодируем только для проверки: обычная разметка не меняется.
    Короткая замена не удлиняет исходную строку, в том числе перед пагинацией.
    """
    return _PART.sub(
        lambda match: _MARKER[:len(match[0])] if contains_authorization(match[0]) else match[0],
        text,
    )
