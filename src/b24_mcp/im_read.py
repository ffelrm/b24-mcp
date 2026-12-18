"""Ограниченное read-only чтение IM по публичному REST-контракту.

Обзор не загружает историю. Все выдачи — проекции: служебные объекты и
авторизованные URL вложений никогда не возвращаются агенту.
"""
from __future__ import annotations

import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .authorization import redact_authorization
from .client import B24Error, Client
from .read_support import is_access_error

FILE_LIMIT = 10 * 1024 * 1024
_CHANNEL_TYPES = frozenset({"channel", "openChannel", "generalChannel"})
_MISSING_METHOD = frozenset({"ERROR_METHOD_NOT_FOUND", "METHOD_NOT_FOUND", "ERROR_METHOD_NOT_ALLOWED"})


def _clamp(value: int, maximum: int) -> int:
    return min(max(1, int(value)), maximum)


def _number(value: Any) -> int | None:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else None
    except (ValueError, TypeError):
        return None


def _bool(value: Any) -> bool | None:
    if value in (True, "Y", "1", 1):
        return True
    if value in (False, "N", "0", 0):
        return False
    return None


def _warn(warnings: list[str], text: str) -> None:
    if text not in warnings:
        warnings.append(text)


def _call(client: Client, method: str, params: dict, warnings: list[str]) -> Any:
    """Нет метода — неполная выдача; отказ доступа — понятная ошибка scope."""
    try:
        return client.call(method, params)
    except B24Error as exc:
        scope = "disk" if method.startswith("disk.") else "im"
        if is_access_error(exc.code):
            raise RuntimeError(f"Нет доступа к {method}: проверь scope '{scope}' и права владельца.") from None
        if exc.code in _MISSING_METHOD:
            _warn(warnings, f"Метод {method} недоступен на этом портале; данные не получены.")
            return None
        # Не переносим error_description в ошибки скачивания: он может содержать URL.
        if method == "disk.file.get":
            raise RuntimeError(f"disk.file.get: {exc.code}; не удалось получить метаданные.") from None
        raise


def _field(obj: dict, key: str, warnings: list[str], context: str) -> Any:
    value = obj.get(key)
    if value is None:
        _warn(warnings, f"{context}: нет поля {key}; значение неизвестно.")
    return value


def _recent(client: Client, limit: int, offset: int, warnings: list[str],
            *, unread_only: bool = False, mentions_only: bool = False,
            channels_only: bool = False) -> tuple[list | None, int | None]:
    params = {"LIMIT": limit, "OFFSET": offset, "GET_ORIGINAL_TEXT": "Y"}
    if unread_only:
        params["UNREAD_ONLY"] = "Y"
    if mentions_only:
        params["MENTION_ONLY"] = "Y"
    if channels_only:
        params["ONLY_CHANNEL"] = "Y"
    result = _call(client, "im.recent.list", params, warnings)
    if not isinstance(result, dict) or not isinstance(result.get("items"), list):
        _warn(warnings, "im.recent.list: нет массива items; список диалогов неизвестен.")
        return None, None
    more = _bool(_field(result, "hasMore", warnings, "im.recent.list"))
    return result["items"][:limit], offset + limit if more else None


def _dialog_id(row: dict) -> str | None:
    did = str(row.get("id") or "")
    if re.fullmatch(r"chat[1-9]\d*", did):
        return did
    if row.get("type") == "user" and did.isdigit() and int(did) > 0:
        return str(int(did))
    cid = _number(row.get("chat_id")) or _number((row.get("chat") or {}).get("id"))
    return f"chat{cid}" if cid and cid > 0 else None


def _chat_type(row: dict) -> str | None:
    if row.get("type") == "user":
        return "private"
    chat = row.get("chat") or {}
    if str(chat.get("entity_type") or "").upper() in {"TASKS", "TASK", "TASKS_TASK"} or chat.get("type") == "tasks":
        return "task"
    if chat.get("type") in _CHANNEL_TYPES:
        return "channel"
    return "group" if chat.get("type") else None


def _mention(text: Any, owner: int | None) -> bool | None:
    if not isinstance(text, str) or owner is None:
        return None
    return bool(re.search(rf"\[USER={owner}(?:\s[^\]]*)?\]", text, re.IGNORECASE))


def im_overview(client: Client, *, include_muted: bool = False, limit: int = 30,
                max_chars: int = 160, offset: int = 0, mentions_only: bool = False) -> dict:
    """Зови первым: одна recent-страница + счётчики, максимум два REST-вызова."""
    limit, max_chars, offset = _clamp(limit, 100), _clamp(max_chars, 500), max(0, int(offset))
    warnings: list[str] = []
    rows, cursor = _recent(client, limit, offset, warnings, unread_only=True, mentions_only=mentions_only)
    counters = _call(client, "im.counters.get", {}, warnings)
    totals = counters.get("TYPE") if isinstance(counters, dict) else None
    if not isinstance(totals, dict):
        totals = None
        _warn(warnings, "im.counters.get: нет TYPE; общие счётчики неизвестны.")
    else:
        totals = {k: _number(_field(totals, k, warnings, "im.counters.get / TYPE"))
                  for k in ("ALL", "NOTIFY", "CHAT", "LINES", "DIALOG", "MESSENGER")}
    muted_counters = counters.get("CHAT_MUTED") if isinstance(counters, dict) else None
    owner = _number(getattr(client, "user_id", None))
    items = [] if rows is not None else None
    seen: set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            _warn(warnings, "im.recent.list: элемент не объект; пропущен.")
            continue
        did = _dialog_id(row)
        if did in seen:
            continue
        if did:
            seen.add(did)
        else:
            _warn(warnings, "im.recent.list: нет корректного id диалога.")
        chat = row.get("chat") or {}
        mute_list = chat.get("mute_list")
        cid = str(_number(row.get("chat_id")) or (did or "").removeprefix("chat"))
        if isinstance(muted_counters, dict) and cid in muted_counters:
            muted = True
        elif isinstance(mute_list, dict) and owner is not None:
            muted = _bool(mute_list.get(str(owner), False))
        elif mute_list == []:
            muted = False
        elif isinstance(muted_counters, (dict, list)):
            muted = False
        else:
            muted = None
            _warn(warnings, "Нет CHAT_MUTED/mute_list; состояние уведомлений неизвестно.")
        if muted and not include_muted:
            continue
        message = row.get("message") or {}
        text = _field(message, "text", warnings, "recent.message")
        mentioned = True if _mention(text, owner) else None
        if mentioned is None:
            _warn(warnings, "recent не подтверждает упоминания во всём непрочитанном; mentioned=null. "
                  "MENTION_ONLY может игнорироваться порталом; фильтр не подтверждает упоминание.")
        kind = _chat_type(row)
        if kind is None:
            _warn(warnings, "recent: нет типа чата; type=null.")
        title = _field(row, "title", warnings, "recent")
        items.append({"dialog_id": did, "title": str(title)[:500] if title is not None else None,
                      "type": kind, "unread_count": _number(_field(row, "counter", warnings, "recent")),
                      "mentioned": mentioned, "muted": muted,
                      "snippet": str(text)[:max_chars] if text is not None else None,
                      "last_read_id": _number(_field(row, "last_id", warnings, "recent"))})
    return {"items": items, "count": len(items) if items is not None else None,
            "counters": totals, "limit": limit, "next_offset": cursor, "warnings": warnings}


def _messages(result: Any, warnings: list[str], context: str) -> list | None:
    if not isinstance(result, dict) or not isinstance(result.get("messages"), list):
        _warn(warnings, f"{context}: нет массива messages; сообщения неизвестны.")
        return None
    restrictions = result.get("tariffRestrictions") or {}
    if restrictions.get("isHistoryLimitExceeded"):
        _warn(warnings, f"{context}: история ограничена тарифом портала.")
    return [m for m in result["messages"] if isinstance(m, dict)]


def _message(row: dict, warnings: list[str], max_chars: int, owner: int | None = None) -> dict:
    text = _field(row, "text", warnings, "message")
    author = _number(row.get("author_id", row.get("authorId")))
    if author is None:
        _warn(warnings, "message: нет author_id/authorId; автор неизвестен.")
    return {"id": _number(_field(row, "id", warnings, "message")), "author_id": author,
            "date": _field(row, "date", warnings, "message"),
            "text": str(text)[:max_chars] if text is not None else None,
            "truncated": len(str(text)) > max_chars if text is not None else None,
            "mentioned": _mention(text, owner)}


def im_unread(client: Client, *, max_chats: int = 10, per_chat: int = 20,
              max_chars: int = 1000, mentions_only: bool = False,
              include_muted: bool = False, offset: int = 0,
              first_ids: dict[str, int] | None = None) -> dict:
    """Окно непрочитанного после last_id; никогда не вызывает read-методы записи."""
    max_chats, per_chat, max_chars = _clamp(max_chats, 30), _clamp(per_chat, 50), _clamp(max_chars, 4000)
    first_ids = first_ids or {}
    if len(first_ids) > 30 or any(not re.fullmatch(r"(?:chat)?[1-9]\d*", did) or
                                 _number(mid) is None or mid < 0 for did, mid in first_ids.items()):
        raise ValueError("first_ids: максимум 30 пар dialog_id → неотрицательный id сообщения.")
    overview = im_overview(client, include_muted=include_muted, limit=max_chats,
                           mentions_only=mentions_only, offset=offset)
    warnings = overview["warnings"]
    items = [] if overview["items"] is not None else None
    owner = _number(getattr(client, "user_id", None))
    if owner is None:
        _warn(warnings, "Нет id владельца: собственные сообщения/упоминания могут быть неизвестны.")
    for chat in overview["items"] or []:
        if not chat["dialog_id"] or chat["unread_count"] == 0:
            continue
        params = {"DIALOG_ID": chat["dialog_id"], "LIMIT": per_chat}
        read_boundary = chat["last_read_id"]
        requested = first_ids.get(chat["dialog_id"])
        boundary = max(read_boundary or 0, requested) if requested is not None else read_boundary
        if boundary is not None:
            params["FIRST_ID"] = boundary
        result = _call(client, "im.dialog.messages.get", params, warnings)
        rows = _messages(result, warnings, "im.dialog.messages.get")
        page = sorted(rows or [], key=lambda m: _number(m.get("id")) or 0)[:per_chat]
        messages = [] if rows is not None and (not mentions_only or owner is not None) else None
        complete = True
        for row in page if messages is not None else []:
            mid = _number(_field(row, "id", warnings, "message"))
            author = _number(row.get("author_id", row.get("authorId")))
            if owner is not None and author == owner:
                continue
            is_unread = mid > boundary if mid is not None and boundary is not None else _bool(row.get("unread"))
            if is_unread is None:
                _warn(warnings, "Нет last_id/unread: нельзя подтвердить непрочитанность сообщения; пропущено.")
                complete = False
            if is_unread is not True:
                continue
            mentioned = _mention(row.get("text"), owner)
            if mentions_only and mentioned is None:
                _warn(warnings, "message: нет text; упоминание владельца неизвестно.")
                complete = False
            if mentions_only and mentioned is not True:
                continue
            messages.append(_message(row, warnings, max_chars, owner))
        ids = [_number(m.get("id")) for m in page]
        ids = [i for i in ids if i is not None]
        items.append({"dialog_id": chat["dialog_id"], "title": chat["title"],
                      "unread_count": chat["unread_count"], "messages": messages if messages or complete else None,
                      "next_first_id": max(ids) if ids and len(rows or []) >= per_chat else None})
    return {"items": items, "count": len(items) if items is not None else None,
            "max_chats": max_chats, "per_chat": per_chat,
            "next_offset": overview["next_offset"], "warnings": warnings}


def _resolve_chat_id(client: Client, dialog: str, warnings: list[str]) -> int | None:
    if re.fullmatch(r"chat[1-9]\d*", dialog):
        return int(dialog[4:])
    if not re.fullmatch(r"[1-9]\d*", dialog):
        raise ValueError("dialog_id: ожидается chat<N> или id пользователя.")
    info = _call(client, "im.chat.get", {"DIALOG_ID": dialog}, warnings)
    cid = _number(info.get("id")) if isinstance(info, dict) else None
    if not cid:
        _warn(warnings, "im.chat.get: нет id; поиск личного диалога недоступен.")
    return cid


def _search_page(client: Client, cid: int, limit: int, last_id: int | None,
                 text: str, warnings: list[str]) -> tuple[Any, list | None, int | None]:
    params: dict[str, Any] = {"CHAT_ID": cid, "ORDER": {"ID": "DESC"}, "LIMIT": limit}
    # 1–2 символа портал игнорирует: для них фильтруем полученное окно локально.
    if len(text) > 2:
        params["SEARCH_MESSAGE"] = text
    if last_id is not None:
        params["LAST_ID"] = last_id
    result = _call(client, "im.dialog.messages.search", params, warnings)
    rows = _messages(result, warnings, "im.dialog.messages.search")
    page = (rows or [])[:limit]
    cursor = _number(page[-1].get("id")) if page and len(rows or []) >= limit else None
    if page and len(rows or []) >= limit and cursor is None:
        _warn(warnings, "search: нет id последнего сообщения; курсор неизвестен.")
    return result, page if rows is not None else None, cursor


def im_search(client: Client, *, text: str = "", author_id: int | None = None,
              chat_id: int | None = None, dialog_id: str | None = None,
              max_chats: int = 10, per_chat: int = 20, max_chars: int = 1000,
              last_id: int | None = None, offset: int = 0) -> dict:
    """Серверный поиск в указанном чате или ограниченной странице recent.

    Фильтр автора и строк длиной 1–2 символа — локально внутри серверного окна.
    Для нескольких чатов курсоры отдельные: продолжать с dialog_id + last_id.
    """
    text = text.strip()
    if not text and author_id is None:
        raise ValueError("Нужен text и/или author_id.")
    if len(text) > 1000:
        raise ValueError("text: максимум 1000 символов.")
    if chat_id is not None and dialog_id is not None:
        raise ValueError("Укажи chat_id или dialog_id, не оба.")
    for name, value in (("chat_id", chat_id), ("author_id", author_id), ("last_id", last_id)):
        if value is not None and (not _number(value) or int(value) < 1):
            raise ValueError(f"{name} должен быть положительным id.")
    if last_id is not None and chat_id is None and dialog_id is None:
        raise ValueError("last_id требует chat_id/dialog_id; для recent используй offset.")
    max_chats, per_chat, max_chars = _clamp(max_chats, 30), _clamp(per_chat, 50), _clamp(max_chars, 4000)
    warnings: list[str] = []
    targets: list[tuple[str, int | None]] = []
    next_offset = None
    available = True
    if chat_id is not None:
        targets = [(f"chat{chat_id}", int(chat_id))]
    elif dialog_id is not None:
        targets = [(dialog_id, _resolve_chat_id(client, dialog_id, warnings))]
    else:
        rows, next_offset = _recent(client, max_chats, max(0, int(offset)), warnings)
        available = rows is not None
        seen: set[str] = set()
        for row in rows or []:
            did = _dialog_id(row)
            if not did:
                _warn(warnings, "recent: нет id диалога; поиск пропущен.")
                available = False
            elif did not in seen:
                seen.add(did)
                cid = _number(row.get("chat_id")) or _resolve_chat_id(client, did, warnings)
                targets.append((did, cid))
    items: list[dict] = []
    scanned_chats = scanned_messages = 0
    cursors: dict[str, int | None] = {}
    for did, cid in targets:
        if not cid:
            available = False
            continue
        _, rows, cursor = _search_page(client, cid, per_chat, last_id, text, warnings)
        scanned_chats += 1
        cursors[did] = cursor
        if rows is None:
            available = False
            continue
        scanned_messages += len(rows)
        for row in rows:
            author = _number(row.get("author_id", row.get("authorId")))
            if author_id is not None and author is None:
                _warn(warnings, "message: нет author_id/authorId; фильтр по автору не проверен.")
                available = False
                continue
            if author_id is not None and author != author_id:
                continue
            if 0 < len(text) <= 2 and row.get("text") is None:
                _warn(warnings, "message: нет text; текстовый фильтр не проверен.")
                available = False
                continue
            if 0 < len(text) <= 2 and text.casefold() not in str(row.get("text") or "").casefold():
                continue
            items.append({"dialog_id": did, **_message(row, warnings, max_chars)})
    if not available:
        _warn(warnings, "Поиск неполный: часть данных не получена.")
    return {"items": items if available or items else None, "count": len(items) if available or items else None,
            "scope": "dialog" if chat_id is not None or dialog_id is not None else "recent_dialogs",
            "scanned_chats": scanned_chats, "scanned_messages": scanned_messages,
            "max_chats": max_chats, "per_chat": per_chat, "chat_cursors": cursors,
            "next_last_id": next(iter(cursors.values()), None) if len(targets) == 1 else None,
            "next_offset": next_offset, "warnings": warnings}


def comment_thread(context: dict, post_id: int, chat_id: int) -> tuple[dict | None, dict | None]:
    """Общая проверка принадлежности поста и извлечение commentInfo для CLI/MCP."""
    post = next((m for m in context.get("messages") or []
                 if _number(m.get("id")) == post_id and
                 _number(m.get("chatId", m.get("chat_id"))) == chat_id), None)
    thread = next((c for c in context.get("commentInfo") or []
                   if _number(c.get("messageId")) == post_id and _number(c.get("chatId"))), None)
    return post, thread if post else None


def post_comments(client: Client, *, post_id: int | None = None, url: str | None = None,
                  chat_id: int | None = None, text: str = "", limit: int = 20,
                  max_chars: int = 1000, last_id: int | None = None,
                  max_chats: int = 10, offset: int = 0) -> dict:
    """Тред поста через документированный search.commentInfo; только чтение."""
    if url:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        did = query.get("IM_DIALOG", [""])[0]
        linked_post = _number(query.get("IM_MESSAGE", [None])[0])
        if not re.fullmatch(r"chat[1-9]\d*", did) or not linked_post or linked_post < 1:
            raise ValueError("Ссылка должна содержать IM_DIALOG=chat<N>&IM_MESSAGE=<id>.")
        linked_chat = int(did[4:])
        if (post_id is not None and post_id != linked_post) or (chat_id is not None and chat_id != linked_chat):
            raise ValueError("post_id/chat_id не совпадают со ссылкой.")
        post_id, chat_id = linked_post, linked_chat
    if not post_id or post_id < 1 or (chat_id is not None and chat_id < 1) or (last_id is not None and last_id < 1):
        raise ValueError("Нужен положительный post_id (или ссылка); chat_id/last_id тоже положительные.")
    if len(text) > 1000:
        raise ValueError("text: максимум 1000 символов.")
    limit, max_chars, max_chats = _clamp(limit, 50), _clamp(max_chars, 4000), _clamp(max_chats, 30)
    warnings: list[str] = []
    next_offset = None
    if chat_id:
        targets = [chat_id]
    else:
        rows, next_offset = _recent(client, max_chats, max(0, int(offset)), warnings, channels_only=True)
        targets = list(dict.fromkeys(_number(r.get("chat_id")) or _number((r.get("chat") or {}).get("id"))
                                    for r in rows or [] if _chat_type(r) == "channel"))
        _warn(warnings, "Без chat_id поиск поста ограничен страницей recent-каналов; передай ссылку для точного поиска.")
    scanned = 0
    for cid in targets:
        if not cid:
            _warn(warnings, "recent: нет chat_id канала; пропущен.")
            continue
        result, _, _ = _search_page(client, cid, 1, post_id + 1, "", warnings)
        scanned += 1
        if not isinstance(result, dict):
            continue
        post, thread = comment_thread(result, post_id, cid)
        if not post:
            _warn(warnings, "Пост не найден в проверенном окне канала; принадлежность не подтверждена.")
            continue
        if not thread:
            _warn(warnings, "Нет commentInfo/chatId: чат комментариев неизвестен (или ещё не создан).")
            break
        thread_id = _number(thread.get("chatId"))
        # Адресуем CHAT_ID, а не произвольный dialogId из ответа.
        _, rows, cursor = _search_page(client, thread_id, limit, last_id, "", warnings)
        items = []
        complete = rows is not None
        for message in rows or []:
            if text and message.get("text") is None:
                _warn(warnings, "message: нет text; фильтр комментариев не проверен.")
                complete = False
                continue
            if not text or text.casefold() in str(message.get("text") or "").casefold():
                items.append(_message(message, warnings, max_chars))
        return {"post_id": post_id, "dialog_id": f"chat{thread_id}",
                "items": items if items or complete else None, "count": len(items) if items or complete else None,
                "next_last_id": cursor, "next_offset": next_offset,
                "scanned_chats": scanned, "limit": limit, "warnings": warnings}
    return {"post_id": post_id, "dialog_id": None, "items": None, "count": None,
            "next_last_id": None, "next_offset": next_offset,
            "scanned_chats": scanned, "limit": limit, "warnings": warnings}


class AttachmentUnavailable(ValueError):
    """Метаданные без файла или ссылки; CLI сохраняет прежний человекочитаемый ответ."""


def download_attachment(client: Client, disk_id: int, *, max_bytes: int | None = None) -> tuple[str, bytes, str | None]:
    """Общий транспорт CLI/MCP. URL остаётся внутри; ошибки не содержат URL."""
    if max_bytes is None:  # CLI сохраняет классы ошибок и коды выхода.
        try:
            info = client.call("disk.file.get", {"id": int(disk_id)})
        except B24Error as exc:
            hint = " Проверь scope disk и права владельца." if is_access_error(exc.code) else ""
            raise B24Error("disk.file.get", exc.code,
                           "Не удалось получить метаданные." + hint) from None
    else:
        warnings: list[str] = []
        info = _call(client, "disk.file.get", {"id": int(disk_id)}, warnings)
        if warnings:
            raise AttachmentUnavailable("Метод disk.file.get недоступен на этом портале; скачать файл нельзя.")
    if not isinstance(info, dict):
        raise AttachmentUnavailable(f"файл disk-id {disk_id} не найден.")
    name = str(info.get("NAME") or f"file-{disk_id}")
    url = info.get("DOWNLOAD_URL") or info.get("downloadUrl")
    if not url:
        raise AttachmentUnavailable(f"нет ссылки на скачивание для disk-id {disk_id}.")
    if max_bytes is not None:
        size = _number(info.get("SIZE"))
        if size is None or size < 0:
            raise ValueError("Нет достоверного SIZE в метаданных: скачивание запрещено.")
        if size > max_bytes:
            raise ValueError("Размер вложения превышает 10 МиБ: скачивание запрещено.")
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise ValueError("Unsupported download scheme")
        with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 — URL из disk.file.get
            data = response.read() if max_bytes is None else response.read(max_bytes + 1)
    except Exception:
        raise RuntimeError("Не удалось скачать вложение; ссылка авторизации скрыта.") from None
    if max_bytes is not None and len(data) > max_bytes:
        raise ValueError("Поток вложения превышает 10 МиБ; файл не сохранён.")
    return name, data, info.get("TYPE")


def _destination(root: Path, destination: str) -> Path:
    candidate = Path(destination)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise ValueError("saved_path должен находиться внутри песочницы B24_CHAT_FILE_DIR.")
    # Даже внутренняя ссылка не должна менять выбранное имя/путь.
    if candidate.is_symlink() or any(p.is_symlink() for p in candidate.parents if p != root and p.is_relative_to(root)):
        raise ValueError("Символические ссылки в saved_path запрещены.")
    if candidate.exists():
        raise ValueError("saved_path уже существует; перезапись запрещена.")
    return resolved


def chat_file(client: Client, disk_id: int, *, saved_path: str | None = None) -> dict:
    """Скачать ≤10 МиБ в песочницу; наружу только путь и безопасные метаданные."""
    if disk_id < 1:
        raise ValueError("disk_id должен быть положительным.")
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    root = Path(os.environ.get("B24_CHAT_FILE_DIR") or
                data_home / "b24-mcp" / "chat-files").expanduser().resolve()
    destination = _destination(root, saved_path) if saved_path is not None else None
    name, data, kind = download_attachment(client, disk_id, max_bytes=FILE_LIMIT)
    # Очищаем до замены символов: иначе auth= станет auth_, оставив секрет в пути.
    name = redact_authorization(name)
    safe_name = re.sub(r"[^\w.\-]+", "_", name)[:160]
    destination = destination or _destination(root, f"b24-file-{disk_id}-{safe_name}")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # openat + O_NOFOLLOW для каждого компонента: подмена symlink после resolve
    # не может вывести запись из песочницы. O_EXCL также защищает hardlink/overwrite.
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = destination.relative_to(root).parts
        for part in parts[:-1]:
            child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = child_fd
        fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
    finally:
        os.close(dir_fd)
    return {"saved_path": str(destination), "name": name, "size": len(data), "type": kind}
