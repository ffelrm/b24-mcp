"""CLI behavior with a fake client; never connects to a portal."""
from unittest.mock import Mock

import pytest

from b24_mcp import config, server

HOOK = 'https://example.bitrix24.ru/rest/123/fake-secret/'


@pytest.mark.parametrize('source', ['env', 'file: /sample/webhook', 'file: /sample/.config/b24-mcp/webhook'])
def test_healthcheck_one_read(monkeypatch, capsys, source):
    cfg = config.Config(HOOK, None, webhook_source=source)
    monkeypatch.setattr(config, 'load', lambda: cfg)
    client = Mock()
    client.call.return_value = {'NAME': 'Alex', 'LAST_NAME': 'Example'}
    factory = Mock(return_value=client)
    monkeypatch.setattr(server, 'Client', factory)
    with pytest.raises(SystemExit) as exc:
        server.main(['--healthcheck'])
    assert exc.value.code == 0
    client.call.assert_called_once_with('user.current')
    factory.assert_called_once_with(cfg, allow_write=False)
    output = capsys.readouterr().out
    assert 'OK' in output and 'Alex Example' in output and source in output
    assert HOOK not in output and 'fake-secret' not in output


def test_healthcheck_missing_fields_warns(monkeypatch, capsys):
    monkeypatch.setattr(config, 'load', lambda: config.Config(HOOK, None))
    client = Mock()
    client.call.return_value = {}
    monkeypatch.setattr(server, 'Client', lambda *a, **k: client)
    with pytest.raises(SystemExit) as exc:
        server.main(['--healthcheck'])
    assert exc.value.code == 0
    assert 'warning' in capsys.readouterr().err.lower()


@pytest.mark.parametrize('error', [RuntimeError(HOOK + ' fake-secret'), server.B24Error('user.current', 'INSUFFICIENT_SCOPE', HOOK)])
def test_healthcheck_failure_no_secrets(monkeypatch, capsys, caplog, error):
    monkeypatch.setattr(config, 'load', lambda: config.Config(HOOK, None))
    client = Mock()
    client.call.side_effect = error
    monkeypatch.setattr(server, 'Client', lambda *a, **k: client)
    with pytest.raises(SystemExit) as exc:
        server.main(['--healthcheck'])
    assert exc.value.code != 0
    output = capsys.readouterr().err + caplog.text
    assert 'fake-secret' not in output and HOOK not in output
    assert 'Traceback' not in output
    if isinstance(error, server.B24Error):
        assert 'user' in output and 'scope' in output.lower()


@pytest.mark.parametrize('args,expected', [([], False), (['--allow-write'], True)])
def test_allow_write_passed_to_write_facade(monkeypatch, args, expected):
    monkeypatch.setattr(server, "allow_write", not expected)
    monkeypatch.setattr(server.mcp, 'run', lambda: None)
    server.main(args)
    assert server.allow_write is expected


@pytest.mark.parametrize('args,expected', [([], 'disabled'), (['--allow-write'], 'preview')])
@pytest.mark.asyncio
async def test_cli_write_opt_in_reaches_registered_tool(monkeypatch, portal, args, expected):
    # Exercise the actual facade and protocol, with only REST and stdio replaced.
    monkeypatch.setattr(server, 'allow_write', expected == 'disabled')
    monkeypatch.setattr(server.mcp, 'run', lambda: None)
    monkeypatch.setattr(server, '_write_client', lambda cfg: pytest.fail('preview created writer'))
    net = portal({'user.get': [{'result': [{'ID': '202', 'NAME': 'Example recipient'}]}]})
    if expected == 'disabled':
        monkeypatch.setattr(config, 'load', lambda: pytest.fail('disabled loaded credentials'))

    server.main(args)
    _, result = await server.mcp.call_tool('message_send', {'user_id': 202, 'text': 'Hello'})

    assert result['status'] == expected
    assert result['sent'] is False
    assert net.posts == (['user.get'] if expected == 'preview' else [])
    if expected == 'preview':
        assert result['preview']['recipient']['name'] == 'Example recipient'
