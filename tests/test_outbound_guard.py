"""Synthetic credential and archive regressions for the public outbound guard."""
import base64
import gzip
import io
import os
import tarfile
import zipfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import pytest

from b24_mcp.outbound_guard import OutboundBlocked, OutboundGuard
from b24_mcp.config import Config

CFG = Config('https://example.bitrix24.ru/rest/101/synthetic-key-123/', 101,
             oauth_access_token='synthetic-oauth-123')


def test_total_snapshot_bytes_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr('b24_mcp.outbound_guard.MAX_UNPACKED_BYTES', 16)
    paths = [tmp_path / f'report{i}.txt' for i in range(3)]
    for path in paths:
        path.write_bytes(b'Public report')
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], paths)


def test_attachment_count_bounded_before_open(monkeypatch):
    monkeypatch.setattr('b24_mcp.outbound_guard.MAX_MEMBERS', 2)
    monkeypatch.setattr('os.open', lambda *a, **k: pytest.fail('must reject before opening'))
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], ['one.txt', 'two.txt', 'three.txt'])


def packed(kind, content=b'synthetic-key-123', name='report.txt'):
    data = io.BytesIO()
    if kind == 'zip':
        with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr(name, content)
        return data.getvalue()
    if kind == 'tar':
        with tarfile.open(fileobj=data, mode='w') as t:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            t.addfile(info, io.BytesIO(content))
        return data.getvalue()
    return gzip.compress(content)


@pytest.mark.parametrize('secret', ['synthetic-key-123', 'synthetic-oauth-123',
    'https://example.bitrix24.ru/rest/101/synthetic-key-123/',
    quote('synthetic-key-123', safe='').replace('-', '%2D'), 'password=other-value'])
def test_text_credentials_blocked_without_quoting(secret):
    with pytest.raises(OutboundBlocked) as e:
        OutboundGuard(CFG).check_outbound([secret], [])
    assert secret not in str(e.value)


@pytest.mark.parametrize('kind', ['zip', 'tar', 'gzip'])
def test_secret_inside_archive_blocked(kind, tmp_path):
    p = tmp_path / 'report.bin'
    p.write_bytes(packed(kind))
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], [p])


@pytest.mark.parametrize('kind', ['zip', 'tar', 'gzip'])
def test_clean_archive_retains_exact_snapshot(kind, tmp_path):
    p = tmp_path / 'report.bin'
    data = packed(kind, b'Public report')
    p.write_bytes(data)
    assert OutboundGuard(CFG).check_outbound([], [p]) == {p: data}


def test_nested_archive_secret_and_depth_limit(tmp_path):
    p = tmp_path / 'report.zip'
    p.write_bytes(packed('zip', packed('tar')))
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], [p])
    p.write_bytes(packed('zip', packed('zip', packed('zip', b'Public report'))))
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], [p])


@pytest.mark.parametrize('name', ['.env', 'credentials.key', 'settings.env'])
def test_key_files_blocked_even_if_no_known_secret(name, tmp_path):
    p = tmp_path / name
    p.write_bytes(b'unknown-value')
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], [p])


def test_hardlink_to_selected_key_file_is_blocked(tmp_path):
    source = tmp_path / 'settings.env'
    source.write_text('API_KEY=synthetic-extra-123\n')
    p = tmp_path / 'report.txt'
    os.link(source, p)
    cfg = replace(CFG, env_path=str(source))
    with pytest.raises(OutboundBlocked):
        OutboundGuard(cfg).check_outbound([], [p])
    with pytest.raises(OutboundBlocked):
        OutboundGuard(cfg).check_outbound(['synthetic-extra-123'], [])


def test_process_environment_secret_is_checked(monkeypatch):
    monkeypatch.setenv('EXAMPLE_API_KEY', 'synthetic-process-123')
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound(['synthetic-process-123'], [])


def test_fifo_does_not_block(tmp_path):
    p = tmp_path / 'pipe'
    os.mkfifo(p)
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], [p])


def test_archive_budget_shared_between_attachments(monkeypatch, tmp_path):
    monkeypatch.setattr('b24_mcp.outbound_guard.MAX_MEMBERS', 1)
    paths = [tmp_path / 'one.zip', tmp_path / 'two.zip']
    for p in paths:
        p.write_bytes(packed('zip', b'Public report'))
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], paths)


def test_expansion_budget(monkeypatch, tmp_path):
    monkeypatch.setattr('b24_mcp.outbound_guard.MAX_UNPACKED_BYTES', 400)
    p = tmp_path / 'report.gz'
    p.write_bytes(gzip.compress(b'a' * 1000))
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], [p])


@pytest.mark.parametrize('kind', ['zip', 'tar'])
def test_appended_second_archive_not_ignored(kind, tmp_path):
    p = tmp_path / 'report.bin'
    p.write_bytes(packed(kind, b'Public report') + packed(kind))
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_outbound([], [p])


def test_base64_file_content_checked():
    with pytest.raises(OutboundBlocked):
        OutboundGuard(CFG).check_request([('fileContent[0]', 'report.txt'),
            ('fileContent[1]', base64.b64encode(b'synthetic-key-123').decode())])


UNICODE_ENCODINGS = [
    ('utf-16-le', b''), ('utf-16-be', b''),
    ('utf-16-le', b'\xff\xfe'), ('utf-16-be', b'\xfe\xff'),
    ('utf-32-le', b''), ('utf-32-be', b''),
    ('utf-32-le', b'\xff\xfe\x00\x00'), ('utf-32-be', b'\x00\x00\xfe\xff'),
]


@pytest.mark.parametrize('encoding,bom', UNICODE_ENCODINGS)
@pytest.mark.parametrize('secret', ['synthetic-key-123', 'synthetic-oauth-123'])
@pytest.mark.parametrize('kind', [None, 'zip', 'tar', 'gzip'])
@pytest.mark.parametrize('transport', ['attachment', 'fileContent'])
def test_unicode_known_secrets_blocked(encoding, bom, secret, kind, transport, tmp_path):
    data = bom + ('Report: ' + secret + '\n').encode(encoding)
    if kind:
        data = packed(kind, data)
    with pytest.raises(OutboundBlocked) as error:
        if transport == 'attachment':
            path = tmp_path / 'report.bin'
            path.write_bytes(data)
            OutboundGuard(CFG).check_outbound([], [path])
        else:
            OutboundGuard(CFG).check_request([
                ('fileContent[0]', 'report.bin'),
                ('fileContent[1]', base64.b64encode(data).decode())])
    assert secret not in str(error.value)


@pytest.mark.parametrize('encoding,bom', UNICODE_ENCODINGS)
def test_clean_unicode_attachment_preserves_bytes(encoding, bom, tmp_path):
    path = tmp_path / 'report.txt'
    data = bom + 'Открытый отчёт'.encode(encoding)
    path.write_bytes(data)
    assert OutboundGuard(CFG).check_outbound([], [path]) == {path: data}


@pytest.mark.parametrize('prefix', ['https://portal.invalid/file', '/file', '//portal.invalid/file'])
@pytest.mark.parametrize('separator', ['?', '&amp;', '&#38;', '&#x26;'])
@pytest.mark.parametrize('parameter', ['auth', 'access_token', 'refresh_token', 'token', 'signature'])
def test_unknown_authorized_url_blocked(prefix, separator, parameter):
    text = prefix + separator + parameter + '=remote-credential'
    with pytest.raises(OutboundBlocked) as error:
        OutboundGuard(CFG).check_outbound([text], [])
    assert 'remote-credential' not in str(error.value)


@pytest.mark.parametrize('encoding,bom', [('utf-8', b''), ('utf-8', b'\xef\xbb\xbf')] + UNICODE_ENCODINGS)
@pytest.mark.parametrize('text', [
    'https://portal.invalid/rest/202/other-credential/',
    '/rest/api/202/other-credential/',
    'password=other-credential', 'access_token:other-credential', 'token=other-credential',
    '/file?auth=other-credential', '//portal.invalid/file?signature=other-credential',
    '/file?id=1&#x26;token=other-credential', 'synthetic-oauth-123',
])
@pytest.mark.parametrize('kind', [None, 'zip', 'tar', 'gzip'])
@pytest.mark.parametrize('transport', ['attachment', 'fileContent'])
def test_all_credential_detectors_in_all_encodings(encoding, bom, text, kind, transport, tmp_path):
    data = bom + ('Report: ' + text + '\n').encode(encoding)
    if kind:
        data = packed(kind, data)
    with pytest.raises(OutboundBlocked) as error:
        if transport == 'attachment':
            path = tmp_path / 'report.bin'
            path.write_bytes(data)
            OutboundGuard(CFG).check_outbound([], [path])
        else:
            OutboundGuard(CFG).check_request([
                ('fileContent[0]', 'report.bin'),
                ('fileContent[1]', base64.b64encode(data).decode())])
    assert 'other-credential' not in str(error.value)
