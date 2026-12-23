"""Project module of the merged ConnectWise tools, through the real dispatcher and the real generated rows.

The upstream is a fake (httpx.MockTransport).
"""

import json
import re

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
ROWS = [r for r in GO.OPS if r["module"].lower() == "project"]
READ_KINDS = ("list", "get", "count", "search", "download")
WRITE_ROWS = [r for r in ROWS if r["kind"] not in READ_KINDS]
KEYS = sorted({(r["kind"], r["entity"]) for r in ROWS})

# money, budget and billing fields of the project schemas that are never returned or queryable
WITHHELD = [
    "costActual", "costEstimate", "estimatedExpenseCost", "estimatedProductCost", "estimatedTimeCost", "grossMarginBilled",
    "grossMarginEstimate", "hourlyRate", "subHourlyRate", "budgetHours", "budgetAnalysis", "budgetFlag",
    "estimatedExpenseRevenue", "estimatedProductRevenue", "estimatedTimeRevenue", "revenueActual", "revenueBilled",
    "revenueEstimate", "revenueUnbilled", "billingAmount", "subBillingAmount", "poAmount", "downpayment", "billingRateType",
]
IDVAL = {"id": 7, "parent_id": 8, "grandparent_id": 9}
WIRE_VAL = {"id": "7", "parentId": "8", "grandparentId": "9", "grandParentId": "9"}


class Upstream:
    def __init__(self):
        self.seen: list[httpx.Request] = []
        self.answer = lambda request: httpx.Response(200, json=[])

    def __call__(self, request):
        self.seen.append(request)
        out = self.answer(request)
        if isinstance(out, BaseException):
            raise out
        return out

    @property
    def last(self):
        return self.seen[-1]


@pytest.fixture
def up():
    return Upstream()


def build(up, served=ALL, check=lambda _n: True, ops=None):
    mcp = FastMCP("t")
    D.register(mcp, Settings(max_retries=2, call_budget_seconds=10), check_grant=check, ops=ROWS if ops is None else ops,
               fields=GO.FIELDS, served=served, transport=httpx.MockTransport(up))
    return mcp


@pytest.fixture
def full(up, creds):
    return build(up)


async def run(mcp, name, **args):
    out = await mcp.call_tool(name, args)
    blocks = out[0] if isinstance(out, tuple) else out
    return json.loads(blocks[0].text)


def refused(res):
    return "error" in res and res["error"]["code"] == "invalid_argument"


def ids_for(row):
    ids, others = D._row_ids(row)
    assert not others, row["path"]
    return {i: IDVAL[i] for i in D.IDS if i in ids}


def expected_path(row):
    path = row["path"]
    for w, v in WIRE_VAL.items():
        path = path.replace("{" + w + "}", v)
    assert "{" not in path
    if row["kind"] in ("list", "create") and row.get("sp", "").endswith("/"):
        path += "/"  # sent exactly as the spec writes it
    return path


def body_for(row):
    if row["body"] is None:
        return None
    shape = D._body_shape(row)
    if shape == "patch":
        return [{"op": "replace", "path": "name", "value": "x"}]
    if shape == "array":
        return [{"name": "x"}]
    return {"name": "x"}


def call_args(row):
    a = {"entity": row["entity"], **ids_for(row)}
    if row["kind"] in ("count", "search"):
        a["entity"] = re.sub(r"/(count|search)$", "", row["entity"])
    body = {"conditions": "id > 1"} if row["kind"] == "search" else body_for(row)
    if body is not None:
        a["body"] = body
    return a


def upstream_path(request):
    return request.url.path.split("/apis/3.0", 1)[1]


# ---- (a) every (kind, entity) reaches its row ------------------------------------------------------------------------


def test_project_rows_exist_and_classes():
    assert len(ROWS) == 186 and ROWS
    assert {r["cls"] for r in ROWS} == {"read", "write", "high_risk"}  # no restricted_read left in project
    assert [r for r in ROWS if r["cls"] == "high_risk" and r["kind"] not in ("delete", "action")] == []
    assert [r["entity"] for r in ROWS if r["cls"] == "high_risk" and r["kind"] == "action"] == ["tickets/convert"]
    assert all(r["cls"] == "high_risk" for r in ROWS if r["kind"] == "delete")


@pytest.mark.parametrize("kind,entity", KEYS)
async def test_every_kind_and_entity_resolves_to_its_row(full, up, kind, entity):
    rows = [r for r in ROWS if (r["kind"], r["entity"]) == (kind, entity)]
    for row in rows:
        up.seen.clear()
        up.answer = lambda r: httpx.Response(200, json={"count": 1} if row["kind"] == "count" else ([] if row["kind"] in ("list", "search") else {"id": 1}))
        res = await run(full, D.tool_name(row), **call_args(row))
        assert "error" not in res, (row["path"], res)
        assert len(up.seen) == 1, row["path"]
        assert up.last.method == row["method"]
        assert upstream_path(up.last) == expected_path(row), row["path"]


async def test_trailing_slash_template_entity(full, up):
    # the spec path is /project/projectTemplates/ ; any spelling of the entity reaches the same rows
    for ent in ("projectTemplates", "projectTemplates/", "/projectTemplates/", "PROJECTTEMPLATES"):
        up.seen.clear()
        res = await run(full, "cw_project_list", entity=ent)
        assert "error" not in res, (ent, res)
        assert up.last.method == "GET" and upstream_path(up.last) == "/project/projectTemplates/"
        res = await run(full, "cw_project_create", entity=ent, body={"name": "T"})
        assert "error" not in res, (ent, res)
        assert up.last.method == "POST" and upstream_path(up.last) == "/project/projectTemplates/"
    up.answer = lambda r: httpx.Response(200, json={"id": 3})
    assert (await run(full, "cw_project_get", entity="projectTemplates/", id=3)) == {"id": 3}
    assert upstream_path(up.last).rstrip("/") == "/project/projectTemplates/3"


async def test_billing_rates_use_the_parent_first_paths(full, up):
    await run(full, "cw_project_list", entity="billingRates", parent_id=8)
    assert upstream_path(up.last) == "/project/8/billingRates"
    await run(full, "cw_project_create", entity="billingRates", parent_id=8, body={"name": "x"})
    assert (up.last.method, upstream_path(up.last)) == ("POST", "/project/8/billingRates")
    await run(full, "cw_project_update", entity="billingRates/billingRates", parent_id=8, id=7,
              body=[{"op": "replace", "path": "name", "value": "x"}])
    assert (up.last.method, upstream_path(up.last)) == ("PATCH", "/project/billingRates/8/billingRates/7")


async def test_list_variants_pick_row_by_ids(full, up):
    await run(full, "cw_project_list", entity="projectTemplates/projectTemplateTickets")
    assert upstream_path(up.last) == "/project/projectTemplates/projectTemplateTickets"
    await run(full, "cw_project_list", entity="projectTemplates/projectTemplateTickets", parent_id=8)
    assert upstream_path(up.last) == "/project/projectTemplates/8/projectTemplateTickets"
    await run(full, "cw_project_list", entity="projectTemplates/projectTemplateTickets/tasks", parent_id=8, grandparent_id=9)
    assert upstream_path(up.last) == "/project/projectTemplates/9/projectTemplateTickets/8/tasks"
    assert refused(await run(full, "cw_project_list", entity="projectTemplates/projectTemplateTickets", id=3))
    assert refused(await run(full, "cw_project_get", entity="projects/notes", id=3))  # needs parent_id too
    assert refused(await run(full, "cw_project_get", entity="projects/notes", parent_id=3))


async def test_search_and_count_names(full, up):
    up.answer = lambda r: httpx.Response(200, json=[{"id": 1}])
    res = await run(full, "cw_project_search", entity="tickets", body={"conditions": "id > 1"})
    assert res["items"] == [{"id": 1}] and (up.last.method, upstream_path(up.last)) == ("POST", "/project/tickets/search")
    up.answer = lambda r: httpx.Response(200, json={"count": 4})
    assert await run(full, "cw_project_count", entity="tickets") == {"count": 4}
    assert (up.last.method, upstream_path(up.last)) == ("GET", "/project/tickets/count")


# ---- (b) withheld cost, budget, revenue and billing amounts ---------------------------------------------------------


def all_field_names():
    out = set()
    for r in ROWS:
        if r.get("rs") and r["rs"] in GO.FIELDS:
            out |= set(GO.FIELDS[r["rs"]].split())
    return out


def test_allow_lists_of_project_schemas_hold_no_withheld_field():
    low = {w.lower() for w in WITHHELD}
    leaks = {f for f in all_field_names() if any(part.lower() in low for part in f.split("/"))}
    assert leaks == set()
    for rs in {r["rs"] for r in ROWS if r.get("rs")}:
        for f in (GO.FIELDS.get(rs) or "").split():
            assert not re.search(r"cost|margin|hourlyrate|budget|revenue|downpayment", f, re.I), (rs, f)


def dirty_record():
    rec = {"id": 5, "name": "P", "description": "d", "actualHours": 3, "scheduledHours": 4, "billingMethod": "FixedFee",
           "company": {"id": 1, "name": "A", "hourlyRate": 3}, "phase": {"id": 2, "budgetHours": 1}}
    for w in WITHHELD:
        rec[w] = 123.45
    rec["lines"] = [{"id": 1, "costActual": 1, "revenueBilled": 2, "billingAmount": 3, "keep": "ok"}]
    return rec


READ_ENTITIES = [
    ("get", "projects/projectRecap", {"id": 7}), ("get", "tickets/finance", {"id": 7}),
    ("list", "projects/phases", {"parent_id": 8}), ("get", "projects/phases", {"parent_id": 8, "id": 7}),
    ("list", "billingRates", {"parent_id": 8}), ("get", "billingRates", {"parent_id": 8, "id": 7}),
    ("list", "projectTemplates", {}), ("get", "projectTemplates/projectTemplatePhases", {"parent_id": 8, "id": 7}),
    ("get", "tickets/tasks", {"parent_id": 8, "id": 7}), ("get", "projects/projectWorkplan", {"id": 7}),
    ("list", "projectTemplates/workplan", {"id": 7}),
]


@pytest.mark.parametrize("kind,entity,ids", READ_ENTITIES)
async def test_withheld_amounts_never_in_the_answer(full, up, kind, entity, ids):
    rec = dirty_record()
    up.answer = lambda r: httpx.Response(200, json=[rec] if kind == "list" else rec)
    res = await run(full, f"cw_project_{kind}", entity=entity, **ids)
    text = json.dumps(res).lower()
    assert "error" not in res, res
    for w in WITHHELD:
        assert w.lower() not in text, (entity, w)
    assert "123.45" not in text
    assert "ok" in text and ("actualhours" in text)  # non-money fields stay


FIELD_ROWS = [("list", "projects/phases", {"parent_id": 8}), ("list", "billingRates", {"parent_id": 8}),
              ("list", "projectTemplates", {}), ("get", "projects/projectRecap", {"id": 7}),
              ("get", "tickets/finance", {"id": 7}), ("get", "projects/phases", {"parent_id": 8, "id": 7})]


@pytest.mark.parametrize("field", WITHHELD)
async def test_withheld_field_refused_everywhere(full, up, field):
    n = len(up.seen)
    for kind, entity, ids in FIELD_ROWS:
        tool = f"cw_project_{kind}"
        assert refused(await run(full, tool, entity=entity, fields=f"id,{field}", **ids)), (entity, "fields")
        assert refused(await run(full, tool, entity=entity, fields=f"{field.upper()}", **ids)), (entity, "FIELDS")
        if kind == "list":
            for cond in (f"{field} > 1", f"{field.lower()} = 0", f"id = 1 and ({field} < 5)", f"phase/{field} = 1"):
                assert refused(await run(full, tool, entity=entity, conditions=cond, **ids)), (entity, cond)
            for order in (field, f"{field} desc", f"id, {field}"):
                assert refused(await run(full, tool, entity=entity, orderBy=order, **ids)), (entity, order)
    for entity, ids in (("projects/phases", {"parent_id": 8}), ("tickets", {}), ("projects", {}), ("projectTemplates", {}),
                        ("billingRates", {"parent_id": 8})):
        assert refused(await run(full, "cw_project_count", entity=entity, conditions=f"{field} > 1", **ids)), entity
    for entity, ids in (("tickets", {}),):
        for body in ({"conditions": f"{field} > 1"}, {"orderBy": field}, {"conditions": f"id=1 or {field}=2", "orderBy": "id"},
                     {"fields": field}):
            assert refused(await run(full, "cw_project_search", entity=entity, body=body, **ids)), body
    assert len(up.seen) == n


async def test_child_and_custom_conditions_and_other_query_names_refused(full, up):
    assert refused(await run(full, "cw_project_list", entity="projects/phases", parent_id=8, query={"customFieldConditions": "x=1"}))
    assert refused(await run(full, "cw_project_list", entity="projects/phases", parent_id=8, query={"childConditions": "x=1"}))
    assert refused(await run(full, "cw_project_list", entity="projects/phases", parent_id=8, conditions="customFields/id = 1"))
    assert refused(await run(full, "cw_project_search", entity="tickets", body={"childConditions": "x = 1"}))
    assert up.seen == []


async def test_allowed_project_queries_pass_rebuilt(full, up):
    await run(full, "cw_project_list", entity="projects/phases", parent_id=8, conditions="STATUS/id = 2 and actualHours > 1",
              orderBy="id desc", fields="description, status/name")
    p = dict(up.last.url.params)
    assert p["conditions"] == "status/id = 2 and actualHours > 1" or p["conditions"].lower() == "status/id = 2 and actualhours > 1"
    assert p["orderBy"] == "id desc" and p["fields"].split(",")[0] == "id" and "status/name" in p["fields"]


async def test_projects_count_allows_only_id(full, up):
    up.answer = lambda r: httpx.Response(200, json={"count": 2})
    assert await run(full, "cw_project_count", entity="projects", conditions="id > 1") == {"count": 2}
    assert refused(await run(full, "cw_project_count", entity="projects", conditions="estimatedTimeCost > 1"))
    assert refused(await run(full, "cw_project_count", entity="projects", conditions="budgetHours > 1"))


# ---- (c) writes go out once -----------------------------------------------------------------------------------------

UNCLEAR = "may already have been carried out"
OUTCOMES = {
    "503": lambda r: httpx.Response(503),
    "500": lambda r: httpx.Response(500, text="boom"),
    "timeout": lambda r: httpx.ReadTimeout("t"),
    "disconnect": lambda r: httpx.ReadError("gone"),
    "redirect": lambda r: httpx.Response(307, headers={"Location": "https://cw.example.com/other"}),
    "empty200": lambda r: httpx.Response(200, content=b""),
}


@pytest.mark.parametrize("row", WRITE_ROWS, ids=lambda r: f"{r['method']} {r['path']}")
@pytest.mark.parametrize("outcome", list(OUTCOMES))
async def test_write_unclear_outcome_is_sent_once(full, up, row, outcome):
    up.answer = OUTCOMES[outcome]
    res = await run(full, D.tool_name(row), **call_args(row))
    assert "error" in res, res
    assert len(up.seen) == 1
    assert res["error"].get("retryable") is False, res
    assert UNCLEAR in res["error"]["message"]


@pytest.mark.parametrize("row", WRITE_ROWS, ids=lambda r: f"{r['method']} {r['path']}")
async def test_write_429_and_vendor_4xx_and_success(full, up, row):
    args = call_args(row)
    up.answer = lambda r: httpx.Response(429, headers={"Retry-After": "0"})
    res = await run(full, D.tool_name(row), **args)
    assert len(up.seen) == 1 and res["error"]["retryable"] is True and "not carried out" in res["error"]["message"].lower()
    up.seen.clear()
    up.answer = lambda r: httpx.Response(400, json={"code": "InvalidObject", "message": "Name is required here"})
    res = await run(full, D.tool_name(row), **args)
    assert len(up.seen) == 1 and "Name is required here" in res["error"]["message"] and res["error"].get("retryable") is not True
    assert UNCLEAR not in res["error"]["message"]
    up.seen.clear()
    up.answer = lambda r: httpx.Response(201, json={"id": 99, "name": "x", "costActual": 5})
    res = await run(full, D.tool_name(row), **args)
    assert len(up.seen) == 1 and "error" not in res and res.get("id") == 99 and "costActual" not in res
    assert up.last.method == row["method"]
    assert ("content-type" in up.last.headers and up.last.headers["content-type"].startswith("application/json")) == (row["body"] is not None)


async def test_ticket_convert_is_high_risk_and_separate(up, creds):
    full = build(up)
    names = {t.name for t in full._tool_manager.list_tools()}
    assert "cw_project_action_high_risk" in names and "cw_project_action" in names
    convert = {"recordType": "ProjectIssue"}
    assert refused(await run(full, "cw_project_action", entity="tickets/convert", parent_id=8, body=convert))
    assert up.seen == []
    up.answer = lambda r: httpx.Response(200, json={"id": 8})
    res = await run(full, "cw_project_action_high_risk", entity="tickets/convert", parent_id=8, body=convert)
    assert "error" not in res and (up.last.method, upstream_path(up.last)) == ("POST", "/project/tickets/8/convert")
    assert json.loads(up.last.content) == convert
    # the plain actions are not in the high risk tool
    assert refused(await run(full, "cw_project_action_high_risk", entity="projects/applyTemplate", parent_id=8, id=2, body={}))
    tool = {t.name: t for t in full._tool_manager.list_tools()}["cw_project_action_high_risk"]
    assert tool.annotations.destructiveHint is True and "High risk" in tool.description


async def test_write_bodies_are_checked_before_sending(full, up):
    for tool, args in (
        ("cw_project_update", {"entity": "tickets", "id": 7, "body": {"name": "x"}}),       # patch must be a list
        ("cw_project_update", {"entity": "tickets", "id": 7, "body": [{"op": "move", "path": "/x"}]}),
        ("cw_project_update", {"entity": "tickets", "id": 7, "body": [{"op": "replace", "path": "/x"}]}),
        ("cw_project_create", {"entity": "projects/notes", "parent_id": 8}),                # body required
        ("cw_project_create", {"entity": "projects/notes", "parent_id": 8, "body": [1]}),
        ("cw_project_delete", {"entity": "projects", "id": 7, "body": {"x": 1}}),
        ("cw_project_delete", {"entity": "projects"}),                                         # id missing
        ("cw_project_delete", {"entity": "projects", "id": "7/../8"}),
        ("cw_project_delete", {"entity": "projects", "id": 0}),
        ("cw_project_delete", {"entity": "projects", "id": -1}),
        ("cw_project_delete", {"entity": "projects", "id": True}),
    ):
        assert refused(await run(full, tool, **args)), (tool, args)
    assert up.seen == []


async def test_delete_tool_and_confirm(full, up):
    props = {t.name: set(t.parameters["properties"]) for t in full._tool_manager.list_tools()}
    assert all("confirm" not in p for p in props.values())
    up.answer = lambda r: httpx.Response(204)
    res = await run(full, "cw_project_delete", entity="projects", id=7)
    assert "error" not in res and (up.last.method, upstream_path(up.last)) == ("DELETE", "/project/projects/7")


async def test_write_does_not_follow_redirect_or_retry_after_5xx(full, up):
    calls = []

    def answer(r):
        calls.append(r.url.path)
        return httpx.Response(302, headers={"Location": "https://cw.example.com/v4_6_release/apis/3.0/project/other"})

    up.answer = answer
    res = await run(full, "cw_project_create", entity="projects/notes", parent_id=8, body={"text": "x"})
    assert len(calls) == 1 and UNCLEAR in res["error"]["message"]


# ---- (d) classes that are not registered -----------------------------------------------------------------------------


def names(mcp):
    return {t.name for t in mcp._tool_manager.list_tools()}


def test_default_served_has_every_class(up, creds):
    assert D.SERVED == ("read", "restricted_read", "write", "high_risk")
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, ops=ROWS, fields=GO.FIELDS, transport=httpx.MockTransport(up))
    got = {n for n in names(mcp) if n.startswith("cw_project_")}
    assert got == {f"cw_project_{k}" for k in ("list", "get", "count", "search", "create", "update", "replace", "delete", "action")} | {
        "cw_project_action_high_risk"}


async def test_every_project_tool_is_hidden_and_unknown_without_the_header(up, creds, gate):
    mcp = build(up)
    assert await gate.listed(mcp) == {}
    assert set(await gate.listed(mcp, opened=True)) == names(mcp)
    missing = await gate.called(mcp, "cw_project_nothing", {"entity": "projects", "id": 1})
    for n in sorted(names(mcp)):
        got = await gate.called(mcp, n, {"entity": "projects", "id": 1})
        assert got.isError and got.content[0].text == missing.content[0].text.replace("cw_project_nothing", n), n
    for n in ("cw_project_list_restricted", "cw_project_get_restricted"):
        for opened in (False, True):
            assert (await gate.called(mcp, n, {"entity": "projects"}, opened=opened)).isError
    assert up.seen == []


async def test_unserved_writes_are_unknown_tools(up, creds):
    mcp = build(up, served=("read",))
    for n in ("cw_project_create", "cw_project_update", "cw_project_replace", "cw_project_delete", "cw_project_action",
              "cw_project_action_high_risk", "cw_project_list_restricted", "cw_project_get_restricted"):
        with pytest.raises(Exception):
            await mcp.call_tool(n, {"entity": "projects"})
    assert up.seen == []


def test_no_restricted_project_tools_and_names(full):
    got = {n for n in names(full) if n.startswith("cw_project_")}
    assert not [n for n in got if n.endswith("_restricted")]
    assert got == {f"cw_project_{k}" for k in ("list", "get", "count", "search", "create", "update", "replace", "delete", "action")} | {
        "cw_project_action_high_risk"}
    for t in full._tool_manager.list_tools():
        assert t.meta["requiresExplicitGrant"] is True and t.description.endswith("[not yet tested with a live account]")


async def test_grant_off_refuses_without_a_request(up, creds):
    mcp = build(up, check=lambda _n: False)
    for n, a in (("cw_project_list", {"entity": "projectTypes"}), ("cw_project_delete", {"entity": "projects", "id": 1})):
        res = await run(mcp, n, **a)
        assert res["error"]["code"] == "unauthorized"
    assert up.seen == []


async def test_unknown_or_covered_entities_are_absent(full, up):
    # projects list/get/create/update are served by the old tools, not by these rows
    for tool, a in (("cw_project_list", {"entity": "projects"}), ("cw_project_get", {"entity": "projects", "id": 1}),
                    ("cw_project_create", {"entity": "projects", "body": {"name": "x"}}),
                    ("cw_project_update", {"entity": "projects/phases/x", "parent_id": 1, "id": 2, "body": [{"op": "remove", "path": "a"}]}),
                    ("cw_project_list", {"entity": "tickets"}), ("cw_project_list", {"entity": "../service/tickets"}),
                    ("cw_project_list", {"entity": "tickets/search"}), ("cw_project_get", {"entity": "tokens", "id": 1}),
                    ("cw_project_list", {"entity": "projects/projectRecap"}), ("cw_project_get", {"entity": "service/tickets", "id": 1}),
                    ("cw_project_action", {"entity": "tickets/convert", "parent_id": 1, "body": {"recordType": "x"}})):
        res = await run(full, tool, **a)
        assert refused(res), (tool, a, res)
    assert up.seen == []


async def test_old_tools_kept(creds):
    from connectwise_manage_mcp.server import create_mcp
    mcp = create_mcp(Settings())
    assert {"cw_get_project", "cw_search_projects"} <= {t.name for t in mcp._tool_manager.list_tools()}


# ---- (e) paging text -------------------------------------------------------------------------------------------------


def rows(n, start=1, pad=0):
    return [{"id": i, "name": f"n{i}" + "x" * pad} for i in range(start, start + n)]


async def test_full_page_with_link_header_says_how_to_continue(full, up):
    up.answer = lambda r: httpx.Response(200, json=rows(25), headers={"Link": '<https://cw.example.com/x?page=2>; rel="next"'})
    res = await run(full, "cw_project_list", entity="projectTypes")
    assert res["has_more"] is True and res["page"] == 1 and res["page_size"] == 25 and res["count"] == 25
    assert "page=2" in res["next"] and "pageSize=25" in res["next"]
    assert dict(up.last.url.params)["pageSize"] == "25" and dict(up.last.url.params)["page"] == "1"
    up.answer = lambda r: httpx.Response(200, json=rows(25, 26), headers={"Link": '<u>; rel="prev", <v>; rel="next"'})
    res = await run(full, "cw_project_list", entity="projectTypes", page=2)
    assert res["page"] == 2 and "page=3" in res["next"]


async def test_last_page_has_no_next(full, up):
    up.answer = lambda r: httpx.Response(200, json=rows(3), headers={"Link": '<u>; rel="prev"'})
    res = await run(full, "cw_project_list", entity="projectTypes", page=4)
    assert res["has_more"] is False and "next" not in res and res["count"] == 3


async def test_full_page_without_link_header_assumes_more(full, up):
    up.answer = lambda r: httpx.Response(200, json=rows(10))
    res = await run(full, "cw_project_list", entity="statuses", pageSize=10)
    assert res["has_more"] is True and "page=2" in res["next"] and "pageSize=10" in res["next"]
    up.answer = lambda r: httpx.Response(200, json=rows(9))
    assert (await run(full, "cw_project_list", entity="statuses", pageSize=10))["has_more"] is False


async def test_page_size_is_capped_and_checked(full, up):
    await run(full, "cw_project_list", entity="statuses", pageSize=500)
    assert dict(up.last.url.params)["pageSize"] == "50"
    n = len(up.seen)
    for bad in (0, -1, "x", True, 1.5):
        assert refused(await run(full, "cw_project_list", entity="statuses", pageSize=bad)), bad
    for bad in (0, "abc", False):
        assert refused(await run(full, "cw_project_list", entity="statuses", page=bad)), bad
    assert len(up.seen) == n


async def test_cursor_paging(full, up):
    up.answer = lambda r: httpx.Response(200, json=rows(5, 11), headers={"Link": '<u>; rel="next"'})
    res = await run(full, "cw_project_list", entity="statuses", pageId=10, pageSize=5)
    assert dict(up.last.url.params)["pageId"] == "10" and "page" not in dict(up.last.url.params)
    assert res["page_id"] == 10 and "pageId=15" in res["next"] and "pageSize=5" in res["next"]


async def test_oversize_page_is_cut_and_says_how_to_continue(full, up):
    up.answer = lambda r: httpx.Response(200, json=rows(50, pad=2000))
    res = await run(full, "cw_project_list", entity="projectTemplates", pageSize=50)
    assert res["truncated"] is True and res["has_more"] is True and 1 <= res["count"] < 50
    assert len(json.dumps(res)) <= D.MAX_CHARS
    m = re.search(r"page=(\d+) and pageSize=(\d+)", res["next"])
    assert m and int(m.group(2)) == res["count"]
    assert (int(m.group(1)) - 1) * int(m.group(2)) == res["count"]  # next page starts right after the last shown row
    assert "Cut to" in res["note"]


async def test_oversize_single_record_is_cut_by_slim_or_flagged(full, up):
    rec = {"id": 1, **{f"f{i}": "y" * 900 for i in range(60)}}
    up.answer = lambda r: httpx.Response(200, json=rec)
    res = await run(full, "cw_project_get", entity="projects/phases", parent_id=8, id=1)
    assert res.get("truncated") is True and "fields" in res["note"] and len(json.dumps(res)) <= D.MAX_CHARS + 400


async def test_empty_and_non_json_answers(full, up):
    up.answer = lambda r: httpx.Response(204)
    assert await run(full, "cw_project_list", entity="statuses") == {"items": [], "count": 0, "has_more": False}
    up.answer = lambda r: httpx.Response(200, text="<html>")
    res = await run(full, "cw_project_list", entity="statuses")
    assert res["error"]["retryable"] is True
    up.answer = lambda r: httpx.Response(404, json={"code": "NotFound", "message": "Project 7 not found"})
    res = await run(full, "cw_project_get", entity="projects/projectRecap", id=7)
    assert "not found" in res["error"]["message"].lower()
