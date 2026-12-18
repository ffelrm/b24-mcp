"""Ограниченные окна чтения REST, без обхода read-only клиента."""
from __future__ import annotations

from .authorization import redact_authorization
from .client import B24Error


_FILE_LINK_KEYS = frozenset({'urlmachine', 'showurl', 'downloadurl', 'previewurl',
                             'detailurl', 'viewurl', 'urlpreview', 'urlshow', 'urlupdate'})
_FILE_META_KEYS = frozenset({'id', 'fileid', 'name', 'filename', 'originalname', 'size', 'filesize'})


def _key(value):
    return str(value).replace('_', '').lower()


def sanitize_file_links(value):
    """Общая граница выдачи: файлы — только метаданные, URL с авторизацией удаляются.

    Рекурсивно обрабатывает вложенные объекты, не меняя исходный ответ REST.
    PUBLIC_URL обычных страниц сохраняется. Ссылки для скачивания внутри
    клиента (disk.file.get) этой функцией не обрабатываются.
    """
    if isinstance(value, dict):
        is_file = any(_key(k) in _FILE_LINK_KEYS for k in value)
        return {k: sanitize_file_links(v) for k, v in value.items()
                if not is_file or _key(k) in _FILE_META_KEYS}
    if isinstance(value, list):
        return [sanitize_file_links(v) for v in value]
    if isinstance(value, str):
        return redact_authorization(value)
    return value


def file_metadata(value, warnings, context):
    """Проекция известных файловых полей CRM/lists, включая множественные."""
    if value is None or value == '':
        return value
    if isinstance(value, list):
        return [file_metadata(v, warnings, context) for v in value]
    if isinstance(value, dict):
        result = {k: sanitize_file_links(v) for k, v in value.items()
                  if _key(k) in _FILE_META_KEYS and isinstance(v, (str, int)) and not isinstance(v, bool)}
        if result:
            return result
    elif type(value) is int or isinstance(value, str) and value.isdigit():
        return value  # Некоторые версии REST возвращают только id файла.
    warn(warnings, f'{context}: отсутствуют безопасные метаданные файла')
    return None


def clamp(value, low, high):
    return max(low, min(high, int(value)))


def warn(warnings, message):
    if message not in warnings and len(warnings) < 100:
        warnings.append(message)


def is_access_error(code):
    """Only authentication/authorization failures justify a scope hint."""
    return str(code).upper() in {
        'ACCESS_DENIED', 'ACCESSDENIED', 'ERROR_ACCESS_DENIED', 'INSUFFICIENT_SCOPE',
        'NO_AUTH_FOUND', 'INVALID_TOKEN', 'INVALID_CREDENTIALS', 'EXPIRED_TOKEN',
        'WRONG_AUTH_TYPE', 'APPLICATION_NOT_FOUND', 'HTTP_401', 'HTTP_403',
    }


def request(client, method, params, warnings, *, page=False):
    scope = ('landing' if method.startswith('landing.') else
             'lists' if method.startswith('lists.') else
             'user' if method.startswith('user.') else
             'userfieldconfig + crm' if method.startswith('userfieldconfig.') else 'crm')
    try:
        return (client.call_page if page else client.call)(method, params)
    except B24Error as exc:
        if exc.code.upper() in {'ERROR_METHOD_NOT_FOUND', 'METHOD_NOT_FOUND'}:
            warn(warnings, f'{method}: метод отсутствует на этом портале')
            return None
        if is_access_error(exc.code):
            raise B24Error(method, exc.code, f'Для {method} требуется scope {scope} и право чтения объекта. {exc}') from None
        raise


def required(row, key, warnings, context='response'):
    if key not in row:
        warn(warnings, f'{context}: отсутствует поле {key}')
    return row.get(key)


def clipped(value, max_chars, warnings, context, level=0, *, budget=None):
    """Ограничиваем также множественные/структурированные значения."""
    if budget is not None:
        if budget['nodes'] <= 0 or isinstance(value, str) and budget['chars'] <= 0:
            warn(warnings, 'Исчерпан общий бюджет ответа: 40000 символов / 2000 значений')
            return None
        budget['nodes'] -= 1
    if isinstance(value, str):
        if budget is not None:
            max_chars = min(max_chars, budget['chars'])
            budget['chars'] -= min(len(value), max_chars)
        if len(value) > max_chars:
            warn(warnings, f'{context}: текст обрезан до {max_chars} символов')
            return value[:max_chars]
        return value
    if isinstance(value, (dict, list)):
        if level >= 3:
            warn(warnings, f'{context}: вложенное значение обрезано')
            return None
        if len(value) > 20:
            warn(warnings, f'{context}: возвращены первые 20 значений')
        if isinstance(value, list):
            return [clipped(x, max_chars, warnings, context, level + 1, budget=budget) for x in value[:20]]
        return {str(k)[:200]: clipped(v, max_chars, warnings, context, level + 1, budget=budget)
                for k, v in list(value.items())[:20]}
    return value


def cursor_parts(cursor):
    if cursor is None:
        return 0, 0
    if not isinstance(cursor, dict) or set(cursor) != {'start', 'offset'}:
        raise ValueError('cursor: ожидается {start, offset} из предыдущего ответа')
    start, offset = cursor['start'], cursor['offset']
    if type(start) is not int or type(offset) is not int or start < 0 or not 0 <= offset < 50:
        raise ValueError('cursor: start >= 0, offset от 0 до 49')
    return start, offset


def page_window(client, method, params, key, limit, cursor, warnings):
    start, offset = cursor_parts(cursor)
    payload = request(client, method, {**params, 'start': start}, warnings, page=True)
    envelope = payload if isinstance(payload, dict) else {}
    result = required(envelope, 'result', warnings, method)
    rows = result.get(key) if key and isinstance(result, dict) else result if not key else None
    if not isinstance(rows, list):
        warn(warnings, f'{method}: отсутствует массив {key or "result"}')
        return None, None, envelope.get('total')
    if offset > len(rows):
        raise ValueError('cursor: страница изменилась, начните чтение заново')
    selected = rows[offset:offset + limit]
    if offset + len(selected) < len(rows):
        nxt = {'start': start, 'offset': offset + len(selected)}
    elif envelope.get('next') is not None:
        raw_next = envelope['next']
        if type(raw_next) is int and raw_next > start:
            nxt = {'start': raw_next, 'offset': 0}
        else:
            warn(warnings, f'{method}: некорректный next, продолжение недоступно')
            nxt = None
    else:
        nxt = None
    return selected, nxt, required(envelope, 'total', warnings, method)
