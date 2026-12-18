"""Public MCP boundaries: transport errors, file sandbox and output privacy."""
import sys
import urllib.error
from pathlib import Path

import pytest

from b24_mcp import im_read, kb_read, read_support, server, task_relations
from b24_mcp.client import B24Error


class BrokenClient:
    def __init__(self, code):
        self.code = code

    def call(self, method, params=None):
        raise B24Error(method, self.code, 'DNS lookup failed')

    call_page = call


@pytest.mark.parametrize('code', ['NETWORK', 'TIMEOUT', 'INVALID_REQUEST'])
@pytest.mark.parametrize('method', ['landing.site.getList', 'lists.get', 'crm.type.list'])
def test_non_access_errors_have_no_permission_hint(code, method):
    with pytest.raises(B24Error) as error:
        read_support.request(BrokenClient(code), method, {}, [])
    assert error.value.code == code
    assert 'scope' not in str(error.value)
    assert 'прав' not in str(error.value)


@pytest.mark.parametrize('code', ['ACCESS_DENIED', 'insufficient_scope', 'HTTP_403'])
def test_access_errors_name_required_scope(code):
    with pytest.raises(B24Error, match='scope landing'):
        read_support.request(BrokenClient(code), 'landing.site.getList', {}, [])


@pytest.mark.parametrize('reader', [task_relations.task_get, task_relations.task_checklists])
def test_task_network_error_has_no_permission_hint(reader):
    with pytest.raises(RuntimeError) as error:
        reader(BrokenClient('NETWORK'), 1)
    assert 'NETWORK' in str(error.value)
    assert 'scope' not in str(error.value)
    assert 'прав' not in str(error.value)


@pytest.mark.parametrize('max_bytes', [None, im_read.FILE_LIMIT])
def test_disk_network_error_has_no_permission_hint(max_bytes):
    with pytest.raises((B24Error, RuntimeError)) as error:
        im_read.download_attachment(BrokenClient('NETWORK'), 1, max_bytes=max_bytes)
    assert 'NETWORK' in str(error.value)
    assert 'scope' not in str(error.value)


def test_mcp_dns_error_preserves_code_without_permission_hint(portal, monkeypatch):
    net = portal({'crm.type.list': [urllib.error.URLError('DNS lookup failed')] * 3})
    with pytest.raises(RuntimeError) as error:
        server.crm_types()
    assert 'NETWORK' in str(error.value)
    assert 'scope' not in str(error.value)
    assert 'прав' not in str(error.value)
    assert net.posts


@pytest.mark.parametrize('xdg', [False, True])
def test_default_download_uses_user_data_directory(tmp_path, monkeypatch, xdg):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('B24_CHAT_FILE_DIR', raising=False)
    monkeypatch.delenv('XDG_DATA_HOME', raising=False)
    base = tmp_path / '.local' / 'share'
    if xdg:
        base = tmp_path / 'data'
        monkeypatch.setenv('XDG_DATA_HOME', str(base))
    monkeypatch.setattr(im_read, 'download_attachment', lambda *a, **k: ('example.txt', b'abc', 'file'))
    result = im_read.chat_file(None, 1)
    path = Path(result['saved_path'])
    assert path.parent == base / 'b24-mcp' / 'chat-files'
    assert path.read_bytes() == b'abc'
    assert path.stat().st_mode & 0o777 == 0o600


def test_server_argument_overrides_download_directory(tmp_path, monkeypatch):
    monkeypatch.setenv('B24_CHAT_FILE_DIR', str(tmp_path / 'env'))
    monkeypatch.setattr(sys, 'argv', ['b24-mcp', '--chat-file-dir', str(tmp_path / 'argument')])
    monkeypatch.setattr(server.mcp, 'run', lambda: None)
    monkeypatch.setattr(im_read, 'download_attachment', lambda *a, **k: ('example.txt', b'abc', 'file'))
    server.main()
    assert Path(im_read.chat_file(None, 1)['saved_path']).parent == tmp_path / 'argument'


def test_sanitizer_applies_to_existing_tools(monkeypatch):
    raw = {'file': {'ID': 1, 'NAME': 'example.txt', 'DOWNLOAD_URL': 'https://example.bitrix24.ru/?auth=secret'},
           'text': 'See https://example.bitrix24.ru/?token=secret',
           'PUBLIC_URL': 'https://example.bitrix24.ru/page/'}
    monkeypatch.setattr(server, '_client', lambda: None)
    monkeypatch.setattr(server.api, 'whoami', lambda client: raw)
    result = server.whoami()
    assert result['file'] == {'ID': 1, 'NAME': 'example.txt'}
    assert 'secret' not in str(result)
    assert result['PUBLIC_URL'] == raw['PUBLIC_URL']
    assert 'DOWNLOAD_URL' in raw['file']


@pytest.mark.parametrize('parameter', ['auth', 'token', 'signature', 'access_token', 'refresh_token'])
def test_html_escaped_authorized_links_removed_at_mcp_boundary(monkeypatch, parameter):
    raw = {'text': '<a href="https://example.bitrix24.ru/file?id=42&amp;'
                   + parameter + '=remote-credential">file</a>',
           'public': '<a href="https://example.bitrix24.ru/page?a=1&amp;b=2">page</a>'}
    monkeypatch.setattr(server, '_client', lambda: None)
    monkeypatch.setattr(server.api, 'whoami', lambda client: raw)
    result = server.whoami()
    assert 'remote-credential' not in repr(result)
    assert result['public'] == raw['public']
    assert 'remote-credential' in raw['text']


@pytest.mark.parametrize('tool,argument,module', [
    ('post_comments', 'url', im_read), ('kb_article', 'article', kb_read)])
@pytest.mark.parametrize('suffix', ['?auth=', '?token=', '?signature=',
                                  '?id=42&amp;auth=', '/rest/101/'])
def test_tool_url_arguments_never_reach_logs(monkeypatch, caplog, tool, argument, module, suffix):
    url = 'https://example.bitrix24.ru' + suffix + 'remote-credential'
    received = []
    monkeypatch.setattr(server, '_client', lambda: None)
    monkeypatch.setattr(module, tool, lambda *a, **k: received.append((a, k)) or {})
    with caplog.at_level('INFO', logger='b24-mcp'):
        getattr(server, tool)(**{argument: url})
    assert url in repr(received)
    assert 'tool.start ' + tool in caplog.text
    assert 'remote-credential' not in caplog.text


def test_relation_network_warnings_do_not_suggest_permissions():
    from test_task_relations import RelationsClient

    client = RelationsClient()
    client.errors['tasks.task.list'] = 'NETWORK'
    result = task_relations.task_get(client, 1)
    assert result['title'] == 'Main'
    assert result['subtasks'] is result['related_tasks'] is None
    assert any('NETWORK' in warning for warning in result['warnings'])
    assert all('scope' not in warning and 'проверь право' not in warning
               for warning in result['warnings'])


@pytest.mark.asyncio
async def test_mcp_relation_flags_reach_core_and_have_correct_defaults(monkeypatch):
    from test_task_relations import RelationsClient

    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    for name, default in [('task_get', True), ('tasks_list', False)]:
        properties = tools[name].inputSchema['properties']
        assert properties['include_relations']['default'] is default
        assert properties['relation_limit']['maximum'] == 100
    client = RelationsClient()
    monkeypatch.setattr(server, '_client', lambda: client)
    _, result = await server.mcp.call_tool('tasks_list', {
        'user_id': 7001, 'limit': 1, 'include_relations': True,
    })
    assert result['items'][0]['related_tasks'] == [{'id': 3, 'title': 'Visible'}]
    _, result = await server.mcp.call_tool('task_get', {'task_id': 1, 'include_relations': False})
    assert result['related_tasks'] is None
