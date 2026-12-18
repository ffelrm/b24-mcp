"""База знаний на открытом landing REST: без URL-fetch и без записи."""
import pytest
from b24_mcp import kb_read as kb
from b24_mcp.client import B24Error, _READ_METHODS
from test_crm_read import Fake


def page(**kw):
    return {'ID': '42', 'TITLE': 'Статья', 'SITE_ID': '3', 'FOLDER_ID': '0', 'PUBLIC_URL': 'https://example.bitrix24.ru/knowledge/base/article/', **kw}


def test_catalog_scope_and_bounds():
    c = Fake({'landing.site.getList': [{'ID': '3', 'TITLE': 'База', 'TYPE': 'KNOWLEDGE', 'PUBLIC_URL': '/kb/'}]})
    r = kb.kb_bases(c, limit=10000)
    assert r['limit'] == 50 and r['items'][0]['id'] == '3'
    assert c.calls[0][1]['scope'] == 'KNOWLEDGE'
    assert c.calls[0][1]['params']['limit'] == 51


def test_search_title_filter_and_next_offset():
    c = Fake({'landing.landing.getList': [page(ID=str(i)) for i in range(3)]})
    r = kb.kb_search(c, 'Статья', site_id=3, limit=2, offset=5)
    assert r['next_offset'] == 7
    p = c.calls[0][1]['params']
    assert p['filter'] == {'%TITLE': 'Статья', '=SITE_ID': 3}
    assert p['offset'] == 5


def test_article_markdown_and_window():
    c = Fake({'landing.landing.getList': [page()], 'landing.block.getList': [
        {'id': 1, 'active': True, 'content': '<h1>Заголовок</h1><p>Текст <strong>жирный</strong></p><script>secret()</script>'}]})
    full = kb.kb_article(c, 42)
    assert '# Заголовок' in full['text'] and '**жирный**' in full['text']
    assert 'secret' not in full['text']
    part = kb.kb_article(c, 42, offset=3, max_chars=10)
    assert part['text'] == full['text'][3:13] and part['next_offset'] == 13


@pytest.mark.parametrize('parameter', ['auth', 'token', 'signature', '%61uth', '%74%6f%6b%65%6e', '%2573ignature'])
@pytest.mark.parametrize('prefix', ['https://example.bitrix24.ru/file', '/file', '//example.bitrix24.ru/file'])
@pytest.mark.parametrize('separator', ['?', '?id=1&amp;', '?id=1&#38;', '?id=1&#x26;'])
def test_article_sanitizes_authorized_link_before_pagination(parameter, prefix, separator):
    url = prefix + separator + parameter + '=remote-credential'
    c = Fake({'landing.landing.getList': [page()], 'landing.block.getList': [
        {'active': True, 'content': '<p>Before <a href="' + url + '">file</a> after</p>'}]})
    full = kb.kb_article(c, 42)['text']
    assert 'remote-credential' not in full
    # This boundary used to place the entire credential on the next page.
    boundary = len('Before [file](' + url.split('=')[0] + '=')
    offset, parts = 0, []
    while True:
        result = kb.kb_article(c, 42, offset=offset, max_chars=boundary)
        parts.append(result['text'])
        assert result['text'] == full[offset:offset + boundary]
        if result['next_offset'] is None:
            break
        assert result['next_offset'] == offset + boundary
        offset = result['next_offset']
    assert ''.join(parts) == full
    assert 'remote-credential' not in ''.join(parts)


def test_article_friendly_url_resolved_without_http_fetch():
    c = Fake({'landing.landing.getList': [page()], 'landing.block.getList': []})
    assert kb.kb_article(c, page()['PUBLIC_URL'])['id'] == '42'
    assert c.calls[0][1]['params']['filter']['=CODE'] == 'article'
    assert all(m.startswith('landing.') for m, _ in c.calls)


def test_url_does_not_resolve_to_unrelated_page():
    c = Fake({'landing.landing.getList': [page()]})
    with pytest.raises(ValueError):
        kb.kb_article(c, 'https://other.invalid/knowledge/base/article/')


def test_tree_uses_real_folder_hierarchy_and_depth():
    c = Fake({'landing.site.getFolders': {'result': [{'ID': '8', 'PARENT_ID': '0', 'TITLE': 'Раздел'}, {'ID': '9', 'PARENT_ID': '8', 'TITLE': 'Вложенный'}]},
              'landing.landing.getList': [page(FOLDER_ID='8'), page(ID='43', FOLDER_ID='9')]})
    r = kb.kb_tree(c, 3, depth=2, max_nodes=2)
    assert len(r['items']) <= 2
    assert all(x['depth'] <= 2 for x in r['items'])
    assert r['truncated']


@pytest.mark.parametrize('func,args,key', [(kb.kb_bases, (), 'items'), (kb.kb_search, ('x',), 'items'), (kb.kb_article, (42,), 'text'), (kb.kb_tree, (3,), 'items')])
def test_missing_response_warns(func, args, key):
    r = func(Fake(), *args)
    assert r[key] is None and r['warnings']


def test_missing_page_and_content_fields():
    c = Fake({'landing.landing.getList': [{'ID': '42'}], 'landing.block.getList': [{'id': 1}]})
    r = kb.kb_article(c, 42)
    assert r['title'] is None and r['text'] is None and r['warnings']


def test_access_error_names_landing_scope():
    with pytest.raises(B24Error, match='scope.*landing'):
        kb.kb_bases(Fake({'landing.site.getList': B24Error('landing.site.getList', 'ACCESS_DENIED', 'denied')}))


def test_malformed_content_link_does_not_crash_article():
    c = Fake({'landing.landing.getList': [page()], 'landing.block.getList': [
        {'content': '<p>Текст <a href="http://[broken">ссылка</a></p>'}]})
    assert 'ссылка' in kb.kb_article(c, 42)['text']


def test_article_input_budget_is_explicit():
    c = Fake({'landing.landing.getList': [page()], 'landing.block.getList': [
        {'content': '<p>' + 'x' * 190000 + '</p>'} for _ in range(10)]})
    r = kb.kb_article(c, 42, offset=1200000)
    assert r['text'] == '' and r['next_offset'] is None
    assert any('1000000' in w for w in r['warnings'])


def test_missing_folder_parent_is_not_assumed_root():
    c = Fake({'landing.site.getFolders': {'result': [{'ID': '8', 'TITLE': 'Раздел'}]}, 'landing.landing.getList': []})
    r = kb.kb_tree(c, 3)
    assert r['warnings'] and r['truncated']
    assert r['items'][0]['parent_id'] is None


def test_friendly_url_with_missing_public_url_warns_without_fetching_blocks():
    c = Fake({'landing.landing.getList': [{'ID': '42', 'TITLE': 'Статья', 'CODE': 'article'}]})
    r = kb.kb_article(c, page()['PUBLIC_URL'])
    assert r['id'] is None and r['text'] is None
    assert any('PUBLIC_URL' in w for w in r['warnings'])
    assert all(m != 'landing.block.getList' for m, _ in c.calls)


def test_read_allowlist():
    assert {'landing.site.getList', 'landing.landing.getList', 'landing.block.getList', 'landing.site.getFolders'} <= _READ_METHODS


@pytest.mark.parametrize('tool,args', [('kb_bases', {}), ('kb_search', {'query': 'x'}),
                                      ('kb_article', {'article': '42'}), ('kb_tree', {'site_id': 3})])
def test_facade_delegates(monkeypatch, tool, args):
    from b24_mcp import server as mcp_server
    client = Fake()
    monkeypatch.setattr(mcp_server, '_client', lambda: client)
    def run(c, *a, **kw):
        assert c is client
        return {'ok': True}
    monkeypatch.setattr(kb, tool, run)
    assert getattr(mcp_server, tool)(**args) == {'ok': True}


@pytest.mark.parametrize('url', ['https://other.invalid/view/42/',
    'https://other.invalid/kb/?landingId=42', 'https://other.invalid/kb/?lid=42'])
def test_numeric_article_url_rejects_foreign_domain(url):
    c = Fake({'landing.landing.getList': [page()], 'landing.block.getList': []})
    c._webhook = 'https://example.bitrix24.ru/rest/1/not-a-secret/'
    with pytest.raises(ValueError, match='домен|портал'):
        kb.kb_article(c, url)
    assert c.calls == []


@pytest.mark.parametrize('suffix', ['/view/42/', '/kb/?landingId=42', '/kb/?lid=42'])
def test_numeric_article_url_accepts_portal_domain(suffix):
    c = Fake({'landing.landing.getList': [page()], 'landing.block.getList': []})
    c._webhook = 'https://example.bitrix24.ru/rest/1/not-a-secret/'
    assert kb.kb_article(c, 'https://example.bitrix24.ru' + suffix)['id'] == '42'
    assert c.calls[0][1]['params']['filter'] == {'=ID': 42}


def test_numeric_article_url_without_portal_identity_is_rejected():
    c = Fake({'landing.landing.getList': [page()]})
    with pytest.raises(ValueError, match='домен|портал'):
        kb.kb_article(c, 'https://example.bitrix24.ru/view/42/')
    assert c.calls == []


class TreeClient(Fake):
    folders = [
        {'ID': '8', 'PARENT_ID': '0', 'TITLE': 'Root folder'},
        {'ID': '9', 'PARENT_ID': '8', 'TITLE': 'Nested folder'},
        {'ID': '10', 'PARENT_ID': '9', 'TITLE': 'Deep folder'},
    ]

    def call_page(self, method, params=None):
        self.calls.append((method, params))
        assert method == 'landing.site.getFolders'
        assert params['siteId'] == 3 and params['scope'] == 'KNOWLEDGE'
        if params.get('start', 0) == 0:
            return {'result': self.folders[:1], 'next': 50}
        assert params['start'] == 50
        return {'result': self.folders[1:]}

    def call(self, method, params=None):
        self.calls.append((method, params))
        assert method == 'landing.landing.getList'
        folder = params['params']['filter']['=FOLDER_ID']
        return [page(ID=str(42 + folder), FOLDER_ID=str(folder))]


def tree_shape(result):
    return {(n['id'], n['kind'], n['parent_id'], n['depth']) for n in result['items']}


def test_tree_pages_and_exact_hierarchy_across_folder_pages():
    c = TreeClient()
    result = kb.kb_tree(c, 3, depth=4, max_nodes=20)
    assert tree_shape(result) == {
        ('8', 'folder', None, 1), ('9', 'folder', '8', 2), ('10', 'folder', '9', 3),
        ('42', 'page', None, 1), ('50', 'page', '8', 2),
        ('51', 'page', '9', 3), ('52', 'page', '10', 4)}
    assert result['count'] == 7 and result['truncated'] is False
    assert [p['start'] for m, p in c.calls if m == 'landing.site.getFolders'] == [0, 50]


def test_tree_depth_excludes_deeper_folders_and_articles():
    c = TreeClient()
    result = kb.kb_tree(c, 3, depth=2, max_nodes=20)
    assert tree_shape(result) == {('8', 'folder', None, 1), ('9', 'folder', '8', 2),
                                ('42', 'page', None, 1), ('50', 'page', '8', 2)}
    assert result['truncated'] is True
    assert all(p['params']['filter']['=FOLDER_ID'] in (0, 8)
               for m, p in c.calls if m == 'landing.landing.getList')


def test_tree_folder_pagination_is_bounded_and_warns():
    class Endless(TreeClient):
        def call_page(self, method, params=None):
            self.calls.append((method, params))
            start = params['start']
            return {'result': [{'ID': str(start + i + 1), 'PARENT_ID': '0', 'TITLE': 'Folder'} for i in range(50)],
                    'next': start + 50}
    c = Endless()
    result = kb.kb_tree(c, 3, max_nodes=100)
    assert result['truncated'] and any('landing.site.getFolders' in w for w in result['warnings'])
    assert len([1 for m, _ in c.calls if m == 'landing.site.getFolders']) <= 10


@pytest.mark.parametrize('next_value', [0, '50', True])
def test_tree_bad_folder_cursor_is_explicit(next_value):
    class BadCursor(TreeClient):
        def call_page(self, method, params=None):
            return {'result': self.folders, 'next': next_value}
    result = kb.kb_tree(BadCursor(), 3)
    assert result['truncated'] and result['warnings']
