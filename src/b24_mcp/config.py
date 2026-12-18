"""Load credentials from environment or a private file without exposing secrets."""
from __future__ import annotations

import os
import re
import shlex
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Config:
    webhook: str = field(repr=False)  # https://<портал>/rest/<id>/<token>/
    user_id: int | None  # владелец хука; нужен для команд «свои…»
    # Опциональные поля на случай, если твой портал отдаёт часть данных не через
    # вебхук, а через собственный кастомный rest.php-action со своим hash
    # (отдельная авторизация, не путать с REST-вебхуком выше). У большинства
    # порталов этого слоя нет — тогда поля пустые и не используются.
    work_reports_hash: str | None = field(default=None, repr=False)
    work_reports_portal: str | None = None  # https://<портал> (без хвостового /)
    # --- Транспорт для call.followup.* (REST v3) ---
    # Вебхук УМЕЕТ методы фоллоу-апов: путь /rest/api/<uid>/<token>/<method>
    # (префикс api/ идёт ПЕРЕД uid/token), нужен scope `call`. Отдельных кредов
    # не требуется — это основной транспорт. Поля ниже — опциональные АЛЬТЕРНАТИВЫ
    # на случай, если вебхук-путь на твоём портале недоступен: (a) OAuth локального
    # приложения со scope `call`; (b) кастомный rest.php-action со своим hash.
    # Если заданы — берутся вместо вебхука.
    oauth_access_token: str | None = field(default=None, repr=False)
    oauth_refresh_token: str | None = field(default=None, repr=False)
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = field(default=None, repr=False)
    oauth_token_url: str | None = None  # def: https://oauth.bitrix.info/oauth/token/
    followups_hash: str | None = field(default=None, repr=False)    # для транспорта (b)
    followups_portal: str | None = None  # переопределяет portal для фоллоу-апов
    followups_action: str = ""  # имя кастомного action на твоём портале (только транспорт b)
    env_path: str | None = None  # путь к .env — для write-back при refresh токена

    webhook_source: str = "unknown"

    @property
    def safe_repr(self) -> str:
        """Безопасное представление для логов: без токена."""
        return "<webhook>"

    @property
    def portal(self) -> str:
        """База портала (scheme://host) без хвостового слэша.

        Приоритет: followups_portal → work_reports_portal → выводим из вебхука.
        Никаких секретов — только scheme+host.
        """
        if self.followups_portal:
            return self.followups_portal.rstrip("/")
        if self.work_reports_portal:
            return self.work_reports_portal.rstrip("/")
        # https://<портал>/rest/<id>/<token>/ → https://<портал>
        from urllib.parse import urlparse
        u = urlparse(self.webhook)
        return f"{u.scheme}://{u.netloc}"


def _project_root() -> Path:
    # config.py → b24_mcp/ → корень репо
    return Path(__file__).resolve().parent.parent


def _candidate_env_paths() -> list[Path]:
    """В порядке приоритета."""
    paths: list[Path] = []
    if env := os.environ.get("B24_MCP_ENV"):
        paths.append(Path(env).expanduser())
    # рядом с репо
    paths.append(_project_root() / ".env")
    # XDG-конфиг
    paths.append(_config_dir() / ".env")
    return paths


def _config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser() / "b24-mcp"


def redact(text: str, cfg: Config | None = None) -> str:
    """Remove complete REST webhook URLs and known credential fragments."""
    from urllib.parse import quote, urlsplit
    from .authorization import redact_authorization

    if cfg is not None:
        secrets = [cfg.webhook, cfg.webhook.rstrip("/"), cfg.oauth_access_token,
                   cfg.oauth_refresh_token, cfg.oauth_client_secret,
                   cfg.work_reports_hash, cfg.followups_hash]
        try:
            secrets.append(urlsplit(cfg.webhook).path.rstrip("/").split("/")[-1])
        except ValueError:
            pass
        for secret in sorted((s for s in secrets if s), key=len, reverse=True):
            for form in (secret, quote(secret, safe="")):
                text = text.replace(form, "<redacted>"[:len(form)])
    return redact_authorization(text)


def _fail(message: str) -> None:
    sys.stderr.write("[b24-mcp] " + redact(message) + "\n")
    raise SystemExit(2)


def _check_permissions(path: Path, mode: int | None = None) -> None:
    if mode is None:
        mode = path.stat().st_mode
    if stat.S_IMODE(mode) & ~0o600:
        _fail(f"Refusing credential file {path}: permissions exceed 600. "
              f"Run: chmod 600 {shlex.quote(str(path))}")
    if not stat.S_ISREG(mode):
        _fail(f"Credential path must be a regular file: {path}")


def _read_secret(path: Path) -> str:
    try:
        # Check the opened descriptor too: replacement of the pathname cannot
        # bypass the permission check between stat and read.
        _check_permissions(path)
        with path.open(encoding="utf-8") as stream:
            _check_permissions(path, os.fstat(stream.fileno()).st_mode)
            return stream.read()
    except (OSError, UnicodeError, ValueError):
        # Exception strings can include credential contents; never echo them.
        _fail(f"Cannot read credential file {path}; check its path, ownership and chmod 600.")


def _parse_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    for raw in _read_secret(path).splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            if key.strip():
                data[key.strip()] = value.strip().strip('"').strip("'")
    return data


def _validate_webhook(webhook: str) -> str:
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(webhook)
        valid = (parsed.scheme == "https" and parsed.hostname
                 and not parsed.username and not parsed.password
                 and not parsed.query and not parsed.fragment
                 and not any(c.isspace() or ord(c) < 32 for c in webhook)
                 and re.fullmatch(r"/rest/(?:api/)?\d+/[^/]+/?", parsed.path))
        parsed.port  # validate malformed port without reporting its value
    except ValueError:
        valid = False
    if not valid:
        _fail("Invalid B24_WEBHOOK: expected https://<portal>/rest/<id>/<token>/ (value hidden).")
    return webhook.rstrip("/") + "/"


def load() -> Config:
    data: dict[str, str] = {}
    chosen: Path | None = None
    webhook = os.environ.get("B24_WEBHOOK", "").strip()
    source = "env"
    if not webhook:
        if explicit := os.environ.get("B24_WEBHOOK_FILE"):
            path = Path(explicit).expanduser().absolute()
            if not path.exists():
                _fail("B24_WEBHOOK_FILE does not exist; set it to a private webhook file.")
            webhook = _read_secret(path).strip()
            source = f"file: {path}"
        else:
            path = _config_dir() / "webhook"
            if path.exists():
                webhook = _read_secret(path).strip()
                source = f"file: {path}"
            else:
                for candidate in _candidate_env_paths():
                    if candidate.exists():
                        chosen = candidate
                        break
                if chosen is None:
                    _fail("No webhook configured. Set B24_WEBHOOK, B24_WEBHOOK_FILE, "
                          "or create ~/.config/b24-mcp/webhook (XDG_CONFIG_HOME supported) "
                          "with chmod 600. Legacy B24_MCP_ENV/.env is also supported.")
                data = _parse_env_file(chosen)
                webhook = data.get("B24_WEBHOOK", "").strip()
                source = f"file: {chosen} (.env)"
    webhook = _validate_webhook(webhook)
    # A plain webhook file has no fields beyond its URL. Keep the owner ID
    # from the process environment; legacy .env retains its own field priority.
    uid_raw = (os.environ.get("B24_USER_ID", "") if chosen is None
               else data.get("B24_USER_ID", "")).strip()
    wr_hash = data.get("WORK_REPORTS_HASH", "").strip() or None
    wr_portal = data.get("WORK_REPORTS_PORTAL", "").strip().rstrip("/") or None

    def g(key: str) -> str | None:
        return data.get(key, "").strip() or None

    return Config(
        webhook=webhook.rstrip("/") + "/",
        user_id=int(uid_raw) if uid_raw.isdigit() else None,
        work_reports_hash=wr_hash,
        work_reports_portal=wr_portal,
        oauth_access_token=g("B24_OAUTH_ACCESS_TOKEN"),
        oauth_refresh_token=g("B24_OAUTH_REFRESH_TOKEN"),
        oauth_client_id=g("B24_OAUTH_CLIENT_ID"),
        oauth_client_secret=g("B24_OAUTH_CLIENT_SECRET"),
        oauth_token_url=g("B24_OAUTH_TOKEN_URL"),
        followups_hash=g("FOLLOWUPS_HASH"),
        followups_portal=(g("FOLLOWUPS_PORTAL") or "").rstrip("/") or None,
        followups_action=g("FOLLOWUPS_ACTION") or "",
        env_path=str(chosen) if chosen else None,
        webhook_source=source,
    )
