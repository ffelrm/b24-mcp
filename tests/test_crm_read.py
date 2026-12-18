"""Read-only CRM и списки: окна, подписи, деградация, без портала."""
import pytest
from b24_mcp import crm_read as cr
from b24_mcp.client import B24Error, Client, _READ_METHODS


class Fake:
    def __init__(self, data=None):
        self.data = data or {}
        self.calls = []

    def call(self, method, params=None):
        self.calls.append((method, params or {}))
        result = self.data.get(method)
        if isinstance(result, Exception):
            raise result
        return result

    def call_page(self, method, params=None):
        return self.call(method, params)


FIELDS = {
    'id': {'title': 'ID', 'type': 'integer'},
    'title': {'title': 'Название', 'type': 'string'},
    'assignedById': {'title': 'Ответственный', 'type': 'user'},
    'stageId': {'title': 'Стадия', 'type': 'crm_status', 'statusType': 'DYNAMIC_128_STAGE_0'},
    'categoryId': {'title': 'Воронка', 'type': 'crm_category'},
    'ufCrmColor': {'title': 'Цвет', 'type': 'enumeration', 'items': [{'ID': '7', 'VALUE': 'Синий'}]},
}


def test_menu_does_not_read_items():
    c = Fake({'crm.item.fields': {'fields': FIELDS}})
    r = cr.crm_items(c, 128)
    assert r['mode'] == 'fields'
    assert any(f['code'] == 'ufCrmColor' and f['label'] == 'Цвет' for f in r['fields'])
    assert [m for m, _ in c.calls] == ['crm.item.fields']


def test_crm_decode_and_projection():
    c = Fake({'crm.item.fields': {'fields': FIELDS},
              'crm.item.list': {'result': {'items': [{'id': 1, 'title': 'x' * 1000, 'assignedById': 9,
                   'stageId': 'DT128_0:NEW', 'categoryId': 0, 'ufCrmColor': 7, 'secret': 'hidden'}]}, 'next': 50, 'total': 80},
              'user.get': [{'ID': '9', 'NAME': 'Alex', 'LAST_NAME': 'Example'}],
              'crm.category.list': {'categories': [{'id': 0, 'name': 'Основная'}]},
              'crm.status.list': [{'STATUS_ID': 'DT128_0:NEW', 'NAME': 'Новая'}]})
    r = cr.crm_items(c, 128, fields=list(FIELDS), filters={'=assignedById': 9}, max_chars=80)
    row = r['items'][0]
    assert row['assignedById'] == 'Alex Example (9)'
    assert row['ufCrmColor'] == 'Синий'
    assert row['stageId'] == 'Новая' and row['categoryId'] == 'Основная'
    assert len(row['title']) <= 80 and 'secret' not in row
    assert r['next_cursor'] == {'start': 50, 'offset': 0}
    assert next(p for m, p in c.calls if m == 'crm.item.list')['filter'] == {'=assignedById': 9}


def test_cursor_preserves_portal_page_tail():
    c = Fake({'crm.type.list': {'result': {'types': [{'id': i, 'entityTypeId': 128 + i, 'title': str(i)} for i in range(50)]}, 'next': 50, 'total': 90}})
    first = cr.crm_types(c, limit=2)
    second = cr.crm_types(c, limit=2, cursor=first['next_cursor'])
    assert [x['id'] for x in second['items']] == [2, 3]
    assert second['next_cursor'] == {'start': 0, 'offset': 4}
    assert c.calls[-1][1]['start'] == 0


@pytest.mark.parametrize('func,args,method', [
    (cr.crm_types, (), 'crm.type.list'),
    (cr.crm_fields, (128,), 'crm.item.fields'),
    (cr.lists_catalog, (), 'lists.get'),
    (cr.list_fields, (3,), 'lists.field.get'),
])
def test_missing_response(func, args, method):
    r = func(Fake(), *args)
    assert r['warnings']
    assert r.get('items', r.get('fields')) is None


@pytest.mark.parametrize('method,func,args', [('crm.type.list', cr.crm_types, ()), ('lists.get', cr.lists_catalog, ())])
def test_access_error_names_scope(method, func, args):
    with pytest.raises(B24Error, match='scope.*(crm|lists)'):
        func(Fake({method: B24Error(method, 'ACCESS_DENIED', 'denied')}), *args)


def test_missing_method_is_warning():
    r = cr.crm_types(Fake({'crm.type.list': B24Error('crm.type.list', 'ERROR_METHOD_NOT_FOUND', 'old portal')}))
    assert r['items'] is None and r['warnings']


def test_unknown_fields_fail_before_item_request():
    c = Fake({'crm.item.fields': {'fields': FIELDS}})
    with pytest.raises(ValueError, match='field|пол'):
        cr.crm_items(c, 128, fields=['*'])
    assert all(m != 'crm.item.list' for m, _ in c.calls)


def test_lists_labels_filter_and_property_values():
    c = Fake({'lists.field.get': {'ID': {'FIELD_ID': 'ID', 'NAME': 'ID', 'TYPE': 'N'},
              'NAME': {'FIELD_ID': 'NAME', 'NAME': 'Название', 'TYPE': 'S'},
              'L': {'FIELD_ID': 'PROPERTY_123', 'NAME': 'Статус', 'TYPE': 'L', 'DISPLAY_VALUES_FORM': {'7': 'Готово'}}},
              'lists.element.get': {'result': [{'ID': '1', 'PROPERTY_123': {'315': '7'}}], 'total': 1}})
    r = cr.list_items(c, 3, fields=['PROPERTY_123'], author_id=9, date_from='2026-01-01', date_to='2026-12-31')
    assert r['items'][0]['PROPERTY_123'] == 'Готово'
    p = next(p for m, p in c.calls if m == 'lists.element.get')
    assert p['FILTER'] == {'CREATED_BY': 9, '>=DATE_CREATE': '2026-01-01', '<=DATE_CREATE': '2026-12-31'}
    assert p['SELECT'] == ['ID', 'PROPERTY_123']
    assert r['labels']['PROPERTY_123'] == 'Статус'


def test_list_menu_and_group_validation():
    c = Fake({'lists.field.get': {}})
    assert cr.list_items(c, 3)['mode'] == 'fields'
    assert all(m != 'lists.element.get' for m, _ in c.calls)
    with pytest.raises(ValueError):
        cr.lists_catalog(c, iblock_type='lists_socnet')


def test_missing_selected_value_and_label():
    c = Fake({'crm.item.fields': {'fields': {'id': {'type': 'integer'}, 'title': {'title': 'Name', 'type': 'string'}}},
              'crm.item.list': {'result': {'items': [{'id': 1}]}, 'total': 1}})
    r = cr.crm_items(c, 128, fields=['title'])
    assert r['items'][0]['title'] is None and r['warnings']


def test_enumeration_fallback_uses_public_config_method():
    c = Fake({'crm.item.fields': {'fields': {'ufCrmColor': {'title': 'Цвет', 'type': 'enumeration', 'upperName': 'UF_CRM_COLOR'}}},
              'userfieldconfig.list': {'fields': [{'fieldName': 'UF_CRM_COLOR', 'enum': [{'id': '7', 'value': 'Синий'}]}]}})
    r = cr.crm_fields(c, 128)
    assert r['fields'][0]['choices'] == {'7': 'Синий'}


def test_call_page_preserves_metadata_and_read_gate(monkeypatch):
    c = object.__new__(Client)
    c._webhook = 'https://example.bitrix24.ru/rest/1/not-a-secret/'
    monkeypatch.setattr(c, '_open_post', lambda *args: {'result': [1], 'next': 50, 'total': 70, 'time': {'secret': 'omit'}})
    assert c.call_page('lists.get') == {'result': [1], 'next': 50, 'total': 70}
    assert {'crm.category.list', 'crm.status.list', 'userfieldconfig.list'} <= _READ_METHODS




def test_call_page_cannot_write_or_batch_write():
    c = object.__new__(Client)
    c._webhook, c._allow_write = 'https://example.bitrix24.ru/', False
    for method, params in [('crm.item.add', {}), ('batch', {'cmd': {'write': 'crm.item.add?entityTypeId=128'}})]:
        with pytest.raises(B24Error, match='WRITE_DISABLED'):
            c.call_page(method, params)


def test_stages_outside_schema_default_pipeline():
    class Stages(Fake):
        def call(self, method, params=None):
            if method == 'crm.status.list' and params['filter'].get('STATUS_ID') == 'DT128_5:NEW':
                self.calls.append((method, params))
                return [{'STATUS_ID': 'DT128_5:NEW', 'NAME': 'В работе', 'ENTITY_ID': 'DYNAMIC_128_STAGE_5'}]
            return super().call(method, params)
    c = Stages({'crm.item.fields': {'fields': FIELDS}, 'crm.item.list': {'result': {'items': [
        {'id': 1, 'stageId': 'DT128_0:NEW'}, {'id': 2, 'stageId': 'DT128_5:NEW'}]}, 'total': 2},
        'crm.status.list': [{'STATUS_ID': 'DT128_0:NEW', 'NAME': 'Новая'}]})
    r = cr.crm_items(c, 128, fields=['stageId'])
    assert [row['stageId'] for row in r['items']] == ['Новая', 'В работе']


@pytest.mark.parametrize('metadata', [
    {'title': 'Поле'}, {'type': 'string'}, {},
])
def test_missing_field_metadata_is_nullable_with_warning(metadata):
    r = cr.crm_fields(Fake({'crm.item.fields': {'fields': {'x': metadata}}}), 128)
    assert r['warnings']
    assert r['fields'][0]['multiple'] is None


def test_missing_people_categories_status_and_enum_have_null_labels():
    c = Fake({'crm.item.fields': {'fields': FIELDS}, 'crm.item.list': {'result': {'items': [
        {'id': 1, 'assignedById': 9, 'stageId': 'X', 'categoryId': 0, 'ufCrmColor': 99}]}, 'total': 1},
        'user.get': [{'ID': '9'}], 'crm.category.list': {}, 'crm.status.list': None})
    r = cr.crm_items(c, 128, fields=['assignedById', 'stageId', 'categoryId', 'ufCrmColor'])
    assert r['items'][0] == {'id': 1, 'assignedById': None, 'stageId': None, 'categoryId': None, 'ufCrmColor': None}
    assert r['warnings']


def test_schema_and_enum_pages_are_bounded():
    schema = {'f' + str(i): {'title': 'Поле', 'type': 'enumeration', 'items': [
        {'ID': j, 'VALUE': 'x' * 1000} for j in range(60)]} for i in range(110)}
    r = cr.crm_fields(Fake({'crm.item.fields': {'fields': schema}}), 128, limit=1, choices_offset=50)
    assert len(r['fields']) == 1 and r['next_offset'] == 1
    assert len(r['fields'][0]['choices']) == 10
    assert all(len(value) == 500 for value in r['fields'][0]['choices'].values())


def test_item_output_has_shared_budget_for_large_multiple_fields():
    c = Fake({'crm.item.fields': {'fields': FIELDS}, 'crm.item.list': {'result': {'items': [
        {'id': i, 'title': ['x' * 2000] * 20} for i in range(50)]}, 'total': 50}})
    r = cr.crm_items(c, 128, fields=['title'], limit=50, max_chars=2000)
    import json
    assert len(json.dumps(r, ensure_ascii=False)) < 100000
    assert any('бюджет' in w for w in r['warnings'])


def test_schema_menu_budget_keeps_field_and_enum_continuation():
    import json
    schema = {f'ufCrm{i}': {'title': f'Поле {i}', 'type': 'enumeration', 'isMultiple': False,
        'items': [{'ID': n, 'VALUE': 'x' * 500} for n in range(60)]} for i in range(100)}
    c = Fake({'crm.item.fields': {'fields': schema}})
    r = cr.crm_fields(c, 128, limit=100)
    assert len(json.dumps(r, ensure_ascii=False)) < 60000
    assert 0 < r['next_offset'] == len(r['fields']) < 100
    assert r['fields'][0]['next_choices_offset'] == 50
    assert any('бюджет' in w for w in r['warnings'])
    nxt = cr.crm_fields(c, 128, offset=r['next_offset'], limit=100)
    assert nxt['fields'][0]['code'] == f"ufCrm{r['next_offset']}"


@pytest.mark.parametrize('cursor', [{'start': -1, 'offset': 0}, {'start': 0, 'offset': 50}, {'start': '0', 'offset': 0}, {}])
def test_bad_cursors_rejected(cursor):
    with pytest.raises(ValueError, match='cursor'):
        cr.crm_types(Fake(), cursor=cursor)


def test_missing_list_field_metadata_and_enumeration():
    c = Fake({'lists.field.get': {'L': {'FIELD_ID': 'PROPERTY_1', 'TYPE': 'L'}}})
    r = cr.list_fields(c, 3)
    assert r['fields'][0]['label'] is None
    assert r['fields'][0]['multiple'] is None
    assert r['fields'][0]['choices'] is None and r['warnings']


def test_missing_status_type_and_enum_configuration():
    c = Fake({'crm.item.fields': {'fields': {'id': {}, 'stageId': {'type': 'crm_status'},
        'ufCrmColor': {'type': 'enumeration', 'upperName': 'UF_CRM_COLOR'}}},
        'crm.item.list': {'result': {'items': [{'id': 1, 'stageId': 'X', 'ufCrmColor': 7}]}},
        'userfieldconfig.list': {}})
    r = cr.crm_items(c, 128, fields=['stageId', 'ufCrmColor'])
    assert r['items'][0]['stageId'] is None and r['items'][0]['ufCrmColor'] is None
    assert any('statusType' in w for w in r['warnings'])


def test_list_people_and_group_params():
    schema = {'ID': {'FIELD_ID': 'ID', 'TYPE': 'N', 'NAME': 'ID'},
        'PROPERTY_1': {'FIELD_ID': 'PROPERTY_1', 'TYPE': 'S:employee', 'NAME': 'Кому', 'MULTIPLE': 'Y'}}
    c = Fake({'lists.field.get': schema, 'lists.element.get': {'result': [
        {'ID': 1, 'PROPERTY_1': {'201': '9'}}], 'total': 1},
        'user.get': [{'ID': '9', 'NAME': 'Alex', 'LAST_NAME': 'Example'}]})
    r = cr.list_items(c, 3, iblock_type='lists_socnet', group_id=11, fields=['PROPERTY_1'])
    assert r['items'][0]['PROPERTY_1'] == ['Alex Example (9)']
    assert c.calls[0][1]['SOCNET_GROUP_ID'] == 11


def test_invalid_item_rows_warn_before_people_lookup():
    c = Fake({'crm.item.fields': {'fields': FIELDS},
        'crm.item.list': {'result': {'items': [None, {'id': 1, 'assignedById': 9}]}, 'total': 2},
        'user.get': [{'ID': '9', 'NAME': 'Alex', 'LAST_NAME': 'Example'}]})
    r = cr.crm_items(c, 128, fields=['assignedById'])
    assert len(r['items']) == 1 and r['warnings']


def test_missing_selected_field_type_gives_null_not_raw_id():
    c = Fake({'crm.item.fields': {'fields': {'id': FIELDS['id'], 'assignedById': {'title': 'Кому'}}},
        'crm.item.list': {'result': {'items': [{'id': 1, 'assignedById': 9}]}, 'total': 1}})
    r = cr.crm_items(c, 128, fields=['assignedById'])
    assert r['items'][0]['assignedById'] is None
    assert any('type' in w for w in r['warnings'])


@pytest.mark.parametrize('tool,core,args', [
    ('crm_types', 'crm_types', {}), ('crm_fields', 'crm_fields', {'entity_type_id': 128}),
    ('crm_items', 'crm_items', {'entity_type_id': 128}), ('lists_catalog', 'lists_catalog', {}),
    ('list_fields', 'list_fields', {'list_id': 3}), ('list_items', 'list_items', {'list_id': 3}),
])
def test_facade_delegates_to_read_client(monkeypatch, tool, core, args):
    from b24_mcp import server as mcp_server
    client = Fake()
    monkeypatch.setattr(mcp_server, '_client', lambda: client)
    def run(c, *a, **kw):
        assert c is client
        return {'ok': True}
    monkeypatch.setattr(cr, core, run)
    assert getattr(mcp_server, tool)(**args) == {'ok': True}


def test_lists_catalog_success_projection_and_both_cursor_kinds():
    class Catalog(Fake):
        def call_page(self, method, params=None):
            self.calls.append((method, params))
            assert method == 'lists.get'
            assert params['IBLOCK_TYPE_ID'] == 'lists_socnet'
            assert params['SOCNET_GROUP_ID'] == 11
            start = params['start']
            return {'result': [
                {'ID': str(start + i), 'NAME': 'n' * 600, 'CODE': f'code{i}', 'SECRET': 'omit'}
                for i in range(3 if start == 0 else 1)], 'total': 4,
                **({'next': 50} if start == 0 else {})}
    c = Catalog()
    first = cr.lists_catalog(c, iblock_type='lists_socnet', group_id=11, limit=2)
    assert first['items'] == [{'id': str(i), 'name': 'n' * 500, 'iblock_type': 'lists_socnet'} for i in range(2)]
    assert first['count'] == 2 and first['total'] == 4 and first['limit'] == 2
    assert first['warnings'] and first['next_cursor'] == {'start': 0, 'offset': 2}
    second = cr.lists_catalog(c, iblock_type='lists_socnet', group_id=11, limit=2, cursor=first['next_cursor'])
    assert [x['id'] for x in second['items']] == ['2']
    assert second['next_cursor'] == {'start': 50, 'offset': 0}
    third = cr.lists_catalog(c, iblock_type='lists_socnet', group_id=11, cursor=second['next_cursor'])
    assert [x['id'] for x in third['items']] == ['50'] and third['next_cursor'] is None
    assert c.calls[0][1] == {'IBLOCK_TYPE_ID': 'lists_socnet', 'SOCNET_GROUP_ID': 11, 'IBLOCK_ORDER': {'ID': 'asc'}, 'start': 0}


def test_lists_catalog_empty_success():
    r = cr.lists_catalog(Fake({'lists.get': {'result': [], 'total': 0}}))
    assert r['items'] == [] and r['count'] == 0 and r['total'] == 0
    assert r['next_cursor'] is None and r['warnings'] == []


@pytest.mark.parametrize('multiple', [False, True])
@pytest.mark.parametrize('lists', [False, True])
def test_file_fields_only_return_safe_metadata_in_core_and_mcp(monkeypatch, multiple, lists):
    import json
    from b24_mcp import server as mcp_server
    secret = 'never-expose-file-credential'
    file = {'id': 42, 'name': 'report.pdf', 'size': 123,
            'url': 'https://example.bitrix24.ru/file?auth=' + secret,
            'urlMachine': 'https://example.bitrix24.ru/file?auth=' + secret,
            'showUrl': 'https://example.bitrix24.ru/show?token=' + secret,
            'downloadUrl': 'https://example.bitrix24.ru/download?token=' + secret,
            'extra': {'nested': [{'urlMachine': secret, 'arbitrary': secret}]}}
    expected = {'id': 42, 'name': 'report.pdf', 'size': 123}
    if lists:
        field = 'PROPERTY_1'
        c = Fake({'lists.field.get': {'ID': {'FIELD_ID': 'ID', 'NAME': 'ID', 'TYPE': 'N'},
                  field: {'FIELD_ID': field, 'NAME': 'File', 'TYPE': 'F', 'MULTIPLE': 'Y' if multiple else 'N'}},
                  'lists.element.get': {'result': [{'ID': 1, field: {'201': file, **({'202': file} if multiple else {})}}], 'total': 1}})
        core = lambda: cr.list_items(c, 3, fields=[field])
        facade = lambda: mcp_server.list_items(3, fields=[field])
    else:
        field = 'ufCrmFile'
        c = Fake({'crm.item.fields': {'fields': {'id': FIELDS['id'], field: {
                    'title': 'File', 'type': 'file', 'isMultiple': multiple}}},
                  'crm.item.list': {'result': {'items': [{'id': 1, field: [file, file] if multiple else file}]}, 'total': 1}})
        core = lambda: cr.crm_items(c, 128, fields=[field])
        facade = lambda: mcp_server.crm_items(128, fields=[field])
    monkeypatch.setattr(mcp_server, '_client', lambda: c)
    for result in (core(), facade()):
        assert result['items'][0][field] == ([expected, expected] if multiple else expected)
        encoded = json.dumps(result)
        assert secret not in encoded
        assert all(key not in encoded for key in ('urlMachine', 'showUrl', 'downloadUrl'))


def test_common_output_scrubber_removes_nested_file_urls(monkeypatch):
    import json
    from b24_mcp import server as mcp_server
    from b24_mcp import kb_read
    monkeypatch.setattr(mcp_server, '_client', lambda: Fake())
    monkeypatch.setattr(kb_read, 'kb_bases', lambda *a, **k: {
        'items': [{'nested': [{'ID': 42, 'NAME': 'a', 'FILE_SIZE': 12,
            'urlMachine': 'secret', 'showUrl': 'secret', 'download_url': 'secret',
            'url': 'secret'}]}]})
    result = mcp_server.kb_bases()
    assert result == {'items': [{'nested': [{'ID': 42, 'NAME': 'a', 'FILE_SIZE': 12}]}]}
    assert 'secret' not in json.dumps(result)


@pytest.mark.parametrize('value,expected', [(None, None), (42, 42), ('42', '42'),
    ([42, '43'], [42, '43']), ({'urlMachine': 'secret'}, None),
    ('https://example.bitrix24.ru/file?auth=secret', None)])
def test_file_field_missing_metadata_or_id_only(value, expected):
    c = Fake({'crm.item.fields': {'fields': {'id': FIELDS['id'], 'ufCrmFile': {'title': 'File', 'type': 'file'}}},
              'crm.item.list': {'result': {'items': [{'id': 1, 'ufCrmFile': value}]}, 'total': 1}})
    result = cr.crm_items(c, 128, fields=['ufCrmFile'])
    assert result['items'][0]['ufCrmFile'] == expected
    if value is not None and expected is None:
        assert result['warnings']


def test_common_scrubber_preserves_public_url_and_removes_authorized_urls():
    from b24_mcp.read_support import sanitize_file_links
    result = sanitize_file_links({'url': 'https://example.bitrix24.ru/knowledge/article/',
        'nested': [{'other': 'https://example.bitrix24.ru/file?auth=secret'},
                   {'other': 'https://example.bitrix24.ru/rest/7001/secret/method.json'}]})
    assert result['url'] == 'https://example.bitrix24.ru/knowledge/article/'
    assert all('secret' not in x['other'] and 'https://' not in x['other']
               for x in result['nested'])


@pytest.mark.parametrize('text,max_chars', [
    ('http://x?auth=y', 15),
    ('a http://x?auth=y', 16),
    ('http://x?auth=y z', 17),
    ('http://x?auth=y http://x?auth=z', 31),
])
def test_mcp_scrubber_preserves_snippet_limit(monkeypatch, text, max_chars):
    from b24_mcp import server as mcp_server
    c = Fake({'im.recent.list': {'items': [{
        'id': 'chat12', 'chat_id': 12, 'type': 'chat', 'title': 'Chat',
        'counter': 1, 'message': {'text': text},
        'chat': {'type': 'chat', 'mute_list': []},
    }], 'hasMore': False}, 'im.counters.get': {}})
    c.user_id = 7001
    monkeypatch.setattr(mcp_server, '_client', lambda: c)
    snippet = mcp_server.im_overview(max_chars=max_chars)['items'][0]['snippet']
    assert len(snippet) <= max_chars
    assert 'http://' not in snippet
    assert 'auth=' not in snippet
