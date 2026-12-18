"""Public setup configuration, isolated from real credentials and the network."""
import pytest

from b24_mcp import config

HOOK = "https://example.bitrix24.ru/rest/123/fake-secret/"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for key in list(config.os.environ):
        if key.startswith(('B24_', 'XDG_CONFIG_HOME')):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(config, '_project_root', lambda: tmp_path / 'package')


def secret_file(path, text=HOOK, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def test_source_priority(monkeypatch, tmp_path):
    default = secret_file(tmp_path / '.config/b24-mcp/webhook')
    explicit = secret_file(tmp_path / 'chosen', HOOK.replace('fake-secret', 'other-secret'))
    monkeypatch.setenv('B24_WEBHOOK_FILE', str(explicit))
    monkeypatch.setenv('B24_WEBHOOK', HOOK)
    assert config.load().webhook_source == 'env'
    monkeypatch.delenv('B24_WEBHOOK')
    assert config.load().webhook == explicit.read_text()
    assert str(explicit) in config.load().webhook_source
    monkeypatch.delenv('B24_WEBHOOK_FILE')
    assert str(default) in config.load().webhook_source


def test_xdg(monkeypatch, tmp_path):
    path = secret_file(tmp_path / 'xdg/b24-mcp/webhook')
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'xdg'))
    assert str(path) in config.load().webhook_source


@pytest.mark.parametrize('explicit', [False, True])
def test_webhook_file_keeps_owner_id_from_environment(monkeypatch, tmp_path, explicit):
    path = secret_file(tmp_path / '.config/b24-mcp/webhook')
    if explicit:
        monkeypatch.setenv('B24_WEBHOOK_FILE', str(path))
    monkeypatch.setenv('B24_USER_ID', '202')
    cfg = config.load()
    assert cfg.webhook == HOOK
    assert cfg.user_id == 202
    assert str(path) in cfg.webhook_source


@pytest.mark.parametrize('mode', [0o644, 0o640, 0o601, 0o700, 0o660])
def test_permissions_reject_any_bits_beyond_600(tmp_path, mode, capsys):
    secret_file(tmp_path / '.config/b24-mcp/webhook', mode=mode)
    with pytest.raises(SystemExit) as exc:
        config.load()
    assert exc.value.code != 0
    output = capsys.readouterr().err
    assert 'chmod 600' in output
    assert 'permissions exceed 600' in output
    assert 'fake-secret' not in output


def test_dotenv_compatibility(monkeypatch, tmp_path):
    path = secret_file(tmp_path / 'legacy.env', f'B24_WEBHOOK="{HOOK}"\nB24_USER_ID=123\nB24_OAUTH_ACCESS_TOKEN=sample-oauth\n')
    monkeypatch.setenv('B24_MCP_ENV', str(path))
    monkeypatch.setenv('B24_USER_ID', '202')
    cfg = config.load()
    assert cfg.webhook == HOOK
    assert cfg.user_id == 123
    assert cfg.oauth_access_token == 'sample-oauth'
    assert cfg.env_path == str(path)
    assert str(path) in cfg.webhook_source
    assert 'fake-secret' not in repr(cfg)
    assert 'sample-oauth' not in repr(cfg)


def test_env_beats_legacy(monkeypatch, tmp_path):
    path = secret_file(tmp_path / 'legacy.env', 'B24_WEBHOOK=https://example.bitrix24.ru/rest/123/old/\n')
    monkeypatch.setenv('B24_MCP_ENV', str(path))
    monkeypatch.setenv('B24_WEBHOOK', HOOK)
    assert config.load().webhook == HOOK


@pytest.mark.parametrize('value', ['not-a-url-fake-secret', 'http://example.bitrix24.ru/rest/123/fake-secret/', 'https://example.bitrix24.ru/rest/123/fake-secret/?x=1'])
def test_invalid_hook_never_echoed(monkeypatch, value, capsys):
    monkeypatch.setenv('B24_WEBHOOK', value)
    with pytest.raises(SystemExit):
        config.load()
    assert 'fake-secret' not in capsys.readouterr().err


def test_explicit_missing_file_does_not_fall_back(monkeypatch, tmp_path, capsys):
    secret_file(tmp_path / '.config/b24-mcp/webhook')
    monkeypatch.setenv('B24_WEBHOOK_FILE', str(tmp_path / 'missing'))
    with pytest.raises(SystemExit):
        config.load()
    assert 'B24_WEBHOOK_FILE' in capsys.readouterr().err


def test_read_error_is_sanitized(monkeypatch, tmp_path, capsys):
    path = secret_file(tmp_path / '.config/b24-mcp/webhook')
    def fail(*args, **kwargs):
        raise OSError(HOOK)
    monkeypatch.setattr(type(path), 'open', fail)
    with pytest.raises(SystemExit):
        config.load()
    assert HOOK not in capsys.readouterr().err


def test_redacts_hook_and_token_in_exception_text():
    cfg = config.Config(HOOK, None)
    assert 'fake-secret' not in config.redact(f'{HOOK}user.current fake-secret', cfg)
    assert 'fake-secret' not in config.redact(HOOK)
