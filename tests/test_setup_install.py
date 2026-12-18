"""Installer writes only to temporary HOME and invokes only fake subprocesses."""
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest

from b24_mcp import server


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    from b24_mcp import install
    monkeypatch.setattr(install.shutil, 'which', lambda name: '/fake/bin/' + name)
    runner = Mock(side_effect=lambda args, **kw: subprocess.CompletedProcess(args, 1 if args[1:3] == ['mcp', 'get'] else 0, '', ''))
    monkeypatch.setattr(install.subprocess, 'run', runner)
    return install, runner, tmp_path


def run(args):
    with pytest.raises(SystemExit) as exc:
        server.main(['install', *args])
    return exc.value.code


def test_codex_config_no_webhook_and_preserves_others(sandbox, monkeypatch):
    install, runner, home = sandbox
    path = home / '.codex/config.toml'
    path.parent.mkdir()
    prefix = '# keep me\nmodel = "sample"\n[mcp_servers.other]\ncommand = "other"\n'
    path.write_text(prefix)
    monkeypatch.setenv('B24_WEBHOOK', 'https://example.bitrix24.ru/rest/123/fake-secret/')
    assert run(['--agent', 'codex', '--allow-write']) == 0
    text = path.read_text()
    assert text.startswith(prefix)
    cfg = tomllib.loads(text)['mcp_servers']['b24-mcp']
    assert Path(cfg['command']).is_absolute()
    assert Path(cfg['args'][2]).is_absolute()
    assert cfg['args'][-1] == '--allow-write'
    assert 'fake-secret' not in text and 'env' not in cfg
    runner.assert_not_called()


def test_claude_registration_absolute_user_scope(sandbox):
    install, runner, home = sandbox
    assert run(['--agent', 'claude', '--allow-write']) == 0
    args = runner.call_args.args[0]
    assert args[:3] == ['/fake/bin/claude', 'mcp', 'add']
    assert args[args.index('--scope') + 1] == 'user'
    command = args[args.index('--') + 1:]
    assert Path(command[0]).is_absolute() and Path(command[3]).is_absolute()
    assert command[-1] == '--allow-write'
    assert runner.call_args.kwargs['timeout'] > 0


@pytest.mark.parametrize('agent', ['claude', 'codex', 'all'])
def test_missing_executable(sandbox, monkeypatch, capsys, agent):
    install, runner, home = sandbox
    monkeypatch.setattr(install.shutil, 'which', lambda name: None)
    assert run(['--agent', agent]) != 0
    assert (agent if agent != 'all' else 'claude') in capsys.readouterr().err
    assert not (home / '.codex/config.toml').exists()
    runner.assert_not_called()


def test_codex_refuses_overwrite_then_force_preserves_other_sections(sandbox, capsys):
    install, runner, home = sandbox
    path = home / '.codex/config.toml'
    path.parent.mkdir()
    old = '# first\n[mcp_servers."b24-mcp"]\ncommand = "old"\n[mcp_servers."b24-mcp".env]\nSAMPLE = "old"\n[mcp_servers.other]\ncommand = "keep"\n'
    path.write_text(old)
    assert run(['--agent', 'codex']) != 0
    assert path.read_text() == old
    assert '--force' in capsys.readouterr().err
    assert run(['--agent', 'codex', '--force']) == 0
    parsed = tomllib.loads(path.read_text())
    assert parsed['mcp_servers']['other']['command'] == 'keep'
    assert 'env' not in parsed['mcp_servers']['b24-mcp']


def test_claude_refuses_then_explicitly_removes_for_force(sandbox, capsys):
    install, runner, home = sandbox
    runner.side_effect = lambda args, **kw: subprocess.CompletedProcess(args, 0, 'old config', '')
    assert run(['--agent', 'claude']) != 0
    assert all(c.args[0][2] == 'get' for c in runner.call_args_list)
    assert '--force' in capsys.readouterr().err
    runner.reset_mock()
    assert run(['--agent', 'claude', '--force']) == 0
    assert [c.args[0][2] for c in runner.call_args_list] == ['get', 'remove', 'add']
    remove = runner.call_args_list[1].args[0]
    assert remove[remove.index('--scope') + 1] == 'user'


def test_all_preflights_before_mutations(sandbox):
    install, runner, home = sandbox
    path = home / '.codex/config.toml'
    path.parent.mkdir()
    path.write_text('[mcp_servers.b24-mcp]\ncommand="old"\n')
    assert run(['--agent', 'all']) != 0
    assert not any(c.args[0][2] in ['add', 'remove'] for c in runner.call_args_list)


def test_subprocess_errors_not_echoed(sandbox, capsys):
    install, runner, home = sandbox
    runner.side_effect = subprocess.TimeoutExpired(['claude'], 20, output='https://example.bitrix24.ru/rest/123/fake-secret/')
    assert run(['--agent', 'claude']) != 0
    assert 'fake-secret' not in capsys.readouterr().err


def test_invalid_toml_not_overwritten(sandbox):
    install, runner, home = sandbox
    path = home / '.codex/config.toml'
    path.parent.mkdir()
    path.write_text('broken = [')
    assert run(['--agent', 'codex', '--force']) != 0
    assert path.read_text() == 'broken = ['


def test_default_installs_both(sandbox):
    install, runner, home = sandbox
    assert run([]) == 0
    assert (home / '.codex/config.toml').exists()
    assert any(c.args[0][2] == 'add' for c in runner.call_args_list)


def test_registered_command_runs_outside_checkout_without_pythonpath(tmp_path):
    """The agent inherits no source-tree PYTHONPATH, even for editable installs."""
    import os
    from b24_mcp.install import _command

    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    result = subprocess.run(_command(False) + ['--help'], cwd=tmp_path,
                            env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert 'b24-mcp' in result.stdout


def test_codex_paths_with_non_bmp_unicode(sandbox, monkeypatch):
    install, runner, home = sandbox
    command = ['/sample/😀/python', '-c', 'bootstrap', '/sample/😀/server.py']
    monkeypatch.setattr(install, '_command', lambda allow_write: command)
    assert run(['--agent', 'codex']) == 0
    parsed = tomllib.loads((home / '.codex/config.toml').read_text())
    assert parsed['mcp_servers']['b24-mcp']['command'] == command[0]
    assert parsed['mcp_servers']['b24-mcp']['args'] == command[1:]
