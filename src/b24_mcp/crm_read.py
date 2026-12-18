"""Чтение CRM, смарт-процессов и универсальных списков по публичному REST.

Согласования остаются в api.approvals: здесь читаются данные списков,
а не задания bizproc. Ни один вызов не обходит read-only Client.
"""
from __future__ import annotations

from datetime import datetime
import json

from .read_support import clamp, clipped, file_metadata, page_window, request, required, warn


def _rows_result(rows, nxt, total, limit, warnings):
    return {'items': rows, 'count': len(rows) if rows is not None else None,
            'limit': limit, 'next_cursor': nxt, 'total': total, 'warnings': warnings}


def crm_types(client, *, limit=20, cursor=None):
    """Дешёвый каталог: одна страница crm.type.list."""
    warnings = []
    limit = clamp(limit, 1, 50)
    rows, nxt, total = page_window(client, 'crm.type.list', {'order': {'id': 'ASC'}},
                                   'types', limit, cursor, warnings)
    items = None if rows is None else [
        {key: clipped(required(row, key, warnings, 'crm.type.list'), 500, warnings, key)
         for key in ('id', 'entityTypeId', 'title')} for row in rows if isinstance(row, dict)]
    return _rows_result(items, nxt, total, limit, warnings)


def _crm_schema(client, entity_type_id, warnings):
    if int(entity_type_id) <= 0:
        raise ValueError('entity_type_id должен быть положительным')
    data = request(client, 'crm.item.fields', {'entityTypeId': int(entity_type_id), 'useOriginalUfNames': 'N'}, warnings)
    fields = data.get('fields') if isinstance(data, dict) else None
    if not isinstance(fields, dict):
        warn(warnings, 'crm.item.fields: отсутствует fields')
        return None
    return {str(code): meta for code, meta in fields.items() if isinstance(meta, dict)}


def _list_params(iblock_type, list_id=None, group_id=None):
    if iblock_type not in {'lists', 'bitrix_processes', 'lists_socnet'}:
        raise ValueError('iblock_type: lists, bitrix_processes или lists_socnet')
    params = {'IBLOCK_TYPE_ID': iblock_type}
    if iblock_type == 'lists_socnet':
        if group_id is None or int(group_id) <= 0:
            raise ValueError('Для lists_socnet требуется group_id')
        params['SOCNET_GROUP_ID'] = int(group_id)
    elif group_id is not None:
        raise ValueError('group_id разрешён только для lists_socnet')
    if list_id is not None:
        if int(list_id) <= 0:
            raise ValueError('list_id должен быть положительным')
        params['IBLOCK_ID'] = int(list_id)
    return params


def _list_schema(client, params, warnings):
    data = request(client, 'lists.field.get', params, warnings)
    if not isinstance(data, dict):
        warn(warnings, 'lists.field.get: отсутствует объект полей')
        return None
    result = {}
    for key, meta in data.items():
        if not isinstance(meta, dict):
            warn(warnings, 'lists.field.get: некорректное описание поля')
            continue
        code = required(meta, 'FIELD_ID', warnings, 'lists.field.get')
        # Ответ может быть сгруппирован по TYPE (L), не по PROPERTY_123.
        if code is not None:
            result[str(code)] = meta
    return result


def _choices(client, code, meta, warnings, lists=False):
    if lists:
        values = meta.get('DISPLAY_VALUES_FORM')
        if meta.get('TYPE') != 'L':
            return None
        if isinstance(values, dict):
            return {str(k): v for k, v in values.items()}
    else:
        if meta.get('type') != 'enumeration':
            return None
        values = meta.get('items')
        if values is None:
            upper = meta.get('upperName')
            if upper:
                config = request(client, 'userfieldconfig.list', {
                    'moduleId': 'crm', 'filter': {'fieldName': upper}}, warnings)
                fields = config.get('fields') if isinstance(config, dict) else None
                if isinstance(fields, list):
                    matches = [f for f in fields if isinstance(f, dict) and f.get('fieldName') == upper]
                    if len(matches) == 1:
                        values = matches[0].get('enum')
        if isinstance(values, list):
            result = {}
            for choice in values:
                if isinstance(choice, dict):
                    cid = choice.get('ID', choice.get('id'))
                    label = choice.get('VALUE', choice.get('value'))
                    if cid is not None:
                        result[str(cid)] = label
                        if label is None:
                            warn(warnings, f'{code}: отсутствует подпись значения {cid}')
            return result
    warn(warnings, f'{code}: отсутствуют значения перечисления')
    return None


def _schema_menu(client, schema, warnings, *, lists=False, offset=0, limit=50, choices_offset=0):
    limit, offset = clamp(limit, 1, 100), max(0, int(offset))
    choices_offset = max(0, int(choices_offset))
    if schema is None:
        return {'mode': 'fields', 'fields': None, 'next_offset': None, 'warnings': warnings}
    items, budget = [], 40000
    pairs = list(schema.items())
    for code, meta in pairs[offset:offset + limit]:
        choices = _choices(client, code, meta, warnings, lists)
        subset = list(choices.items())[choices_offset:choices_offset + 50] if choices is not None else None
        multiple = required(meta, 'MULTIPLE' if lists else 'isMultiple', warnings, code)
        if lists and multiple is not None:
            multiple = multiple == 'Y'
        item = {'code': code,
                      'label': clipped(required(meta, 'NAME' if lists else 'title', warnings, code), 500, warnings, code),
                      'type': clipped(required(meta, 'TYPE' if lists else 'type', warnings, code), 500, warnings, code),
                      'multiple': multiple,
                      'choices': {k: clipped(v, 500, warnings, code) for k, v in subset} if subset is not None else None,
                      'next_choices_offset': choices_offset + 50 if choices is not None and len(choices) > choices_offset + 50 else None}
        size = len(json.dumps(item, ensure_ascii=False))
        if items and size > budget:
            warn(warnings, 'Меню ограничено: бюджет 40000 символов; продолжите с next_offset')
            break
        items.append(item)
        budget -= size
    return {'mode': 'fields', 'fields': items, 'count': len(items), 'limit': limit,
            'next_offset': offset + len(items) if offset + len(items) < len(pairs) else None, 'warnings': warnings}


def crm_fields(client, entity_type_id, *, offset=0, limit=50, choices_offset=0):
    warnings = []
    return _schema_menu(client, _crm_schema(client, entity_type_id, warnings), warnings,
                        offset=offset, limit=limit, choices_offset=choices_offset)


def lists_catalog(client, *, iblock_type='lists', group_id=None, limit=20, cursor=None):
    warnings, limit = [], clamp(limit, 1, 50)
    params = _list_params(iblock_type, group_id=group_id)
    rows, nxt, total = page_window(client, 'lists.get', {**params, 'IBLOCK_ORDER': {'ID': 'asc'}},
                                   None, limit, cursor, warnings)
    items = None if rows is None else [
        {'id': required(row, 'ID', warnings, 'lists.get'),
         'name': clipped(required(row, 'NAME', warnings, 'lists.get'), 500, warnings, 'NAME'),
         'iblock_type': iblock_type} for row in rows if isinstance(row, dict)]
    return _rows_result(items, nxt, total, limit, warnings)


def list_fields(client, list_id, *, iblock_type='lists', group_id=None, offset=0, limit=50, choices_offset=0):
    warnings = []
    params = _list_params(iblock_type, list_id, group_id)
    return _schema_menu(client, _list_schema(client, params, warnings), warnings, lists=True,
                        offset=offset, limit=limit, choices_offset=choices_offset)


def _selected(schema, fields, warnings):
    if len(fields) > 20:
        raise ValueError('Выберите не более 20 полей')
    selected = list(dict.fromkeys(fields))
    unknown = [x for x in selected if x not in schema]
    if unknown:
        raise ValueError('Неизвестные поля: ' + ', '.join(unknown)[:500])
    return selected


def _people(client, rows, schema, fields, lists, warnings):
    ids = set()
    for row in rows:
        for code in fields:
            meta = schema.get(code, {})
            is_person = (meta.get('type') == 'user') if not lists else (
                meta.get('TYPE') == 'S:employee' or meta.get('PROPERTY_USER_TYPE') == 'employee'
                or code in {'CREATED_BY', 'MODIFIED_BY'})
            if is_person:
                ids.update(str(v) for v in _values(row.get(code)) if str(v).isdigit() and int(v) > 0)
    if not ids:
        return {}
    ordered = sorted(ids, key=int)
    if len(ordered) > 50:
        warn(warnings, 'Люди: расшифрованы первые 50 уникальных id')
    data = request(client, 'user.get', {'filter': {'ID': ordered[:50]}, 'select': ['ID', 'NAME', 'LAST_NAME']}, warnings)
    names = {}
    if not isinstance(data, list):
        warn(warnings, 'user.get: отсутствует массив пользователей')
        return names
    for user in data[:50]:
        if not isinstance(user, dict):
            continue
        uid = required(user, 'ID', warnings, 'user.get')
        first = required(user, 'NAME', warnings, 'user.get')
        last = required(user, 'LAST_NAME', warnings, 'user.get')
        if uid is not None and (first or last):
            names[str(uid)] = ' '.join(str(x) for x in (first, last) if x) + f' ({uid})'
    return names


def _values(value):
    if isinstance(value, dict):
        return list(value.values())
    return value if isinstance(value, list) else [value]


def _stages(client, rows, code, meta, warnings, cache):
    status_type = meta.get('statusType')
    if not status_type:
        warn(warnings, f'{code}: отсутствует statusType')
        return {}
    cache_key = ('entity', str(status_type))
    if cache_key not in cache:
        data = request(client, 'crm.status.list', {'filter': {'ENTITY_ID': status_type}}, warnings)
        cache[cache_key] = {str(s['STATUS_ID']): s.get('NAME') for s in data
                            if isinstance(s, dict) and 'STATUS_ID' in s} if isinstance(data, list) else {}
        if not isinstance(data, list):
            warn(warnings, 'crm.status.list: отсутствует массив стадий')
    labels = dict(cache[cache_key])
    # statusType схемы может описывать лишь воронку по умолчанию. Ищем
    # остальные стадии по документированному STATUS_ID, без угадывания
    # ENTITY_ID из внутреннего формата кода стадии. Неоднозначные не подменяем.
    ids = {str(v) for row in rows if isinstance(row, dict) for v in _values(row.get(code)) if v not in (None, '')}
    for sid in sorted(ids - labels.keys()):
        key = ('status', sid)
        if key not in cache:
            if sum(k[0] == 'status' for k in cache) >= 50:
                warn(warnings, 'Стадии: предел 50 дополнительных запросов подписей')
                break
            data = request(client, 'crm.status.list', {'filter': {'STATUS_ID': sid}}, warnings)
            matches = [s for s in data if isinstance(s, dict) and str(s.get('STATUS_ID')) == sid] if isinstance(data, list) else []
            cache[key] = matches[0].get('NAME') if len(matches) == 1 else None
            if cache[key] is None:
                warn(warnings, f'{code}: подпись стадии {sid[:80]} отсутствует или неоднозначна')
        labels[sid] = cache[key]
    return labels


def _decode(client, rows, schema, fields, warnings, max_chars, *, lists=False, entity_type_id=None):
    if any(not isinstance(row, dict) for row in rows):
        warn(warnings, 'Некорректный элемент REST')
        rows = [row for row in rows if isinstance(row, dict)]
    names = _people(client, rows, schema, fields, lists, warnings)
    categories = None
    lookup = {}
    status_cache = {}
    for code in fields:
        meta = schema.get(code, {})
        choices = _choices(client, code, meta, warnings, lists)
        if choices is not None:
            lookup[code] = choices
        if not lists and meta.get('type') == 'user' or lists and (
            meta.get('TYPE') == 'S:employee' or meta.get('PROPERTY_USER_TYPE') == 'employee'
            or code in {'CREATED_BY', 'MODIFIED_BY'}):
            lookup[code] = names
        if not lists and meta.get('type') == 'crm_category':
            if categories is None:
                data = request(client, 'crm.category.list', {'entityTypeId': int(entity_type_id)}, warnings)
                cats = data.get('categories') if isinstance(data, dict) else None
                categories = {str(c['id']): c.get('name') for c in cats if isinstance(c, dict) and 'id' in c} if isinstance(cats, list) else {}
                if not isinstance(cats, list):
                    warn(warnings, 'crm.category.list: отсутствует categories')
            lookup[code] = categories
        if not lists and meta.get('type') == 'crm_status':
            lookup[code] = _stages(client, rows, code, meta, warnings, status_cache)
    result = []
    budget = {'chars': 40000, 'nodes': 2000}
    for row in rows:
        out = {}
        for code in fields:
            value = required(row, code, warnings, 'element')
            meta = schema.get(code, {})
            if required(meta, 'TYPE' if lists else 'type', warnings, code) is None:
                out[code] = None
                continue
            multiple = meta.get('MULTIPLE') == 'Y' if lists else meta.get('isMultiple') is True
            if lists and code.startswith('PROPERTY_') and isinstance(value, dict):
                value = list(value.values())
                if not multiple and len(value) == 1:
                    value = value[0]
            if (meta.get('TYPE') == 'F' if lists else meta.get('type') == 'file'):
                value = file_metadata(value, warnings, code)
            enum_type = meta.get('TYPE') == 'L' if lists else meta.get('type') == 'enumeration'
            if value is not None and (code in lookup or enum_type):
                def label(v):
                    if v is None or v == '':
                        return v
                    found = lookup.get(code, {}).get(str(v))
                    if found is None:
                        warn(warnings, f'{code}: нет подписи для значения {str(v)[:80]}')
                    return found
                value = [label(v) for v in value] if isinstance(value, list) else label(value)
            out[code] = clipped(value, max_chars, warnings, code, budget=None if code in {'id', 'ID'} else budget)
        result.append(out)
    return result


def crm_items(client, entity_type_id, *, fields=None, filters=None, cursor=None, limit=20, max_chars=500):
    warnings, limit, max_chars = [], clamp(limit, 1, 50), clamp(max_chars, 1, 2000)
    schema = _crm_schema(client, entity_type_id, warnings)
    if not fields or schema is None:
        return _schema_menu(client, schema, warnings)
    selected = _selected(schema, fields, warnings)
    if 'id' not in selected:
        selected.insert(0, 'id')
    rows, nxt, total = page_window(client, 'crm.item.list', {
        'entityTypeId': int(entity_type_id), 'useOriginalUfNames': 'N', 'select': selected,
        'filter': filters or {}, 'order': {'id': 'ASC'}}, 'items', limit, cursor, warnings)
    result = _rows_result(None if rows is None else _decode(client, rows, schema, selected, warnings, max_chars,
                                                          entity_type_id=entity_type_id), nxt, total, limit, warnings)
    result['labels'] = {code: clipped(required(schema.get(code, {}), 'title', warnings, code), 500, warnings, code) for code in selected}
    return result


def list_items(client, list_id, *, iblock_type='lists', group_id=None, fields=None, filters=None,
               author_id=None, date_from=None, date_to=None, cursor=None, limit=20, max_chars=500):
    warnings, limit, max_chars = [], clamp(limit, 1, 50), clamp(max_chars, 1, 2000)
    params = _list_params(iblock_type, list_id, group_id)
    schema = _list_schema(client, params, warnings)
    if not fields or schema is None:
        return _schema_menu(client, schema, warnings, lists=True)
    selected = _selected(schema, fields, warnings)
    if 'ID' not in selected:
        selected.insert(0, 'ID')
    query = dict(filters or {})
    if author_id is not None:
        if int(author_id) <= 0:
            raise ValueError('author_id должен быть положительным')
        query['CREATED_BY'] = int(author_id)
    for name, value in (('>=DATE_CREATE', date_from), ('<=DATE_CREATE', date_to)):
        if value is not None:
            datetime.fromisoformat(value)
            query[name] = value
    rows, nxt, total = page_window(client, 'lists.element.get', {
        **params, 'SELECT': selected, 'FILTER': query, 'ELEMENT_ORDER': {'ID': 'asc'}}, None, limit, cursor, warnings)
    result = _rows_result(None if rows is None else _decode(client, rows, schema, selected, warnings, max_chars, lists=True),
                          nxt, total, limit, warnings)
    result['labels'] = {code: clipped(required(schema.get(code, {}), 'NAME', warnings, code), 500, warnings, code) for code in selected}
    return result
