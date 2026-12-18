"""Local outbound checks. Standard library only; errors never quote input data.

Archive budgets are shared by all attachments in one check: 1,000 members,
50 MiB expanded bytes, two archive layers (tar.gz counts as one container).
Input snapshots are additionally limited to 1,000 files and 50 MiB in total.
No extraction to the filesystem; bounded stream reads also bound decompression.
"""
from __future__ import annotations

import base64
import binascii
import importlib
import io
import os
import re
import stat
import sys
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import unquote, unquote_plus, urlsplit, parse_qsl

from .authorization import contains_authorization
from .config import Config

EXIT_OUTBOUND_BLOCKED = 9
MAX_MEMBERS = 1000
MAX_UNPACKED_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_DEPTH = 2
_MANUAL = 'не могу проверить содержимое, отправь вручную'
_SECRET_NAME = re.compile(r'TOKEN|SECRET|PASSWORD|PASS|KEY|WEBHOOK|AUTH|CREDENTIAL|DSN', re.I)
_WEBHOOK = re.compile(r'/rest/(?:api/)?\d+/([^/\s\'\"]+)')
_URL = re.compile(r'[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\'\"]+')


class OutboundBlocked(RuntimeError):
    """Local refusal, never an ambiguous portal write outcome."""
    exit_code = EXIT_OUTBOUND_BLOCKED


class _Budget:
    def __init__(self):
        self.members = 0
        self.size = 0

    def member(self):
        self.members += 1
        if self.members > MAX_MEMBERS:
            raise OutboundBlocked('слишком много членов архива; ' + _MANUAL)

    def read(self, stream):
        return self.charge(stream.read(MAX_UNPACKED_BYTES - self.size + 1))

    def charge(self, data):
        self.size += len(data)
        if self.size > MAX_UNPACKED_BYTES:
            raise OutboundBlocked('превышен распакованный объём архива; ' + _MANUAL)
        return data


class OutboundGuard:
    def __init__(self, config: Config, *, command: str = '', recipient: str = ''):
        self.config = config
        self.command = command
        self.recipient = recipient
        self._secrets: dict[str, str] = {}
        self._paths: set[Path] = set()
        self._identities: set[tuple[int, int]] = set()
        self._collected = False

    def _add(self, value, label='секрет'):
        if isinstance(value, str) and len(value) >= 8:
            self._secrets.setdefault(value, label)

    def _webhook(self, value):
        self._add(value.rstrip('/'), 'адрес вебхука')
        self._add(value.rstrip('/') + '/', 'адрес вебхука')
        match = _WEBHOOK.search(value)
        if match:
            self._add(match[1], 'токен вебхука')
            self._add(unquote(match[1]), 'токен вебхука')

    def _collect(self):
        self._webhook(self.config.webhook)
        for field in ('oauth_access_token', 'oauth_refresh_token', 'oauth_client_secret',
                      'work_reports_hash', 'followups_hash'):
            self._add(getattr(self.config, field, None))
        # Only the selected public-package configuration is a key source.
        # Never inspect unrelated applications or private integration files.
        for key, value in os.environ.items():
            if _SECRET_NAME.search(key) and not re.search(
                    r'_(?:ID|HOST|HOSTNAME|USER|USERNAME|LOGIN|PORT|URL)$', key, re.I):
                self._add(value)
        selected = getattr(self.config, 'env_path', None)
        paths = [Path(selected).expanduser()] if selected else []
        for path in paths:
            self._paths.add(path.resolve())
            try:
                info = path.stat()
            except FileNotFoundError:
                # A dangling symlink is an existing but unreadable key source.
                if path.is_symlink():
                    raise OutboundBlocked('не могу прочитать файл с ключами') from None
                continue
            self._identities.add((info.st_dev, info.st_ino))
            if not stat.S_ISREG(info.st_mode):
                raise OutboundBlocked('не могу прочитать файл с ключами')
            content = path.read_text(encoding='utf-8')
            self._env(content)
        self._collected = True

    def _env(self, content):
        for raw in content.splitlines():
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('export '):
                line = line[7:].lstrip()
            key, sep, value = line.partition('=')
            key, value = key.strip(), value.strip()
            if not sep or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
                raise OutboundBlocked('ошибка разбора файла с ключами')
            # Retain the literal loader value too: config.py does not strip
            # inline comments. Also recognize conventional dotenv comments.
            literal = value.strip('"').strip("'")
            if value.startswith(('"', "'")):
                quote = value[0]
                end = value.rfind(quote)
                if end == 0 or (value[end + 1:].strip() and not value[end + 1:].lstrip().startswith('#')):
                    raise OutboundBlocked('ошибка разбора файла с ключами')
                value = value[1:end]
            else:
                value = re.split(r'\s+#', value, maxsplit=1)[0].rstrip()
            safe_name = re.search(r'_(?:ID|HOST|HOSTNAME|USER|USERNAME|LOGIN|PORT)$', key, re.I)
            safe_name = safe_name or key.upper().endswith('TOKEN_URL')
            if _SECRET_NAME.search(key) and not safe_name:
                self._add(literal)
                self._add(value)
                if _WEBHOOK.search(value):
                    self._webhook(value)
            # Credentials in a URL are secrets even in an innocently named value.
            for match in _URL.finditer(value):
                try:
                    password = urlsplit(match[0]).password
                except ValueError:
                    raise OutboundBlocked('ошибка разбора URL в файле с ключами') from None
                if password:
                    self._add(password)
                    self._add(unquote(password))

    def _text(self, value, location='тексте'):
        for form in (value, unquote(value), unquote_plus(value)):
            if contains_authorization(form) or re.search(
                    r'(?i)\b(?:password|access_token|refresh_token|token|client_secret|api_key)\s*[=:]\s*[^\s]+', form):
                raise OutboundBlocked('учётные данные в ' + location)
            for secret, label in self._secrets.items():
                if secret in form:
                    raise OutboundBlocked(f'{label} в {location}')

    @staticmethod
    def _key_name(name):
        name = Path(name).name.lower()
        return name == '.env' or name.endswith(('.env', '.key'))

    @staticmethod
    def _decoder(name):
        try:
            return importlib.import_module(name)
        except ImportError:
            raise OutboundBlocked('недоступен декодер архива; ' + _MANUAL) from None

    @staticmethod
    def _inflate(data, budget, compression, decoder):
        # File wrappers can silently ignore foreign trailing streams. Consume
        # each stream explicitly, counting even empty streams against the budget.
        magic = {'gzip': b'\x1f\x8b', 'bz2': b'BZh', 'lzma': b'\xfd7zXZ\x00'}[compression]
        parts = []
        while data:
            if not data.startswith(magic):
                raise OutboundBlocked('непроверяемый хвост сжатого потока; ' + _MANUAL)
            budget.member()
            if compression == 'gzip':
                stream = decoder.decompressobj(16 + decoder.MAX_WBITS)
            elif compression == 'bz2':
                stream = decoder.BZ2Decompressor()
            else:
                stream = decoder.LZMADecompressor(format=decoder.FORMAT_XZ)
            parts.append(budget.charge(stream.decompress(
                data, max_length=MAX_UNPACKED_BYTES - budget.size + 1)))
            if not stream.eof:
                raise OutboundBlocked('незавершённый сжатый поток; ' + _MANUAL)
            data = stream.unused_data
            # gzip permits zero padding; XZ permits it in multiples of four.
            if compression in ('gzip', 'lzma'):
                padding = len(data) - len(data.lstrip(b'\x00'))
                if compression == 'lzma' and padding % 4:
                    raise OutboundBlocked('некорректный хвост xz; ' + _MANUAL)
                data = data[padding:]
        return b''.join(parts)

    def _bytes(self, data, budget, depth=0, name=''):
        # Один набор детекторов для всех поддерживаемых кодировок, с BOM и без.
        # Проверяем декодированные представления, отправляем исходный снимок.
        for encoding in ('utf-8', 'utf-16-le', 'utf-16-be', 'utf-32-le', 'utf-32-be'):
            self._text(data.decode(encoding, errors='ignore'), 'вложении')
        for secret, label in self._secrets.items():
            # Явный порядок байтов покрывает BOM и его отсутствие, в том числе
            # внутри архивов и после декодирования fileContent из base64.
            if any(secret.encode(encoding) in data for encoding in (
                    'utf-8', 'utf-16-le', 'utf-16-be', 'utf-32-le', 'utf-32-be')):
                raise OutboundBlocked(f'{label} во вложении')
        if data.startswith((b'7z\xbc\xaf\x27\x1c', b'Rar!\x1a\x07')):
            raise OutboundBlocked('неподдерживаемый архив; ' + _MANUAL)
        is_zip = data.startswith((b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08')) or zipfile.is_zipfile(io.BytesIO(data))
        compression = ('gzip' if data.startswith(b'\x1f\x8b') else
                       'bz2' if data.startswith(b'BZh') else
                       'lzma' if data.startswith(b'\xfd7zXZ\x00') else None)
        # ZIP accepts arbitrary prefixes. Probe TAR independently, including old
        # TAR without ustar magic, so an appended ZIP cannot hide its contents.
        is_tar = False
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode='r:'):
                is_tar = True
        except tarfile.ReadError:
            if data[257:262] == b'ustar' or name.lower().endswith('.tar'):
                raise OutboundBlocked('повреждённый tar; ' + _MANUAL) from None
        if sum((is_zip, is_tar, bool(compression))) > 1:
            raise OutboundBlocked('неоднозначный формат архива; ' + _MANUAL)
        if not (is_zip or compression or is_tar):
            return
        if depth >= MAX_ARCHIVE_DEPTH:
            raise OutboundBlocked('превышена глубина архивов; ' + _MANUAL)
        if is_zip:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                members = archive.infolist()
                first_header = min((member.header_offset for member in members),
                                   default=archive.start_dir)
                # ZipFile selects the last central directory and silently skips
                # arbitrary prefixes/tails, including other complete archives.
                end = data.rfind(b'PK\x05\x06')
                if (first_header != 0 or end < 0 or end + 22 > len(data) or
                        end + 22 + int.from_bytes(data[end + 20:end + 22], 'little') != len(data)):
                    raise OutboundBlocked('непроверяемый префикс или хвост ZIP; ' + _MANUAL)
                for member in members:
                    budget.member()
                    self._text(member.filename, 'имени члена архива')
                    if member.flag_bits & 1:
                        raise OutboundBlocked('архив зашифрован; ' + _MANUAL)
                    if member.is_dir():
                        continue
                    if self._key_name(member.filename):
                        raise OutboundBlocked('член архива — файл с ключом')
                    if member.file_size > MAX_UNPACKED_BYTES - budget.size:
                        raise OutboundBlocked('превышен распакованный объём архива; ' + _MANUAL)
                    if member.compress_type == zipfile.ZIP_DEFLATED:
                        self._decoder('zlib')
                    with archive.open(member) as stream:
                        self._bytes(budget.read(stream), budget, depth + 1, member.filename)
        elif compression:
            decoder = self._decoder('zlib' if compression == 'gzip' else compression)
            unpacked = self._inflate(data, budget, compression, decoder)
            # gzip/bz2/xz around a tar is one archive layer, not two.
            try:
                with tarfile.open(fileobj=io.BytesIO(unpacked), mode='r:'):
                    compressed_tar = True
            except tarfile.ReadError:
                compressed_tar = False
            self._bytes(unpacked, budget, depth if compressed_tar else depth + 1)
        else:
            with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as archive:
                for member in archive:
                    budget.member()
                    self._text(member.name, 'имени члена архива')
                    if self._key_name(member.name):
                        raise OutboundBlocked('член архива — файл с ключом')
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise OutboundBlocked('ссылка или специальный член tar; ' + _MANUAL)
                    if member.size > MAX_UNPACKED_BYTES - budget.size:
                        raise OutboundBlocked('превышен распакованный объём архива; ' + _MANUAL)
                    with archive.extractfile(member) as stream:
                        self._bytes(budget.read(stream), budget, depth + 1, member.name)
                # tarfile stops at the first zero header. Only end markers and
                # zero padding may follow; a second TAR must not be ignored.
                if len(data) - archive.offset < 1024 or any(data[archive.offset:]):
                    raise OutboundBlocked('непроверяемый хвост TAR; ' + _MANUAL)

    def _audit(self, reason):
        # Never log recipient, paths, request text, or raw exception messages.
        import logging
        logging.getLogger(__name__).warning('outbound request blocked')

    def _run(self, operation):
        try:
            self._collected = False
            self._collect()
            return operation()
        except OutboundBlocked as error:
            self._audit(str(error))
            raise
        except (OSError, ValueError, RuntimeError, EOFError, binascii.Error,
                zipfile.BadZipFile, tarfile.TarError,
                getattr(sys.modules.get('zlib'), 'error', OSError),
                getattr(sys.modules.get('lzma'), 'LZMAError', OSError)):
            # Exception messages can include paths, values, or library input.
            reason = 'не могу прочитать ключи или проверить вложение; ' + _MANUAL
            self._audit(reason)
            raise OutboundBlocked(reason) from None

    def check_outbound(self, texts, attachments) -> dict[Path, bytes]:
        def check():
            for text in texts:
                self._text(str(text or ''))
            snapshots = {}
            budget = _Budget()
            if len(attachments) > MAX_MEMBERS:
                raise OutboundBlocked('слишком много вложений; ' + _MANUAL)
            input_bytes = 0
            for raw in attachments:
                path = Path(raw).expanduser()
                self._text(path.name, 'имени вложения')
                if self._key_name(path.name) or path.resolve() in self._paths:
                    raise OutboundBlocked('вложение — файл с ключом')
                # FIFO open must not block before fstat can reject it. The
                # descriptor binds identity and bytes to the same opened file.
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    info = os.fstat(stream.fileno())
                    if (info.st_dev, info.st_ino) in self._identities:
                        raise OutboundBlocked('вложение — файл с ключом')
                    if not stat.S_ISREG(info.st_mode):
                        raise OutboundBlocked('вложение — не обычный файл')
                    data = stream.read(MAX_UNPACKED_BYTES - input_bytes + 1)
                    input_bytes += len(data)
                    if input_bytes > MAX_UNPACKED_BYTES:
                        raise OutboundBlocked('превышен общий объём вложений; ' + _MANUAL)
                    # Callers upload exactly these checked bytes, never reopen the file.
                self._bytes(data, budget, name=path.name)
                snapshots[path] = data
            return snapshots
        return self._run(check)

    def check_request(self, body_pairs):
        """Check flattened form parameters; unwrap fileContent and batch query strings."""
        budget = _Budget()
        def check_pairs(pairs, depth=0):
            if depth > 4:
                raise OutboundBlocked('слишком сложные параметры запроса; ' + _MANUAL)
            for key, value in pairs:
                key, value = str(key), str(value)
                self._text(key)
                self._text(value)
                if re.search(r'(?:^|\[)fileContent\]?\[1\]$', key, re.I):
                    try:
                        data = base64.b64decode(value, validate=True)
                    except (ValueError, binascii.Error):
                        raise OutboundBlocked('не могу декодировать fileContent; ' + _MANUAL) from None
                    self._bytes(data, budget)
                elif key.lower() == 'filecontent':
                    raise OutboundBlocked('неизвестный формат fileContent; ' + _MANUAL)
                if key.startswith('cmd[') and '?' in value:
                    check_pairs(parse_qsl(value.split('?', 1)[1], keep_blank_values=True), depth + 1)
        self._run(lambda: check_pairs(body_pairs))


def check_outbound(texts, attachments, *, config=None, command='', recipient='') -> dict[Path, bytes]:
    if config is None:
        from .config import load
        config = load()
    return OutboundGuard(config, command=command, recipient=recipient).check_outbound(texts, attachments)
