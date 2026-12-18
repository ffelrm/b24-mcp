"""Единая очистка авторизации на всех публичных границах, без сетевых вызовов."""
import pytest
from urllib.parse import quote

from b24_mcp import config, read_support, server
from b24_mcp.authorization import contains_authorization
from b24_mcp.client import B24Error


def encoded_parameter(parameter, depth, fully):
    name = ''.join(f'%{ord(char):02x}' for char in parameter) if fully else f'%{ord(parameter[0]):02x}' + parameter[1:]
    for _ in range(depth - 1):
        name = quote(name, safe='')
    return name


@pytest.mark.parametrize('parameter', ['auth', 'access_token', 'refresh_token', 'token', 'signature'])
@pytest.mark.parametrize('depth', [1, 2, 4])
@pytest.mark.parametrize('fully', [False, True])
@pytest.mark.parametrize('prefix', ['https://portal.invalid/file?', '/file?', '//portal.invalid/file?id=1&#38;'])
def test_percent_encoded_parameter_names_share_cleanup(parameter, depth, fully, prefix):
    text = prefix + encoded_parameter(parameter, depth, fully) + '=remote-credential'
    assert contains_authorization(text)
    for clean in (read_support.sanitize_file_links, server._redact, config.redact):
        result = clean(text)
        assert 'remote-credential' not in result
        assert len(result) <= len(text)
        assert clean(result) == result


@pytest.mark.parametrize('structured', [False, True])
@pytest.mark.parametrize('parameter', ['auth', 'access_token', 'refresh_token', 'token', 'signature'])
@pytest.mark.parametrize('depth', [1, 2])
@pytest.mark.parametrize('fully', [False, True])
def test_encoded_parameter_names_hidden_in_results_errors_and_logs(monkeypatch, caplog, structured, parameter, depth, fully):
    text = '/file?' + encoded_parameter(parameter, depth, fully) + '=remote-credential'
    monkeypatch.setattr(server, '_client', lambda: None)
    monkeypatch.setattr(server.api, 'whoami', lambda client: {'text': text})
    assert 'remote-credential' not in repr(server.whoami())

    def boom(client):
        if structured:
            raise B24Error('user.current', text, text)
        raise ValueError(text)

    monkeypatch.setattr(server.api, 'whoami', boom)
    with caplog.at_level('INFO', logger='b24-mcp'):
        with pytest.raises(RuntimeError) as error:
            server.whoami()
    assert 'remote-credential' not in str(error.value) + caplog.text


def test_encoded_public_parameter_and_value_preserved():
    text = '/file?%70age=%2561uth%3Dpublic-example'
    assert not contains_authorization(text)
    assert read_support.sanitize_file_links(text) == text


@pytest.mark.parametrize('name', ['%25%36%31uth', '%25%32%35%36%31uth', '%61UTH', '%' + '25' * 1000 + '61uth'])
def test_composed_and_deeply_encoded_parameter_names(name):
    text = '/file?' + name + '=remote-credential'
    assert contains_authorization(text)
    result = read_support.sanitize_file_links(text)
    assert 'remote-credential' not in result
    assert len(result) <= len(text)


@pytest.mark.parametrize('prefix', ['https://portal.invalid/file', '/file', '//portal.invalid/file', 'query: '])
@pytest.mark.parametrize('separator', ['?', '&', '&amp;', '&#38;', '&#x26;'])
@pytest.mark.parametrize('parameter', ['auth', 'access_token', 'refresh_token', 'token', 'signature'])
def test_authorization_removed_in_any_string(prefix, separator, parameter):
    text = 'before ' + prefix + separator + parameter + '=remote-credential after'
    cleaned = read_support.sanitize_file_links(text)
    assert 'remote-credential' not in cleaned
    assert len(cleaned) <= len(text)
    assert cleaned.startswith('before ') and cleaned.endswith(' after')
    assert read_support.sanitize_file_links(cleaned) == cleaned
    assert server._redact(text) == cleaned
    assert config.redact(text) == cleaned


@pytest.mark.parametrize('value', ['x', 'abc', 'remote-credential'])
def test_short_authorization_never_expands(value):
    text = '/?token=' + value
    cleaned = read_support.sanitize_file_links(text)
    assert cleaned != text
    assert len(cleaned) <= len(text)


@pytest.mark.parametrize('prefix', ['https://portal.invalid/file', '/file', '//portal.invalid/file'])
@pytest.mark.parametrize('parameter', ['auth', 'token', 'signature'])
@pytest.mark.parametrize('wrapper', ['{}', '<a href="{}">file</a>', "<a href='{}'>file</a>"])
@pytest.mark.parametrize('value', ["prefix'sensitive-tail", "'remote-credential'", '"remote-credential"'])
def test_quotes_inside_authorization_value_never_leave_a_suffix(prefix, parameter, wrapper, value):
    text = wrapper.format(prefix + '?' + parameter + '=' + value)
    for clean in (read_support.sanitize_file_links, server._redact, config.redact):
        result = clean(text)
        assert 'sensitive-tail' not in result and 'remote-credential' not in result
        assert len(result) <= len(text)
        assert clean(result) == result


@pytest.mark.parametrize('structured', [False, True])
def test_quoted_authorization_hidden_in_response_exception_and_log(monkeypatch, caplog, structured):
    text = '<a href="/file?token=prefix\'sensitive-tail">file</a>'
    monkeypatch.setattr(server, '_client', lambda: None)
    monkeypatch.setattr(server.api, 'whoami', lambda client: {'text': text})
    assert 'sensitive-tail' not in repr(server.whoami())

    def boom(client):
        if structured:
            raise B24Error('user.current', text, text)
        raise ValueError(text)

    monkeypatch.setattr(server.api, 'whoami', boom)
    with caplog.at_level('INFO', logger='b24-mcp'):
        with pytest.raises(RuntimeError) as error:
            server.whoami()
    assert 'sensitive-tail' not in str(error.value) + caplog.text


@pytest.mark.parametrize('structured', [False, True])
@pytest.mark.parametrize('prefix', ['https://portal.invalid/file', '/file', '//portal.invalid/file'])
@pytest.mark.parametrize('parameter', ['auth', 'access_token', 'refresh_token', 'token', 'signature'])
@pytest.mark.parametrize('separator', ['?', '&amp;', '&#38;', '&#x26;'])
def test_response_errors_and_logs_share_authorization_cleanup(monkeypatch, caplog, structured, prefix, parameter, separator):
    text = prefix + separator + parameter + '=remote-credential'
    monkeypatch.setattr(server, '_client', lambda: None)
    monkeypatch.setattr(server.api, 'whoami', lambda client: {'text': text})
    assert 'remote-credential' not in repr(server.whoami())

    def boom(client):
        if structured:
            raise B24Error('user.current', text, text)
        raise ValueError(text)

    monkeypatch.setattr(server.api, 'whoami', boom)
    with caplog.at_level('INFO', logger='b24-mcp'):
        with pytest.raises(RuntimeError) as error:
            server.whoami()
    assert 'remote-credential' not in str(error.value)
    assert 'remote-credential' not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize('parameter', ['auth', 'token', 'signature'])
@pytest.mark.parametrize('success', [False, True])
def test_healthcheck_uses_common_cleanup(monkeypatch, capsys, parameter, success):
    cfg = config.Config('https://portal.invalid/rest/101/local-credential/', 101)
    text = '/file?id=1&#38;' + parameter + '=remote-credential'
    monkeypatch.setattr(config, 'load', lambda: cfg)

    class FakeClient:
        def call(self, method):
            if not success:
                raise ValueError(text)
            return {'NAME': text, 'LAST_NAME': 'Example'}

    monkeypatch.setattr(server, 'Client', lambda *args, **kwargs: FakeClient())
    with pytest.raises(SystemExit) as error:
        server.main(['--healthcheck'])
    assert error.value.code == (0 if success else 1)
    output = capsys.readouterr()
    assert 'remote-credential' not in output.out + output.err
