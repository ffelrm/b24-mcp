"""Register this installed interpreter with local agents, without credentials."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from .config import redact

NAME = "b24-mcp"


class InstallError(Exception):
    """An actionable installation failure safe to display."""


def _command(allow_write: bool) -> list[str]:
    # Keep the venv interpreter path: resolving its symlink can select the
    # system Python and lose the package installed in this virtual environment.
    module = str(Path(__file__).with_name("server.py").resolve())
    # The same command works for wheel and source installs, independent of
    # agent cwd/PYTHONPATH. argv[1] is the absolute module path, never a secret.
    bootstrap = ("import runpy,sys; from pathlib import Path; "
                 "sys.path.insert(0,str(Path(sys.argv[1]).parent.parent)); "
                 "sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')")
    return [os.path.abspath(sys.executable), "-c", bootstrap, module,
            *(["--allow-write"] if allow_write else [])]


def _claude(executable: str, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([executable, "mcp", *args], capture_output=True,
                              text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        raise InstallError("Claude Code command failed or timed out; check the local CLI and retry.") from None


def _table_path(header: str) -> tuple[str, ...]:
    """Let tomllib decode quoted/dotted table keys instead of splitting dots."""
    node = tomllib.loads(header + '\n__b24_marker__ = true\n')
    path: list[str] = []
    while isinstance(node, dict) and '__b24_marker__' not in node:
        key, node = next(iter(node.items()))
        path.append(key)
        if isinstance(node, list):
            node = node[0]
    return tuple(path)


def _without_server(text: str) -> str:
    lines = text.splitlines(keepends=True)
    headers: list[tuple[int, tuple[str, ...]]] = []
    for index, line in enumerate(lines):
        if not line.lstrip().startswith('['):
            continue
        try:
            # A header-looking line inside a multiline string is not a table:
            # the preceding document then has an unterminated string.
            tomllib.loads(''.join(lines[:index]))
            path = _table_path(line)
        except (tomllib.TOMLDecodeError, StopIteration):
            continue
        headers.append((index, path))
    remove: set[int] = set()
    for pos, (start, path) in enumerate(headers):
        if path[:2] == ('mcp_servers', NAME):
            end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
            remove.update(range(start, end))
    retained = ''.join(line for i, line in enumerate(lines) if i not in remove)
    if NAME in tomllib.loads(retained).get('mcp_servers', {}):
        raise InstallError("Existing Codex entry uses inline/dotted assignments. "
                           "Move it to [mcp_servers.b24-mcp] before using --force; file unchanged.")
    return retained


def _codex_plan(path: Path, command: list[str], force: bool) -> tuple[str, str, bool]:
    if path.is_symlink():
        raise InstallError("Codex config.toml is a symlink; update its target explicitly instead.")
    try:
        original = path.read_text(encoding='utf-8') if path.exists() else ''
        parsed = tomllib.loads(original)
        servers = parsed.get('mcp_servers', {})
        if not isinstance(servers, dict):
            raise InstallError("Codex mcp_servers must be a TOML table; config unchanged.")
        exists = NAME in servers
        retained = _without_server(original) if exists and force else original
        block = ('\n[mcp_servers.b24-mcp]\ncommand = ' + json.dumps(command[0], ensure_ascii=False)
                 + '\nargs = ' + json.dumps(command[1:], ensure_ascii=False) + '\n')
        updated = retained.rstrip('\n') + '\n' + block
        if not exists or force:
            tomllib.loads(updated)  # refuse unsupported layouts before writing
        return original, updated, exists
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise InstallError("Cannot safely edit Codex config.toml; check file access and TOML syntax. File unchanged.") from None


def _write_codex(path: Path, original: str, updated: str) -> None:
    temporary: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.b24-mcp-', delete=False) as stream:
            temporary = stream.name
            stream.write(updated)
            stream.flush()
            os.fsync(stream.fileno())
        current = path.read_text(encoding='utf-8') if path.exists() else ''
        if current != original or path.is_symlink():
            raise InstallError("Codex config.toml changed during installation; retry after reviewing it.")
        if path.exists():
            os.chmod(temporary, path.stat().st_mode & 0o777)
        os.replace(temporary, path)
    except (OSError, UnicodeError):
        raise InstallError("Cannot write Codex config.toml; check directory and file permissions.") from None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def install(*, agent: str = 'all', allow_write: bool = False, force: bool = False) -> int:
    """Preflight selected agents, then register; never load the webhook."""
    try:
        agents = ['claude', 'codex'] if agent == 'all' else [agent]
        executables: dict[str, str] = {}
        for name in agents:
            executable = shutil.which(name)
            if executable is None:
                raise InstallError(f"{name} CLI not found on PATH. Install it or select another --agent.")
            executables[name] = executable
        command = _command(allow_write)
        conflicts: list[str] = []
        claude_exists = False
        if 'claude' in agents:
            result = _claude(executables['claude'], 'get', NAME)
            if result.returncode not in (0, 1):
                raise InstallError("Cannot inspect existing Claude Code registration; no changes made.")
            claude_exists = result.returncode == 0
            if claude_exists:
                conflicts.append('Claude Code user registration: b24-mcp')
        codex_path = Path.home() / '.codex' / 'config.toml'
        if 'codex' in agents:
            original, updated, codex_exists = _codex_plan(codex_path, command, force)
            if codex_exists:
                conflicts.append(f'Codex {codex_path}: [mcp_servers.b24-mcp]')
        if conflicts:
            sys.stderr.write(redact('Will replace:\n' + '\n'.join('  ' + c for c in conflicts)
                                    + '\nWith command: ' + json.dumps(command) + '\n'))
            if not force:
                raise InstallError('Existing registration preserved. Re-run with --force to replace it.')
        if 'claude' in agents:
            if claude_exists:
                result = _claude(executables['claude'], 'remove', '--scope', 'user', NAME)
                if result.returncode:
                    raise InstallError('Could not remove Claude Code user registration; check its scope. No add attempted.')
            result = _claude(executables['claude'], 'add', '--scope', 'user', '--transport', 'stdio',
                             NAME, '--', *command)
            if result.returncode:
                raise InstallError('Claude Code registration failed. Check the CLI and retry; --force may be needed.')
            print('Registered b24-mcp in Claude Code (scope user).')
        if 'codex' in agents:
            _write_codex(codex_path, original, updated)
            print(redact(f'Registered b24-mcp in Codex: {codex_path}'))
        print('No webhook was written to agent configs. Credentials are loaded by the server.')
        return 0
    except InstallError as exc:
        sys.stderr.write('[b24-mcp] ' + redact(str(exc)) + '\n')
        return 2
