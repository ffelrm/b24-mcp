"""Чтение связей и чек-листов задач по открытому REST-контракту (stdlib).

RELATED_TASKS — предыдущие задачи, от которых зависит текущая. Их заголовки
перечитываются через list в batch: исходная карта не доказывает видимость.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from . import normalizers as nz
from .client import B24Error, Client, _flatten
from .read_support import is_access_error


def _id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _text(value: Any, cap: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = nz.clean_text(value)
    return text if len(text) <= cap else text[:cap - 1] + "…"


def _error(method: str, code: Any) -> str:
    # Не переносим error_description: он может содержать URL с токеном.
    hint = "; проверь право (scope) task и доступ к задаче" if is_access_error(code) else ""
    return f"{method}: {str(code)[:80]}{hint}"


def _batch(client: Client, commands: dict[str, tuple[str, dict]]) -> tuple[dict, dict, dict]:
    """Сохраняем result_next, который обычный Client.call_batch не возвращает."""
    values, errors, nexts = {}, {}, {}
    entries = list(commands.items())
    for offset in range(0, len(entries), 50):
        chunk = dict(entries[offset:offset + 50])
        cmd = {key: method + "?" + urlencode(_flatten(params))
               for key, (method, params) in chunk.items()}
        try:
            result = client.call("batch", {"halt": 0, "cmd": cmd})
        except B24Error as exc:
            errors.update({key: _error(method, exc.code) for key, (method, _) in chunk.items()})
            continue
        if not isinstance(result, dict):
            result = {}
        ok = result.get("result")
        failed = result.get("result_error")
        cursors = result.get("result_next")
        for key, (method, _) in chunk.items():
            if isinstance(failed, dict) and key in failed:
                err = failed[key]
                errors[key] = _error(method, err.get("error") if isinstance(err, dict) else "REST_ERROR")
            elif isinstance(ok, dict) and key in ok:
                values[key] = ok[key]
                if isinstance(cursors, dict) and key in cursors:
                    nexts[key] = cursors[key]
            else:
                errors[key] = f"{method}: отсутствует ответ подкоманды"
    return values, errors, nexts


def _task(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {}
    task = raw.get("task", raw)
    return task if isinstance(task, dict) else {}


def enrich_relations(
    client: Client, rows: list[dict], *, raw_tasks: dict[int, dict] | None = None,
    relation_limit: Any = 50, max_chars: Any = 200, subtasks_start: int = 0,
) -> None:
    """Дополняет только переданные строки; до 100 связей каждого вида на строку."""
    cap = nz.clamp(relation_limit, default=50, hi=100)
    chars = nz.clamp(max_chars, lo=40, hi=1000, default=200)
    start = max(0, int(subtasks_start))
    raw_tasks = dict(raw_tasks or {})
    commands = {}
    for row in rows:
        tid = int(row["id"])
        row.update(parent_id=None, related_tasks=None, subtasks=None,
                   subtasks_next=None, warnings=[])
        if tid not in raw_tasks:
            commands[f"meta_{tid}"] = ("tasks.task.get", {
                "taskId": tid, "select": ["ID", "PARENT_ID", "RELATED_TASKS"],
            })
        commands[f"children_{tid}"] = ("tasks.task.list", {
            "filter": {"PARENT_ID": tid}, "select": ["ID", "TITLE", "PARENT_ID"],
            "order": {"ID": "asc"}, "start": start,
        })
    values, errors, nexts = _batch(client, commands)
    requested_ids: dict[int, None] = {}
    related_ids: dict[int, list[int] | None] = {}
    parents: dict[int, int | None] = {}
    for row in rows:
        tid = int(row["id"])
        warnings = row["warnings"]
        meta_key = f"meta_{tid}"
        raw = raw_tasks.get(tid, _task(values.get(meta_key)))
        if meta_key in errors:
            warnings.append(errors[meta_key])
        if "parentId" not in raw:
            warnings.append("parentId отсутствует; родитель неизвестен")
        else:
            parent = raw["parentId"]
            if parent not in (None, "", 0, "0") and _id(parent) is None:
                warnings.append("parentId имеет неизвестный формат")
            parents[tid] = _id(parent)
            if parents[tid]:
                requested_ids[parents[tid]] = None
        links = raw.get("relatedTasks")
        if not isinstance(links, dict) and links != []:
            warnings.append("relatedTasks отсутствует или имеет неизвестный формат")
            related_ids[tid] = None
        else:
            ids = [_id(i) for i in links]
            if any(i is None for i in ids):
                warnings.append("relatedTasks содержит некорректный ID")
                related_ids[tid] = None
            else:
                related_ids[tid] = ids[:cap]
                if len(ids) > cap:
                    warnings.append(f"related_tasks обрезаны до {cap}; увеличь relation_limit (максимум 100)")
                for linked in ids[:cap]:
                    requested_ids[linked] = None

    # Заголовки читаем группами ID, а не N одиночными tasks.task.get.
    title_commands, title_groups = {}, {}
    ids = list(requested_ids)
    for offset in range(0, len(ids), 50):
        key = f"titles_{offset}"
        title_groups[key] = ids[offset:offset + 50]
        title_commands[key] = ("tasks.task.list", {
            "filter": {"ID": title_groups[key]}, "select": ["ID", "TITLE"],
            "order": {"ID": "asc"}, "start": 0,
        })
    title_values, title_errors, _ = _batch(client, title_commands)
    titles, unknown = {}, set()
    for key, group in title_groups.items():
        data = title_values.get(key)
        tasks = data.get("tasks") if isinstance(data, dict) else None
        if key in title_errors or not isinstance(tasks, list):
            unknown.update(group)
            continue
        for task in tasks:
            if not isinstance(task, dict):
                unknown.update(group)
                continue
            ident, title = _id(task.get("id")), _text(task.get("title"), chars)
            if ident in group:
                if title is None:
                    unknown.add(ident)
                else:
                    titles[ident] = title
            elif ident is None:
                unknown.update(group)
    for row in rows:
        tid = int(row["id"])
        warnings = row["warnings"]
        parent = parents.get(tid)
        if parent:
            if parent in titles and parent not in unknown:
                row["parent_id"] = parent
            else:
                warnings.append(f"Родитель {parent}: заголовок неизвестен или задача недоступна")
        links = related_ids.get(tid)
        if links is not None:
            if any(i in unknown for i in links):
                warnings.append("related_tasks: не удалось загрузить заголовки (tasks.task.list)")
                warnings.extend(dict.fromkeys(title_errors.values()))
            else:
                row["related_tasks"] = [{"id": i, "title": titles[i]} for i in links if i in titles]
                hidden = [i for i in links if i not in titles]
                if hidden:
                    warnings.append(f"Связанные задачи недоступны: {', '.join(map(str, hidden))}")

    # Продолжения подзадач также объединяются в batch; глубже PARENT_ID не идём.
    pending = {int(row["id"]): (row, start, f"children_{row['id']}") for row in rows}
    collected = {int(row["id"]): [] for row in rows}
    while pending:
        following, more = {}, {}
        for tid, (row, cursor, key) in pending.items():
            data = values.get(key)
            tasks = data.get("tasks") if isinstance(data, dict) else None
            if key in errors or not isinstance(tasks, list):
                row["warnings"].append(errors.get(key, "subtasks: отсутствует поле tasks"))
                row["subtasks"] = None
                continue
            current = collected[tid]
            room = cap - len(current)
            invalid = False
            for task in tasks[:room]:
                if not isinstance(task, dict):
                    invalid = True
                    break
                ident, title = _id(task.get("id")), _text(task.get("title"), chars)
                if ident is None or title is None or _id(task.get("parentId")) != tid:
                    invalid = True
                    break
                current.append({"id": ident, "title": title})
            if invalid:
                row["warnings"].append("subtasks: отсутствует id/title/parentId или ответ не содержит прямые подзадачи")
                row["subtasks"] = None
                continue
            row["subtasks"] = current
            nxt = nexts.get(key)
            if len(tasks) > room:
                row["subtasks_next"] = cursor + room
            elif nxt is not None:
                nxt = _id(nxt)
                if nxt is None or nxt <= cursor:
                    row["warnings"].append("subtasks: неизвестный или неподвижный курсор")
                    row["subtasks"] = None
                    continue
                if len(current) >= cap:
                    row["subtasks_next"] = nxt
                elif not tasks:
                    row["warnings"].append("subtasks: пустая страница с продолжением")
                    row["subtasks"] = None
                else:
                    following[tid] = (row, nxt, key)
                    more[key] = ("tasks.task.list", {
                        "filter": {"PARENT_ID": tid}, "select": ["ID", "TITLE", "PARENT_ID"],
                        "order": {"ID": "asc"}, "start": nxt,
                    })
        pending = following
        if more:
            values, errors, nexts = _batch(client, more)


def task_get(
    client: Client, task_id: int, *, include_relations: bool = True,
    relation_limit: Any = 50, max_chars: Any = 200, subtasks_start: int = 0,
) -> dict[str, Any]:
    """Сохраняет прежние поля шапки и добавляет ограниченное окно связей."""
    from .commands._comments import _clean_description

    select = ["ID", "TITLE", "CHAT_ID", "DESCRIPTION", "STATUS", "DEADLINE"]
    if include_relations:
        select += ["PARENT_ID", "RELATED_TASKS"]
    try:
        raw = _task(client.call("tasks.task.get", {"taskId": int(task_id), "select": select}))
    except B24Error as exc:
        raise RuntimeError(_error("tasks.task.get", exc.code)) from None
    chat_id = _id(raw.get("chatId") or raw.get("CHAT_ID"))
    out = {
        "id": int(task_id), "title": nz.clean_text(raw.get("title") or raw.get("TITLE") or ""),
        "description": nz.clean_text(_clean_description(raw.get("description") or raw.get("DESCRIPTION") or "")),
        "status": str(raw.get("status") or raw.get("STATUS") or ""),
        "deadline": raw.get("deadline") or raw.get("DEADLINE") or None,
        "chat_id": chat_id, "has_chat": bool(chat_id),
        "parent_id": None, "related_tasks": None, "subtasks": None,
        "subtasks_next": None, "warnings": [],
    }
    if include_relations:
        enrich_relations(client, [out], raw_tasks={int(task_id): raw},
                         relation_limit=relation_limit, max_chars=max_chars, subtasks_start=subtasks_start)
    return out


def task_checklists(
    client: Client, task_id: int, *, limit: Any = 100, max_chars: Any = 500, start: int = 0,
) -> dict[str, Any]:
    """Один read-вызов; локальное окно по дереву в порядке карточки."""
    cap = nz.clamp(limit, default=100, hi=200)
    chars = nz.clamp(max_chars, lo=40, hi=2000, default=500)
    start = max(0, int(start))
    method = "task.checklistitem.getlist"
    try:
        raw = client.call(method, {"TASKID": int(task_id), "ORDER": {"SORT_INDEX": "asc", "ID": "asc"}})
    except B24Error as exc:
        raise RuntimeError(_error(method, exc.code)) from None
    out = {"task_id": int(task_id), "items": None, "count": 0, "limit": cap,
           "start": start, "next_start": None, "done": None, "total": None, "warnings": []}
    if not isinstance(raw, list):
        out["warnings"].append(f"{method}: список пунктов отсутствует")
        return out
    nodes, order, parents = {}, {}, {}
    incomplete = False
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            out["warnings"].append("Некорректный пункт чек-листа")
            incomplete = True
            continue
        missing = [k for k in ("ID", "PARENT_ID", "TITLE", "SORT_INDEX", "IS_COMPLETE") if k not in item]
        ident = _id(item.get("ID"))
        parent = item.get("PARENT_ID")
        valid_parent = parent in (0, "0") or _id(parent) is not None
        title = _text(item.get("TITLE"), chars)
        complete = item.get("IS_COMPLETE")
        done = nz.is_yes(complete) if complete in ("Y", "N", True, False, 0, 1, "0", "1") else None
        try:
            sort = int(item["SORT_INDEX"])
        except (KeyError, TypeError, ValueError):
            sort = idx
            if "SORT_INDEX" not in missing:
                missing.append("SORT_INDEX")
        if ident is None or ident in nodes:
            missing.append("ID")
        if not valid_parent:
            missing.append("PARENT_ID")
        if title is None:
            missing.append("TITLE")
        if done is None:
            missing.append("IS_COMPLETE")
        if missing:
            incomplete = True
            out["warnings"].append(f"Пункт {ident}: отсутствуют/неизвестны {', '.join(dict.fromkeys(missing))}")
        if ident is None or ident in nodes:
            continue
        nodes[ident] = {"id": ident, "parent_id": _id(parent), "title": title,
                        "is_complete": done, "children": []}
        parents[ident] = _id(parent)
        order[ident] = (sort, ident)

    children: dict[int | None, list[int]] = {}
    # Функциональный граф: обнаружение циклов за O(N), без рекурсии.
    checked = set()
    for ident in nodes:
        path, positions, current = [], set(), ident
        while current in nodes and current not in checked:
            if current in positions:
                parents[current] = None
                incomplete = True
                out["warnings"].append(f"Цикл PARENT_ID у пункта {current}")
                break
            positions.add(current)
            path.append(current)
            current = parents[current]
        checked.update(path)
    for ident, parent in parents.items():
        if parent is not None and parent not in nodes:
            incomplete = True
            out["warnings"].append(f"Пункт {ident}: родитель {parent} отсутствует")
            parent = None
        children.setdefault(parent, []).append(ident)
    for siblings in children.values():
        siblings.sort(key=order.__getitem__)
    flat, stack = [], list(reversed(children.get(None, [])))
    while stack:
        ident = stack.pop()
        flat.append(ident)
        stack.extend(reversed(children.get(ident, [])))
    totals = {}
    for ident in reversed(flat):
        # Корневые записи — названия чек-листов; все остальные — пункты.
        own = 0 if parents[ident] is None else 1
        done = int(nodes[ident]["is_complete"] is True) * own
        total = own
        for child in children.get(ident, []):
            done += totals[child][0]
            total += totals[child][1]
        totals[ident] = (done, total)
        nodes[ident].update(done=None if incomplete else done, total=None if incomplete else total)
    roots = children.get(None, [])
    if not incomplete:
        out["done"] = sum(totals[i][0] for i in roots)
        out["total"] = sum(totals[i][1] for i in roots)
    selected = flat[start:start + cap]
    selected_set, forest, depths = set(selected), [], {}
    split_depth = False
    for ident in selected:
        node = nodes[ident]
        parent = parents[ident]
        if parent in selected_set and depths[parent] < 31:
            nodes[parent]["children"].append(node)
            depths[ident] = depths[parent] + 1
        else:
            forest.append(node)
            depths[ident] = 0
            split_depth = split_depth or parent in selected_set
    if split_depth:
        out["warnings"].append("Глубина дерева ограничена 32 уровнями для MCP; продолжения вынесены в корни с parent_id")
    out.update(items=forest, count=len(selected), next_start=start + cap if start + cap < len(flat) else None)
    # Предупреждения также ограничены: старый портал может пропустить поля у всех пунктов.
    if len(out["warnings"]) > 20:
        out["warnings"] = out["warnings"][:20] + ["Остальные предупреждения опущены"]
    return out


def tasks_list(
    client: Client, *, user_id: int | None = None, group_id: int | None = None,
    role: str = "responsible", include_done: bool = False, limit: Any = 50,
    include_relations: bool = False, relation_limit: Any = 50, max_chars: Any = 200,
) -> dict[str, Any]:
    """Keep the existing list contract; enrich only the returned page on request."""
    from . import api

    result = api.tasks_list(client, user_id=user_id, group_id=group_id, role=role,
                            include_done=include_done, limit=limit)
    if include_relations:
        enrich_relations(client, result["items"], relation_limit=relation_limit, max_chars=max_chars)
    return result
