"""Открытый REST-контракт связей и чек-листов, без портала и секретов."""
from urllib.parse import parse_qs

import pytest

from b24_mcp import task_relations as api
from b24_mcp.client import B24Error, Client
from helpers import CFG


class RelationsClient:
    user_id = 7001

    def __init__(self):
        self.calls = []
        self.tasks = {
            1: {"id": "1", "title": "Main", "description": "<p>A</p><p>B</p>",
                "status": "2", "deadline": "", "chatId": "8",
                "parentId": "2", "relatedTasks": {"3": "Untrusted", "9": "Hidden"}},
            2: {"id": "2", "title": "Parent"},
            3: {"id": "3", "title": "Visible"},
        }
        self.children = {1: [{"id": "4", "title": "Direct", "parentId": "1"}]}
        self.checklist = []
        self.errors = {}
        self.next = {}

    def _answer(self, method, params):
        if method in self.errors:
            raise B24Error(method, self.errors[method], "denied")
        if method == "tasks.task.get":
            return {"task": self.tasks.get(int(params["taskId"]), {})}
        if method == "task.checklistitem.getlist":
            assert list(params) == ["TASKID", "ORDER"]
            return self.checklist
        if method == "tasks.task.list":
            if "filter[PARENT_ID]" in params:
                tid = int(params["filter[PARENT_ID]"][0])
                start = int(params.get("start", [0])[0])
                return {"tasks": self.children.get(tid, [])[start:start + 50]}
            ids = [int(v[0]) for k, v in params.items() if k.startswith("filter[ID][")]
            return {"tasks": [self.tasks[i] for i in ids if i in self.tasks]}
        raise AssertionError(method)

    def call(self, method, params=None):
        self.calls.append((method, params))
        if method != "batch":
            return self._answer(method, params)
        assert len(params["cmd"]) <= 50
        result, errors, nexts = {}, {}, {}
        for key, command in params["cmd"].items():
            submethod, _, query = command.partition("?")
            decoded = parse_qs(query)
            if submethod == "tasks.task.get":
                decoded = {"taskId": decoded["taskId"][0]}
            try:
                result[key] = self._answer(submethod, decoded)
                if "filter[PARENT_ID]" in decoded:
                    tid = int(decoded["filter[PARENT_ID]"][0])
                    start = int(decoded.get("start", [0])[0])
                    if start + 50 < len(self.children.get(tid, [])):
                        nexts[key] = start + 50
            except B24Error as e:
                errors[key] = {"error": e.code, "error_description": "denied"}
        return {"result": result, "result_error": errors, "result_next": nexts}

    def call_list(self, method, params=None):
        self.calls.append((method, params))
        yield from [self.tasks[1], {"id": "5", "title": "Other"}]


def test_task_get_legacy_fields_are_unchanged_and_disabled_is_one_call():
    c = RelationsClient()
    out = api.task_get(c, 1, include_relations=False)
    assert {k: out[k] for k in ("id", "title", "description", "status", "deadline", "chat_id", "has_chat")} == {
        "id": 1, "title": "Main", "description": "A\nB", "status": "2",
        "deadline": None, "chat_id": 8, "has_chat": True,
    }
    assert out["related_tasks"] is out["subtasks"] is out["parent_id"] is None
    assert len(c.calls) == 1


def test_task_get_batches_titles_and_filters_invisible_links():
    c = RelationsClient()
    out = api.task_get(c, 1)
    assert out["parent_id"] == 2
    assert out["related_tasks"] == [{"id": 3, "title": "Visible"}]
    assert out["subtasks"] == [{"id": 4, "title": "Direct"}]
    assert any("9" in w for w in out["warnings"])
    assert [m for m, _ in c.calls] == ["tasks.task.get", "batch", "batch"]


def test_empty_relations_are_distinct_from_unknown():
    c = RelationsClient()
    c.tasks[1].update(parentId=None, relatedTasks={})
    c.children[1] = []
    out = api.task_get(c, 1)
    assert out["related_tasks"] == out["subtasks"] == []
    assert out["parent_id"] is None
    assert out["warnings"] == []
    del c.tasks[1]["parentId"]
    del c.tasks[1]["relatedTasks"]
    out = api.task_get(c, 1)
    assert out["parent_id"] is out["related_tasks"] is None
    assert any("parentId" in w for w in out["warnings"])
    assert any("relatedTasks" in w for w in out["warnings"])


def test_missing_subtasks_response_is_unknown():
    c = RelationsClient()
    original = c._answer
    c._answer = lambda m, p: {} if m == "tasks.task.list" else original(m, p)
    out = api.task_get(c, 1)
    assert out["subtasks"] is None
    assert out["warnings"]


def test_relation_failure_preserves_card_and_warns_about_task_scope():
    c = RelationsClient()
    c.errors["tasks.task.list"] = "insufficient_scope"
    out = api.task_get(c, 1)
    assert out["title"] == "Main"
    assert out["subtasks"] is out["related_tasks"] is None
    assert any("task" in w and "insufficient_scope" in w for w in out["warnings"])


def test_tasks_list_default_call_count_and_shape_are_unchanged():
    a, b = RelationsClient(), RelationsClient()
    baseline = api.tasks_list(a, user_id=7001, limit=1)
    assert baseline == api.tasks_list(b, user_id=7001, limit=1, include_relations=False)
    assert len(a.calls) == len(b.calls) == 1
    assert "related_tasks" not in baseline["items"][0]


def test_tasks_list_enriches_only_current_page_in_batches():
    c = RelationsClient()
    out = api.tasks_list(c, user_id=7001, limit=1, include_relations=True)
    assert out["items"][0]["related_tasks"] == [{"id": 3, "title": "Visible"}]
    commands = [s for m, p in c.calls if m == "batch" for s in p["cmd"].values()]
    assert not any("taskId=5" in s for s in commands)
    assert len(c.calls) == 3


def test_direct_subtasks_have_resumable_bounded_window():
    c = RelationsClient()
    c.children[1] = [{"id": str(i), "title": "x" * 500, "parentId": "1"} for i in range(10, 135)]
    out = api.task_get(c, 1, relation_limit=60, max_chars=40)
    assert len(out["subtasks"]) == 60
    assert out["subtasks_next"] == 60
    assert all(len(t["title"]) <= 40 for t in out["subtasks"])
    tail = api.task_get(c, 1, relation_limit=100, subtasks_start=60)
    assert len(tail["subtasks"]) == 65
    assert tail["subtasks_next"] is None


def checklist_client():
    c = RelationsClient()
    c.checklist = [
        {"ID": "13", "PARENT_ID": "12", "TITLE": "Nested", "SORT_INDEX": "1", "IS_COMPLETE": "Y"},
        {"ID": "11", "PARENT_ID": 0, "TITLE": "Checklist", "SORT_INDEX": "0", "IS_COMPLETE": "N"},
        {"ID": "14", "PARENT_ID": "11", "TITLE": "First", "SORT_INDEX": "1", "IS_COMPLETE": "N"},
        {"ID": "12", "PARENT_ID": "11", "TITLE": "Second", "SORT_INDEX": "2", "IS_COMPLETE": "N"},
    ]
    return c


def test_checklists_tree_order_progress_and_one_read_call():
    from b24_mcp.task_relations import task_checklists
    c = checklist_client()
    out = task_checklists(c, 1)
    root = out["items"][0]
    assert root["id"] == 11
    assert [i["id"] for i in root["children"]] == [14, 12]
    assert root["children"][1]["children"][0]["is_complete"] is True
    assert out["done"] == 1 and out["total"] == 3  # заголовок чек-листа не пункт
    assert root["done"] == 1 and root["total"] == 3
    assert len(c.calls) == 1
    assert out["warnings"] == []


@pytest.mark.parametrize("missing", ["ID", "PARENT_ID", "SORT_INDEX", "IS_COMPLETE", "TITLE"])
def test_checklists_missing_fields_warn_instead_of_inventing(missing):
    from b24_mcp.task_relations import task_checklists
    c = checklist_client()
    del c.checklist[0][missing]
    out = task_checklists(c, 1)
    assert any(missing in w for w in out["warnings"])
    assert out["done"] is out["total"] is None


def test_checklists_limit_text_and_local_continuation():
    from b24_mcp.task_relations import task_checklists
    c = checklist_client()
    for row in c.checklist:
        row["TITLE"] = "x" * 500
    out = task_checklists(c, 1, limit=2, max_chars=40)
    assert out["count"] == 2
    assert out["next_start"] == 2
    assert len(out["items"][0]["title"]) <= 40
    assert out["total"] == 3  # прогресс по полному ответу REST
    tail = task_checklists(c, 1, limit=2, start=2)
    assert tail["next_start"] is None
    assert tail["items"][0]["parent_id"] == 11  # продолжение может быть лесом


def test_checklists_empty_missing_payload_and_scope_errors():
    from b24_mcp.task_relations import task_checklists
    c = RelationsClient()
    assert task_checklists(c, 1)["items"] == []
    c.checklist = None
    out = task_checklists(c, 1)
    assert out["items"] is None and out["warnings"]
    c.errors["task.checklistitem.getlist"] = "insufficient_scope"
    with pytest.raises(RuntimeError, match="task"):
        task_checklists(c, 1)


def test_checklist_read_is_allowed_by_real_client(portal):
    from b24_mcp.task_relations import task_checklists
    net = portal({"task.checklistitem.getlist": [{"result": []}]})
    assert task_checklists(Client(CFG), 1)["items"] == []
    assert net.posts == ["task.checklistitem.getlist"]


def test_facade_passes_read_client_and_arguments(monkeypatch):
    from b24_mcp import server as mcp_server
    c = checklist_client()
    monkeypatch.setattr(mcp_server, "_client", lambda: c)
    assert mcp_server.task_checklists(1, limit=2)["count"] == 2
    assert mcp_server.task_get(1, include_relations=False)["related_tasks"] is None


def test_deep_checklists_serialize_through_mcp_pydantic():
    from b24_mcp.task_relations import task_checklists
    from pydantic_core import to_jsonable_python
    c = RelationsClient()
    c.checklist = [{"ID": str(i), "PARENT_ID": str(i - 1), "TITLE": "Deep",
                    "SORT_INDEX": "0", "IS_COMPLETE": "N"} for i in range(1, 201)]
    out = task_checklists(c, 1, limit=200)
    assert to_jsonable_python(out)["count"] == 200
    assert out["total"] == 199
    assert any("глубин" in w.lower() for w in out["warnings"])


@pytest.mark.parametrize("missing", ["id", "title", "parentId"])
def test_missing_subtask_fields_are_unknown(missing):
    c = RelationsClient()
    del c.children[1][0][missing]
    out = api.task_get(c, 1)
    assert out["subtasks"] is None and out["warnings"]


@pytest.mark.parametrize("missing", ["id", "title"])
def test_missing_title_lookup_fields_do_not_become_empty_relations(missing):
    c = RelationsClient()
    del c.tasks[3][missing]
    out = api.task_get(c, 1)
    assert out["related_tasks"] is None
    assert out["warnings"]


def test_batch_failure_does_not_destroy_old_card_fields():
    c = RelationsClient()
    call = c.call

    def broken(method, params=None):
        if method == "batch":
            raise B24Error("batch", "NETWORK", "unavailable")
        return call(method, params)

    c.call = broken
    out = api.task_get(c, 1)
    assert out["title"] == "Main" and out["has_chat"] is True
    assert out["related_tasks"] is out["subtasks"] is None
    assert any("NETWORK" in w for w in out["warnings"])


def test_relations_of_large_page_split_commands_into_batches():
    from b24_mcp.task_relations import enrich_relations
    c = RelationsClient()
    rows = [{"id": i} for i in range(100, 160)]
    for row in rows:
        c.tasks[row["id"]] = {"id": str(row["id"]), "parentId": None, "relatedTasks": {}}
    enrich_relations(c, rows)
    assert [len(p["cmd"]) for m, p in c.calls] == [50, 50, 20]
    assert all(r["subtasks"] == r["related_tasks"] == [] for r in rows)


def test_title_lookups_are_deduplicated_and_split_at_fifty_ids():
    from b24_mcp.task_relations import enrich_relations
    c = RelationsClient()
    links = {str(i): "ignored" for i in range(100, 175)}
    for i in range(100, 175):
        c.tasks[i] = {"id": str(i), "title": "x" * 500}
    for i in (1, 5):
        c.tasks[i] = {"id": str(i), "parentId": "100", "relatedTasks": links}
    rows = [{"id": 1}, {"id": 5}]
    enrich_relations(c, rows, relation_limit=100, max_chars=40)
    cmds = [s for _, p in c.calls for s in p["cmd"].values()]
    queries = [parse_qs(s.partition("?")[2]) for s in cmds if "filter%5BID%5D" in s]
    assert len(queries) == 2
    assert sum(len([k for k in q if k.startswith("filter[ID][")]) for q in queries) == 75
    assert all(len(r["related_tasks"]) == 75 for r in rows)
    assert len(rows[0]["related_tasks"][0]["title"]) == 40


def test_checklists_cycles_orphans_and_many_warnings_are_bounded():
    from b24_mcp.task_relations import task_checklists
    c = checklist_client()
    c.checklist[0]["PARENT_ID"] = "13"
    c.checklist[1]["PARENT_ID"] = "999"
    out = task_checklists(c, 1)
    assert out["done"] is out["total"] is None
    assert any("Цикл" in w for w in out["warnings"])
    assert any("999" in w for w in out["warnings"])
    c.checklist = [{"ID": str(i)} for i in range(1, 101)]
    assert len(task_checklists(c, 1)["warnings"]) == 21


@pytest.mark.parametrize("limit,expected", [(-20, 1), (10000, 200)])
def test_checklist_limits_are_clamped_in_core(limit, expected):
    from b24_mcp.task_relations import task_checklists
    assert task_checklists(checklist_client(), 1, limit=limit)["limit"] == expected


def test_missing_checklist_method_and_task_scope_are_readable_errors():
    from b24_mcp.task_relations import task_checklists
    c = RelationsClient()
    c.errors["tasks.task.get"] = "insufficient_scope"
    with pytest.raises(RuntimeError, match="tasks.task.get.*insufficient_scope.*task"):
        api.task_get(c, 1)
    c.errors["task.checklistitem.getlist"] = "ERROR_METHOD_NOT_FOUND"
    with pytest.raises(RuntimeError, match="task.checklistitem.getlist.*ERROR_METHOD_NOT_FOUND"):
        task_checklists(c, 1)


@pytest.mark.asyncio
async def test_actual_mcp_serialization_of_deep_checklist(monkeypatch):
    from b24_mcp import server as mcp_server
    c = RelationsClient()
    c.checklist = [{"ID": str(i), "PARENT_ID": str(i - 1), "TITLE": "x",
                    "SORT_INDEX": "0", "IS_COMPLETE": "Y"} for i in range(1, 201)]
    monkeypatch.setattr(mcp_server, "_client", lambda: c)
    content, structured = await mcp_server.mcp.call_tool("task_checklists", {"task_id": 1, "limit": 200})
    assert structured["count"] == 200 and structured["done"] == 199
    assert content
