"""Офлайн-контракт чтения IM: лимиты, read-only и приватность вложений."""
import io
import json
import traceback
import urllib.error

import pytest

from b24_mcp import im_read
from b24_mcp.client import B24Error, _READ_METHODS


class FakeClient:
    user_id = 7001

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def call(self, method, params=None):
        assert method in _READ_METHODS
        self.calls.append((method, params or {}))
        response = self.responses.get(method, {})
        if isinstance(response, Exception):
            raise response
        return response(params or {}) if callable(response) else response


def recent(did="chat12", **extra):
    return dict(id=did, chat_id=12, type="chat", title="Название",
                counter=3, last_id=100, message={"text": "последнее"},
                chat={"type": "chat", "entity_type": "", "mute_list": []}, **extra)


def client_with(items, **responses):
    return FakeClient({"im.recent.list": {"items": items, "hasMore": False},
                       "im.counters.get": {"TYPE": {"ALL": 3}, "CHAT_MUTED": {}},
                       **responses})


def test_overview_two_reads_muted_and_clamps():
    muted = recent("chat13")
    muted["chat"]["mute_list"] = {"7001": True}
    c = client_with([recent(), muted])
    result = im_read.im_overview(c, limit=999, max_chars=4)
    assert len(c.calls) == 2
    assert c.calls[0][1]["LIMIT"] == 100
    assert result["items"][0]["dialog_id"] == "chat12"
    assert result["items"][0]["snippet"] == "после"[:4]
    assert result["count"] == 1
    assert result["items"][0]["mentioned"] is None
    assert result["warnings"]
    assert len(im_read.im_overview(c, include_muted=True)["items"]) == 2


def test_overview_types_cursor_and_unknown_fields():
    rows = [recent("42"), recent(), recent("chat14"), recent("chat15"), {"id": "chat16"}]
    rows[0]["type"] = "user"
    rows[2]["chat"]["type"] = "channel"
    rows[3]["chat"]["entity_type"] = "TASKS"
    c = client_with(rows)
    c.responses["im.recent.list"]["hasMore"] = True
    out = im_read.im_overview(c, limit=5, offset=10)
    assert [r["type"] for r in out["items"]] == ["private", "group", "channel", "task", None]
    assert out["next_offset"] == 15
    assert out["items"][-1]["unread_count"] is None
    assert out["items"][-1]["title"] is None
    assert out["items"][-1]["snippet"] is None
    assert out["warnings"]


def test_missing_methods_and_fields_warn_not_empty_success():
    c = FakeClient({"im.recent.list": B24Error("im.recent.list", "ERROR_METHOD_NOT_FOUND", "gone")})
    out = im_read.im_overview(c)
    assert out["items"] is None and out["warnings"]
    out = im_read.im_overview(FakeClient())
    assert out["items"] is None and out["counters"] is None and out["warnings"]


@pytest.mark.parametrize("method,scope", [("im.recent.list", "im"), ("disk.file.get", "disk")])
def test_access_denied_names_scope(method, scope, tmp_path, monkeypatch):
    monkeypatch.setenv("B24_CHAT_FILE_DIR", str(tmp_path))
    c = FakeClient({method: B24Error(method, "INSUFFICIENT_SCOPE", "denied")})
    with pytest.raises(RuntimeError, match=rf"scope.*{scope}"):
        if scope == "disk":
            im_read.chat_file(c, 5)
        else:
            im_read.im_overview(c)


def test_unread_uses_read_boundary_and_mentions_not_read_receipts():
    c = client_with([recent()], **{"im.dialog.messages.get": {"messages": [
        {"id": 99, "text": "old", "author_id": 2},
        {"id": 101, "text": "[USER=7001]Example User[/USER] hello", "author_id": 2},
        {"id": 102, "text": "[USER=70010]Другой[/USER]", "author_id": 2},
        {"id": 103, "text": "own", "author_id": 7001},
    ]}})
    out = im_read.im_unread(c, mentions_only=True, max_chars=7)
    assert c.calls[0][1]["MENTION_ONLY"] == "Y"
    assert c.calls[2] == ("im.dialog.messages.get", {"DIALOG_ID": "chat12", "FIRST_ID": 100, "LIMIT": 20})
    assert [m["id"] for m in out["items"][0]["messages"]] == [101]
    assert len(out["items"][0]["messages"][0]["text"]) == 7


def test_unread_bounds_even_if_portal_ignores_limit():
    msgs = [{"id": n, "author_id": 2, "unread": True, "text": "x" * 10000} for n in range(101, 180)]
    c = client_with([recent(f"chat{n}") for n in range(1, 41)], **{"im.dialog.messages.get": {"messages": msgs}})
    out = im_read.im_unread(c, max_chats=999, per_chat=999, max_chars=99999)
    assert out["count"] == 30
    assert len(c.calls) == 32
    assert all(len(r["messages"]) == 50 for r in out["items"])
    assert all(len(r["messages"][0]["text"]) == 4000 for r in out["items"])
    assert out["items"][0]["next_first_id"] == 150


def test_unread_missing_boundary_and_flag_does_not_invent_unread():
    row = recent()
    del row["last_id"]
    c = client_with([row], **{"im.dialog.messages.get": {"messages": [{"id": 5, "text": "?"}]}})
    out = im_read.im_unread(c)
    assert out["items"][0]["messages"] is None
    assert out["warnings"]


def test_muted_private_dialog_uses_chat_id_not_user_id():
    row = recent("42")
    row["type"] = "user"
    row.pop("chat")
    c = client_with([row])
    c.responses["im.counters.get"]["CHAT_MUTED"] = {"12": 3}
    assert im_read.im_overview(c)["items"] == []
    assert im_read.im_overview(c, include_muted=True)["items"][0]["muted"] is True


def test_unread_cursor_is_consumable():
    c = client_with([recent()], **{"im.dialog.messages.get": {"messages": [
        {"id": 103, "text": "next", "author_id": 2}]}})
    out = im_read.im_unread(c, first_ids={"chat12": 102})
    assert c.calls[-1][1]["FIRST_ID"] == 102
    assert out["items"][0]["messages"][0]["id"] == 103


def test_unread_unknown_owner_does_not_claim_mention_filter_complete():
    c = client_with([recent()], **{"im.dialog.messages.get": {"messages": [{
        "id": 101, "text": "[USER=7001]Example User[/USER]", "author_id": 2}]}})
    c.user_id = None
    out = im_read.im_unread(c, mentions_only=True)
    assert out["items"][0]["messages"] is None
    assert out["warnings"]


def test_unread_missing_mention_text_is_unknown():
    c = client_with([recent()], **{"im.dialog.messages.get": {"messages": [{
        "id": 101, "author_id": 2}]}})
    out = im_read.im_unread(c, mentions_only=True)
    assert out["items"][0]["messages"] is None and out["warnings"]


def test_overview_clips_title_and_keeps_unknown_pagination():
    row = recent()
    row["title"] = "x" * 10000
    c = client_with([row])
    del c.responses["im.recent.list"]["hasMore"]
    out = im_read.im_overview(c)
    assert len(out["items"][0]["title"]) <= 500
    assert out["warnings"]


def test_overview_recognizes_new_task_card_chat():
    row = recent()
    row["chat"]["entity_type"] = "TASKS_TASK"
    assert im_read.im_overview(client_with([row]))["items"][0]["type"] == "task"


def test_post_only_requests_channel_page_from_server():
    c = client_with([])
    im_read.post_comments(c, post_id=500)
    assert c.calls[0][1]["ONLY_CHANNEL"] == "Y"


def test_file_existing_destination_refused_before_download(tmp_path, monkeypatch):
    monkeypatch.setenv("B24_CHAT_FILE_DIR", str(tmp_path))
    destination = tmp_path / "existing"
    destination.write_text("untouched")
    c = file_client()
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("download attempted"))
    with pytest.raises(ValueError):
        im_read.chat_file(c, 5, saved_path="existing")
    assert not c.calls
    assert destination.read_text() == "untouched"


def test_search_uses_public_server_method_author_locally_and_cursor():
    c = FakeClient({"im.dialog.messages.search": {"messages": [
        {"id": 9, "authorId": 2, "text": "needle"},
        {"id": 8, "authorId": 3, "text": "needle"},
    ]}})
    out = im_read.im_search(c, text="needle", author_id=2, chat_id=12, per_chat=2, last_id=10)
    assert c.calls == [("im.dialog.messages.search", {"CHAT_ID": 12, "SEARCH_MESSAGE": "needle",
                       "ORDER": {"ID": "DESC"}, "LIMIT": 2, "LAST_ID": 10})]
    assert [m["id"] for m in out["items"]] == [9]
    assert out["scanned_messages"] == 2
    assert out["next_last_id"] == 8


def test_search_recent_scope_and_short_text_local_filter():
    c = client_with([recent()], **{"im.dialog.messages.search": {"messages": [
        {"id": 9, "text": "AB", "author_id": 2}, {"id": 8, "text": "zzz", "author_id": 2}]}})
    out = im_read.im_search(c, text="ab", per_chat=2)
    assert out["scanned_chats"] == 1 and out["scanned_messages"] == 2
    assert [m["id"] for m in out["items"]] == [9]
    assert out["scope"] == "recent_dialogs"
    assert out["chat_cursors"] == {"chat12": 8}
    assert "SEARCH_MESSAGE" not in c.calls[-1][1]


def test_search_private_chat_resolution_and_missing_id():
    c = FakeClient({"im.chat.get": {"id": 22}, "im.dialog.messages.search": {"messages": []}})
    im_read.im_search(c, text="test", dialog_id="42")
    assert c.calls[0] == ("im.chat.get", {"DIALOG_ID": "42"})
    assert c.calls[1][1]["CHAT_ID"] == 22
    out = im_read.im_search(FakeClient(), text="test", dialog_id="42")
    assert out["warnings"] and out["items"] is None


def test_search_requires_query_and_missing_messages_warn():
    with pytest.raises(ValueError):
        im_read.im_search(FakeClient())
    out = im_read.im_search(FakeClient(), author_id=2, chat_id=12)
    assert out["items"] is None and out["warnings"]


SECRET_URL = "https://files.invalid/download?auth=never-emit-this-token"


def file_client(**fields):
    return FakeClient({"disk.file.get": {"NAME": "hello.txt", "SIZE": "3", "TYPE": "file",
                                        "DOWNLOAD_URL": SECRET_URL, **fields}})


def test_file_safe_output_and_content(tmp_path, monkeypatch):
    monkeypatch.setenv("B24_CHAT_FILE_DIR", str(tmp_path))
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(b"abc"))
    out = im_read.chat_file(file_client(), 5)
    assert set(out) == {"saved_path", "name", "size", "type"}
    assert out["name"] == "hello.txt" and out["size"] == 3
    from pathlib import Path
    assert Path(out["saved_path"]).read_bytes() == b"abc"
    assert SECRET_URL not in json.dumps(out)


@pytest.mark.parametrize('name', [
    'file?auth=remote-credential',
    'file?token=remote-credential.txt',
    'file?id=1&amp;signature=remote-credential',
    'file?%61uth=remote-credential',
    'file?%2574oken=remote-credential',
])
@pytest.mark.parametrize('facade', [False, True])
def test_portal_filename_cleaned_before_path_normalization(name, facade, tmp_path, monkeypatch):
    from pathlib import Path
    from b24_mcp import server

    monkeypatch.setenv('B24_CHAT_FILE_DIR', str(tmp_path))
    monkeypatch.setattr('urllib.request.urlopen', lambda *args, **kwargs: io.BytesIO(b'abc'))
    client = file_client(NAME=name)
    if facade:
        monkeypatch.setattr(server, '_client', lambda: client)
        out = server.chat_file(5)
    else:
        out = im_read.chat_file(client, 5)
    assert 'remote-credential' not in json.dumps(out)
    path = Path(out['saved_path'])
    assert path.is_relative_to(tmp_path)
    assert path.read_bytes() == b'abc'
    assert 'remote-credential' not in path.name
    assert 'remote-credential' not in str(list(tmp_path.iterdir()))


@pytest.mark.parametrize("size", [10 * 1024 * 1024 + 1, None, "garbage", -1])
def test_file_refuses_size_before_download(size, tmp_path, monkeypatch):
    monkeypatch.setenv("B24_CHAT_FILE_DIR", str(tmp_path))
    before = set(tmp_path.iterdir())
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("download attempted"))
    with pytest.raises(ValueError):
        im_read.chat_file(file_client(SIZE=size), 5)
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize("destination", ["../escape.txt", "/tmp/outside-b24-sandbox.txt", "link/escape.txt"])
def test_file_rejects_escape_before_rest(destination, tmp_path, monkeypatch):
    root = tmp_path / "sandbox"
    root.mkdir()
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv("B24_CHAT_FILE_DIR", str(root))
    c = file_client()
    with pytest.raises(ValueError):
        im_read.chat_file(c, 5, saved_path=destination)
    assert not c.calls


def test_file_refuses_existing_symlink_and_stream_overflow(tmp_path, monkeypatch):
    monkeypatch.setenv("B24_CHAT_FILE_DIR", str(tmp_path))
    (tmp_path / "target").write_text("untouched")
    (tmp_path / "link").symlink_to(tmp_path / "target")
    c = file_client()
    with pytest.raises(ValueError):
        im_read.chat_file(c, 5, saved_path="link")
    assert not c.calls
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(b"x" * (10 * 1024 * 1024 + 1)))
    with pytest.raises(ValueError):
        im_read.chat_file(file_client(), 5)
    assert (tmp_path / "target").read_text() == "untouched"


def test_file_download_error_hides_url_even_in_traceback_and_mcp_log(tmp_path, monkeypatch, caplog):
    from b24_mcp import server as mcp_server
    monkeypatch.setenv("B24_CHAT_FILE_DIR", str(tmp_path))
    monkeypatch.setattr(mcp_server, "_client", file_client)

    def fail(*a, **k):
        raise urllib.error.URLError(SECRET_URL)

    monkeypatch.setattr("urllib.request.urlopen", fail)
    with pytest.raises(RuntimeError) as exc:
        mcp_server.chat_file(5)
    rendered = "".join(traceback.format_exception(exc.type, exc.value, exc.tb))
    assert "never-emit-this-token" not in rendered + caplog.text
    assert "https://files.invalid" not in rendered + caplog.text


def test_file_missing_method_is_unavailable_not_missing_file(tmp_path, monkeypatch):
    monkeypatch.setenv("B24_CHAT_FILE_DIR", str(tmp_path))
    c = FakeClient({"disk.file.get": B24Error("disk.file.get", "METHOD_NOT_FOUND", SECRET_URL)})
    with pytest.raises(im_read.AttachmentUnavailable, match="disk.file.get.*недоступен") as exc:
        im_read.chat_file(c, 5)
    assert "https://files.invalid" not in "".join(traceback.format_exception(exc.type, exc.value, exc.tb))






@pytest.mark.parametrize("query,row", [({"author_id": 2}, {"id": 7, "text": "hello"}),
                                      ({"text": "ab"}, {"id": 7, "author_id": 2})])
def test_search_missing_filter_fields_reports_incomplete(query, row):
    c = FakeClient({"im.dialog.messages.search": {"messages": [row]}})
    result = im_read.im_search(c, chat_id=12, **query)
    assert result["warnings"]
    assert result["items"] is None and result["count"] is None


def test_search_recent_includes_private_and_group_dialogs():
    def recent_page(params):
        assert "ONLY_CHANNEL" not in params
        return {"items": [recent()], "hasMore": False}
    c = FakeClient({"im.recent.list": recent_page, "im.dialog.messages.search": {"messages": []}})
    assert im_read.im_search(c, text="query")["scanned_chats"] == 1


def test_post_comments_public_search_thread_filter_cursor():
    def search(p):
        if p["CHAT_ID"] == 12:
            assert p["LAST_ID"] == 501 and p["LIMIT"] == 1
            return {"messages": [{"id": 500, "chatId": 12}],
                    "commentInfo": [{"messageId": 500, "chatId": 99, "dialogId": "chat99"}]}
        assert p["CHAT_ID"] == 99 and p["LAST_ID"] == 100
        return {"messages": [{"id": 90, "text": "wanted"}, {"id": 89, "text": "other"}]}

    c = FakeClient({"im.dialog.messages.search": search})
    out = im_read.post_comments(c, url="https://example.bitrix24.ru/online/?IM_DIALOG=chat12&IM_MESSAGE=500",
                                text="want", limit=2, last_id=100)
    assert out["dialog_id"] == "chat99"
    assert out["next_last_id"] == 89
    assert [m["id"] for m in out["items"]] == [90]
    assert all("getContext" not in m for m, _ in c.calls)


def test_post_comments_missing_filter_text_warns():
    def search(p):
        if p["CHAT_ID"] == 12:
            return {"messages": [{"id": 500, "chatId": 12}],
                    "commentInfo": [{"messageId": 500, "chatId": 99}]}
        return {"messages": [{"id": 90, "author_id": 2}]}
    out = im_read.post_comments(FakeClient({"im.dialog.messages.search": search}),
                                post_id=500, chat_id=12, text="test")
    assert out["items"] is None and out["warnings"]


def test_post_id_only_scans_bounded_recent_channels():
    row = recent()
    row["chat"]["type"] = "channel"
    c = client_with([row], **{"im.dialog.messages.search": {"messages": [{"id": 500, "chatId": 12}],
                                                          "commentInfo": []}})
    out = im_read.post_comments(c, post_id=500)
    assert out["items"] is None and out["warnings"]
    assert out["scanned_chats"] == 1


@pytest.mark.parametrize("response", [{}, {"messages": [{"id": 500, "chatId": 12}]},
    {"messages": [{"id": 499, "chatId": 12}], "commentInfo": [{"messageId": 500, "chatId": 99}]}])
def test_post_comments_missing_fields_never_invents_thread(response):
    c = FakeClient({"im.dialog.messages.search": response})
    out = im_read.post_comments(c, post_id=500, chat_id=12)
    assert out["items"] is None and out["warnings"]


def test_post_comments_mismatched_link_rejected_without_calls():
    c = FakeClient()
    with pytest.raises(ValueError):
        im_read.post_comments(c, post_id=501, url="https://example.bitrix24.ru/online/?IM_DIALOG=chat12&IM_MESSAGE=500")
    assert c.calls == []


def test_overview_ignored_mention_filter_does_not_confirm_mentions():
    mentioned = recent('chat13')
    mentioned['message']['text'] = '[USER=7001]Example User[/USER]'
    c = client_with([recent(), mentioned, {'id': 'chat14'}])
    out = im_read.im_overview(c, mentions_only=True)
    assert [row['mentioned'] for row in out['items']] == [None, True, None]
    assert any('mentioned=null' in w for w in out['warnings'])
    assert len(c.calls) == 2  # No unbounded history scan to verify the filter.
