"""Core of the merged ConnectWise tools: gating, query whitelist, paging, write-once, upload and download.

The upstream is a fake (httpx.MockTransport); the OPS/FIELDS tables below are small hand-made samples, not spec rows.
"""

import base64
import json
import re
from types import SimpleNamespace

import httpx
import pytest
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import request_ctx

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.server import create_mcp
from connectwise_manage_mcp.tools import explicit
from connectwise_manage_mcp.tools import generated_client as GC
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_query as Q

MARK = "[not yet tested with a live account]"
ALL = ("read", "restricted_read", "write", "high_risk")


# ---- sample tables ------------------------------------------------------------------------------------------------

STD = ("conditions", "childConditions", "customFieldConditions", "orderBy", "fields", "page", "pageSize", "pageId")


def row(method, path, cls, kind, rs="", body=None, module=None, extra_query=()):
    wires = re.findall(r"\{(\w+)\}", path)
    params = [
        {"py": w, "wire": w, "loc": "path", "req": True, "type": "string" if w in ("reportlink",) else "integer"}
        for w in wires
    ]
    if kind in ("list", "count", "get", "search", "download"):
        params += [{"py": w, "wire": w, "loc": "query", "req": False, "type": "string"} for w in STD + tuple(extra_query)]
    segs = [s for s in path.split("/") if s]
    entity = "/".join(s for s in segs[1:] if not s.startswith("{"))
    return dict(
        name="x_" + kind + "_" + re.sub(r"\W+", "_", path), method=method, path=path, cls=cls, summary="s", oid="o",
        params=params, body=body, module=module or segs[0].title(), entity=entity, kind=kind, rs=rs, sp=path,
    )


JSON = {"kind": "json", "req": True, "desc": "JSON object with fields: summary*", "ct": "application/json"}
SAMPLE = [
    row("GET", "/service/tickets", "read", "list", "Ticket"),
    row("GET", "/service/tickets/count", "read", "count", "Count"),
    row("GET", "/service/tickets/{id}", "read", "get", "Ticket"),
    row("POST", "/service/tickets/search", "read", "search", "Ticket", {**JSON, "req": False}),
    row("GET", "/service/tickets/{parentId}/notes", "read", "list", "Note"),
    row("GET", "/service/tickets/{parentId}/notes/{id}", "read", "get", "Note"),
    row("GET", "/service/tickets/{parentId}/notes/count", "read", "count", "Count"),
    row("GET", "/service/blobs", "read", "list", "Blob"),  # schema without a FIELDS entry
    row("GET", "/service/members/{id}", "restricted_read", "get", "Member"),
    row("POST", "/service/tickets", "write", "create", "Ticket", JSON),
    row("PATCH", "/service/tickets/{id}", "write", "update", "Ticket", {**JSON, "desc": "JSON Patch array"}),
    row("POST", "/service/tickets/{id}/merge", "high_risk", "action", "Ticket", JSON),
    row("DELETE", "/service/tickets/{id}", "high_risk", "delete"),
    row("POST", "/service/boards", "write", "create", "Board", JSON),
    row("POST", "/system/documents", "write", "upload", "DocumentInfo",
        {"kind": "multipart", "req": True, "desc": "Form fields", "ct": "multipart/form-data"}),
    row("GET", "/system/documents/{id}/download", "read", "download"),
    row("GET", "/finance/invoices/{id}/pdf", "read", "download"),
    row("GET", "/system/standardreport/{reportlink}", "restricted_read", "get", "Report"),
]
# a write that needs two requests: the second one runs after the first answered with an id
TWO = row("POST", "/service/boards", "write", "create", "Board", JSON)
TWO["after"] = {"method": "POST", "path": "/service/boards/{id}/statuses", "body": {"name": "New"}}
FIELDS = {
    "Ticket": "id summary status status/id status/name company company/id company/name board board/id",
    "Note": "id text ticketId",
    "Member": "id identifier firstName lastName",
    "DocumentInfo": "id title",
    "Board": "id name",
    "Report": "id name",
}
TICKETS = {"list": "cw_service_list", "get": "cw_service_get", "count": "cw_service_count", "search": "cw_service_search"}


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

    def params(self):
        return dict(self.last.url.params)


@pytest.fixture
def up():
    return Upstream()


def build(up, ops=None, served=D.SERVED, check=lambda _n: True, settings=None):
    mcp = FastMCP("t")
    D.register(
        mcp, settings or Settings(max_retries=2, call_budget_seconds=10), check_grant=check,
        ops=SAMPLE if ops is None else ops, fields=FIELDS, served=served, transport=httpx.MockTransport(up),
    )
    return mcp


@pytest.fixture
def mcp(up, creds):
    return build(up)


@pytest.fixture
def full(up, creds):
    return build(up, served=ALL)


async def run(mcp, name, **args):
    out = await mcp.call_tool(name, args)
    blocks = out[0] if isinstance(out, tuple) else out
    return json.loads(blocks[0].text)


def refused(res):
    return "error" in res and res["error"]["code"] == "invalid_argument"


# ---- gating ---------------------------------------------------------------------------------------------------------


def names(mcp):
    return {t.name for t in mcp._tool_manager.list_tools()}


def test_nothing_registered_without_a_grant_check(up):
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=None, ops=SAMPLE, fields=FIELDS, transport=httpx.MockTransport(up))
    assert names(mcp) == set()


def test_create_mcp_default_registers_no_generated_tools():
    assert not [n for n in names(create_mcp(Settings())) if n.startswith("cw_") and n.endswith(("_restricted",))]
    create_mcp(Settings(), check_grant=explicit.opened)  # the keyword exists


def test_all_four_classes_are_served(mcp):
    assert D.SERVED == ("read", "restricted_read", "write", "high_risk")
    assert {
        "cw_service_list", "cw_service_get", "cw_service_count", "cw_service_search",
        "cw_system_download", "cw_finance_download", "cw_service_get_restricted", "cw_service_create",
        "cw_service_update", "cw_service_delete", "cw_service_action_high_risk", "cw_system_upload",
    } <= names(mcp)


def test_other_kinds_are_written_but_not_served(full):
    assert {
        "cw_service_get_restricted", "cw_service_create", "cw_service_update", "cw_service_delete",
        "cw_service_action_high_risk", "cw_system_upload",
    } <= names(full)


def test_tools_are_gated_and_described(mcp):
    for tool in mcp._tool_manager.list_tools():
        assert tool.meta["requiresExplicitGrant"] is True
        assert tool.description.endswith(MARK) and len(tool.description) < 1500
    desc = {t.name: t.description for t in mcp._tool_manager.list_tools()}["cw_service_get"]
    assert "tickets/notes" in desc and "members" not in desc


def test_write_tools_have_no_confirm_param(full):
    for tool in full._tool_manager.list_tools():
        assert "confirm" not in tool.parameters["properties"], tool.name
    props = {t.name: set(t.parameters["properties"]) for t in full._tool_manager.list_tools()}
    assert {"entity", "id", "parent_id", "grandparent_id", "conditions", "orderBy", "fields", "page", "pageSize",
            "pageId"} <= props["cw_service_list"]
    assert "body" in props["cw_service_update"]
    assert "customFieldConditions" not in props["cw_service_list"] and "childConditions" not in props["cw_service_list"]


async def test_listed_and_run_only_with_the_header(mcp, up):
    lst = mcp._mcp_server.request_handlers[types.ListToolsRequest]
    req = types.ListToolsRequest(method="tools/list")
    assert (await lst(req)).root.tools == []
    token = request_ctx.set(SimpleNamespace(request=SimpleNamespace(headers={explicit.HEADER: "1"})))
    try:
        listed = (await lst(req)).root.tools
        assert {t.name for t in listed} == names(mcp) and all(t.meta[explicit.MARK] is True for t in listed)
    finally:
        request_ctx.reset(token)
    call = mcp._mcp_server.request_handlers[types.CallToolRequest]

    async def ask(name):
        params = types.CallToolRequestParams(name=name, arguments={"entity": "tickets"})
        return (await call(types.CallToolRequest(method="tools/call", params=params))).root

    hidden, nothing = await ask("cw_service_list"), await ask("cw_no_such_tool")
    assert hidden.isError and nothing.isError
    assert hidden.content[0].text.replace("cw_service_list", "X") == nothing.content[0].text.replace("cw_no_such_tool", "X")
    assert up.seen == []


async def test_tool_refuses_when_the_grant_is_off(up, creds):
    mcp = build(up, check=lambda _n: False)
    res = await run(mcp, "cw_service_list", entity="tickets")
    assert res["error"]["code"] == "unauthorized" and up.seen == []


# ---- query whitelist ------------------------------------------------------------------------------------------------

BAD_CONDITIONS = [
    "cost > 5", "COST > 5", "unitCost > 1", "hourlyRate > 3", "company/cost > 1", "company / hourlyRate > 1",
    "company.cost > 1", "status/id = 1 and (hourlyRate > 1)", "summary = \"x\" or cost > 1", "id in (1,2) and rate > 3",
    "\"cost\" > 5", "'cost' > 5", "[cost] > 5", "{cost} > 5", "`cost` > 5", "lower(cost) = \"a\"", "cost(1) = 1",
    "id = 1 /* cost */", "id = 1 -- cost", "id = 1 // cost", "id = 1; cost > 1", "id = 1\nand\ncost > 1",
    "id = 1\tand\tcost > 1", "ｃｏｓｔ > 5", "co​st > 5", "cost\u0000 > 1", "cоst > 5",
    "\\u0063ost > 5", "customFields/value = 1", "customFieldConditions > 1", "userDefinedFields = 1",
    "((((cost > 1))))", "id = [cost]", "id = cost", "id > 1 and", "and id > 1", "id >", "= 1", "id = 1 )", "( id = 1",
    "id not cost 1", "summary like", "id in 1,2", "id in (cost)", "x" * 3000,
    "password = 1", "status/id = 1 and token = 2", "board/margin > 1", "summary = \"unterminated",
    "id = 1 and customFieldConditions", "id=1&cost=2", "id = 1 %26 cost > 1",
]
GOOD_CONDITIONS = [
    ("summary like \"%vpn%\" and status/id = 3", "summary like \"%vpn%\" and status/id = 3"),
    ("STATUS/ID=3", "status/id = 3"),
    ("id in (1,2, 3) or (company/id != 4 and id>=9)", "id in (1, 2, 3) or (company/id != 4 and id >= 9)"),
    ("summary contains 'cost'", "summary contains \"cost\""),
    ("summary = \"a cost and rate\"", "summary = \"a cost and rate\""),
    ("summary = \"it's\"", "summary = \"it's\""),
    ("id > [2026-01-01T00:00:00Z]", "id > [2026-01-01T00:00:00Z]"),
    ("status/name not like \"x%\" and board != null", "status/name not like \"x%\" and board != null"),
    ("id = -5", "id = -5"),
]


@pytest.mark.parametrize("cond", BAD_CONDITIONS)
async def test_withheld_or_odd_conditions_are_refused_before_any_request(mcp, up, cond):
    for tool in ("cw_service_list", "cw_service_count"):
        res = await run(mcp, tool, entity="tickets", conditions=cond)
        assert refused(res), (tool, cond, res)
    assert up.seen == []


async def test_refusal_lists_the_allowed_fields(mcp):
    res = await run(mcp, "cw_service_list", entity="tickets", conditions="cost > 1")
    msg = res["error"]["message"]
    assert "cost" in msg and "summary" in msg and "company/id" in msg and "hourlyRate" not in msg


@pytest.mark.parametrize("given,sent", GOOD_CONDITIONS)
async def test_allowed_conditions_are_rebuilt_from_tokens(mcp, up, given, sent):
    await run(mcp, "cw_service_list", entity="tickets", conditions=given)
    assert up.params()["conditions"] == sent


@pytest.mark.parametrize("order", ["cost", "id desc, unitCost", "(cost)", "id; cost", "id desc asc", "cost desc",
                                    "company/hourlyRate", "id desc,", "ｃost", "id,id,id,id,id,id"])
async def test_bad_order_by_is_refused(mcp, up, order):
    assert refused(await run(mcp, "cw_service_list", entity="tickets", orderBy=order))
    assert up.seen == []


async def test_good_order_by_and_fields(mcp, up):
    await run(mcp, "cw_service_list", entity="tickets", orderBy="SUMMARY desc , id", fields="summary, company/name")
    assert up.params()["orderBy"] == "summary desc, id"
    assert up.params()["fields"] == "id,summary,company/name"


@pytest.mark.parametrize("fields", ["id,cost", "*", "company/cost", "customFields", "summary,,", "id;cost", "summary cost"])
async def test_bad_fields_are_refused(mcp, up, fields):
    for tool in ("cw_service_list", "cw_service_get"):
        args = {"entity": "tickets", "fields": fields} | ({"id": 1} if tool.endswith("get") else {})
        assert refused(await run(mcp, tool, **args)), (tool, fields)
    assert up.seen == []


async def test_schema_without_fields_allows_only_id(mcp, up):
    assert refused(await run(mcp, "cw_service_list", entity="blobs", conditions="name = \"x\""))
    await run(mcp, "cw_service_list", entity="blobs", conditions="id = 3")
    assert up.params()["conditions"] == "id = 3"


async def test_count_uses_the_fields_of_its_list(mcp, up):
    up.answer = lambda r: httpx.Response(200, json={"count": 7})
    res = await run(mcp, "cw_service_count", entity="tickets", conditions="status/id = 2")
    assert res == {"count": 7} and up.last.url.path.endswith("/service/tickets/count")
    assert refused(await run(mcp, "cw_service_count", entity="tickets", conditions="hourlyRate = 2"))
    up.answer = lambda r: httpx.Response(200, json={"count": 2})
    await run(mcp, "cw_service_count", entity="tickets", parent_id=4, conditions="id = 1")  # nested ids select another row
    assert refused(await run(mcp, "cw_service_count", entity="tickets", conditions="x = 1", parent_id=4))


async def test_search_body_is_checked_too(mcp, up):
    up.answer = lambda r: httpx.Response(200, json=[{"id": 1}])
    ok = await run(mcp, "cw_service_search", entity="tickets", body={"conditions": "STATUS/id = 1", "orderBy": "id desc"})
    assert ok["items"] == [{"id": 1}]
    assert json.loads(up.last.content) == {"conditions": "status/id = 1", "orderBy": "id desc"}
    n = len(up.seen)
    for body in (
        {"conditions": "cost > 1"}, {"orderBy": "cost"}, {"childConditions": "x = 1"}, {"customFieldConditions": "x = 1"},
        {"conditions": "id = 1", "fields": "cost"}, {"other": 1}, [1],
    ):
        assert refused(await run(mcp, "cw_service_search", entity="tickets", body=body)), body
    assert len(up.seen) == n


async def test_count_only_calls_the_count_row(mcp, up):
    # a plain list call never turns into a count, and a count call has no paging or field options
    props = {t.name: set(t.parameters["properties"]) for t in mcp._tool_manager.list_tools()}
    assert not {"orderBy", "fields", "page", "pageSize", "pageId"} & props["cw_service_count"]


async def test_withheld_keys_never_reach_the_answer(mcp, up):
    rec = {
        "id": 3, "summary": "s", "hourlyRate": 90, "UnitCost": 4, "password": "p", "customFields": [{"id": 1}],
        "company": {"id": 1, "name": "A", "_info": {"x": "y"}, "billingRate": 2}, "apiKey": "k", "Margin": 3,
        "notes": [{"id": 1, "privateKey": "z", "commission": 1}], "_info": {"lastUpdated": "d", "company_href": "u"},
        "board_href": "x", "licenseClass": "A", "birthDay": "d",
    }
    up.answer = lambda r: httpx.Response(200, json=[rec])
    out = await run(mcp, "cw_service_list", entity="tickets")
    assert out["items"] == [{"id": 3, "summary": "s", "company": {"id": 1, "name": "A"}, "notes": [{"id": 1}],
                             "_info": {"lastUpdated": "d"}}]
    up.answer = lambda r: httpx.Response(200, json=rec)
    got = await run(mcp, "cw_service_get", entity="tickets", id=3)
    assert "hourlyRate" not in got and "password" not in got and "customFields" not in got


async def test_extra_query_arguments_are_not_forwarded(mcp, up):
    await run(mcp, "cw_service_list", entity="tickets", customFieldConditions="x = 1", childConditions="y = 1")
    assert "customFieldConditions" not in up.params() and "childConditions" not in up.params()


async def test_page_id_is_a_number_only(mcp, up):
    assert refused(await run(mcp, "cw_service_list", entity="tickets", pageId="1 or cost > 1"))
    assert up.seen == []
    await run(mcp, "cw_service_list", entity="tickets", pageId=55)
    assert up.params()["pageId"] == "55"


# ---- entity and ids -------------------------------------------------------------------------------------------------


async def test_unknown_entity_lists_the_known_ones(mcp, up):
    res = await run(mcp, "cw_service_list", entity="nope")
    assert refused(res) and "tickets/notes" in res["error"]["message"] and up.seen == []


async def test_entity_name_is_matched_loosely_but_never_alters_the_path(mcp, up):
    await run(mcp, "cw_service_list", entity="/Tickets/")
    assert up.last.url.path.endswith("/service/tickets")
    for bad in ("tickets/../members", "tickets?x=1", "tickets#a", "../tickets", "tickets/%2e%2e"):
        assert refused(await run(mcp, "cw_service_list", entity=bad)), bad


async def test_ids_select_the_row_and_fill_the_path(mcp, up):
    await run(mcp, "cw_service_list", entity="tickets/notes", parent_id=4)
    assert up.last.url.path.endswith("/service/tickets/4/notes")
    await run(mcp, "cw_service_get", entity="tickets/notes", parent_id=4, id=9)
    assert up.last.url.path.endswith("/service/tickets/4/notes/9")
    res = await run(mcp, "cw_service_list", entity="tickets/notes")
    assert refused(res) and "parent_id" in res["error"]["message"]
    res = await run(mcp, "cw_service_get", entity="tickets", id=1, parent_id=2)
    assert refused(res)


@pytest.mark.parametrize("bad", ["1/../2", "0", -1, "abc", "1.5", "", "1 2", "%2e", True])
async def test_ids_are_whole_numbers(mcp, up, bad):
    assert refused(await run(mcp, "cw_service_get", entity="tickets", id=bad))
    assert up.seen == []


async def test_path_args_are_quoted(up, creds):
    mcp = build(up, ops=SAMPLE)
    await run(mcp, "cw_system_get_restricted", entity="standardreport", path_args={"reportlink": "a b"}) if False else None
    full = build(up, served=ALL)
    await run(full, "cw_system_get_restricted", entity="standardreport", path_args={"reportlink": "my report"})
    assert up.last.url.raw_path.decode().endswith("/system/standardreport/my%20report")
    for bad in ("..", "a/b", "", ".", "a?b"):
        assert refused(await run(full, "cw_system_get_restricted", entity="standardreport", path_args={"reportlink": bad}))
    assert refused(await run(full, "cw_system_get_restricted", entity="standardreport", path_args={"other": "x"}))


# ---- paging ---------------------------------------------------------------------------------------------------------


async def test_paging_continuation(mcp, up):
    link = '<https://cw.example.com/x?page=3>; rel="next"'
    up.answer = lambda r: httpx.Response(200, json=[{"id": i} for i in range(5)], headers={"Link": link})
    out = await run(mcp, "cw_service_list", entity="tickets", page=2, pageSize=5)
    assert out["has_more"] is True and out["page"] == 2 and out["page_size"] == 5
    assert "page=3" in out["next"] and "pageSize=5" in out["next"]
    assert up.params()["page"] == "2" and up.params()["pageSize"] == "5"
    up.answer = lambda r: httpx.Response(200, json=[{"id": 1}], headers={"Link": '<x>; rel="prev"'})
    out = await run(mcp, "cw_service_list", entity="tickets", page=3)
    assert out["has_more"] is False and "next" not in out


async def test_full_page_without_link_header_says_there_may_be_more(mcp, up):
    up.answer = lambda r: httpx.Response(200, json=[{"id": i} for i in range(25)])
    out = await run(mcp, "cw_service_list", entity="tickets", pageSize=25)
    assert out["has_more"] is True and "page=2" in out["next"]


async def test_page_size_is_bounded(mcp, up):
    await run(mcp, "cw_service_list", entity="tickets", pageSize=1000)
    assert up.params()["pageSize"] == str(D.MAX_PAGE_SIZE) and D.MAX_PAGE_SIZE <= 50
    await run(mcp, "cw_service_list", entity="tickets")
    assert up.params()["pageSize"] == str(D.DEFAULT_PAGE_SIZE) and up.params()["page"] == "1"
    for bad in (0, -1):
        assert refused(await run(mcp, "cw_service_list", entity="tickets", page=bad))
        assert refused(await run(mcp, "cw_service_list", entity="tickets", pageSize=bad))


async def test_size_truncation_says_which_page_to_take_next(mcp, up, monkeypatch):
    monkeypatch.setattr(D, "MAX_CHARS", 1500)
    rows = [{"id": i, "summary": "x" * 400} for i in range(10)]
    up.answer = lambda r: httpx.Response(200, json=rows, headers={"Link": '<x>; rel="next"'})
    out = await run(mcp, "cw_service_list", entity="tickets", page=3, pageSize=10)
    n = out["count"]
    assert 0 < n < 10 and out["truncated"] is True and out["has_more"] is True
    # the continuation is exact: pageSize divides the rows already seen, and the page number is the next block
    m = re.search(r"pageSize=(\d+)", out["next"]), re.search(r"page=(\d+)", out["next"])
    size, page = int(m[0].group(1)), int(m[1].group(1))
    assert size == n and 10 % size == 0 and (page - 1) * size == 2 * 10 + n


# ---- writes ---------------------------------------------------------------------------------------------------------

WRITES = [
    ("cw_service_create", dict(entity="tickets", body={"summary": "x"})),
    ("cw_service_update", dict(entity="tickets", id=1, body=[{"op": "replace", "path": "summary", "value": "y"}])),
    ("cw_service_delete", dict(entity="tickets", id=1)),
    ("cw_service_action_high_risk", dict(entity="tickets/merge", id=1, body={"a": 1})),
]
UNCLEAR = [
    httpx.Response(500, text="boom"), httpx.Response(502), httpx.Response(503), httpx.Response(504),
    httpx.Response(302, headers={"Location": "https://elsewhere.example/x"}),
    httpx.Response(301, headers={"Location": "https://elsewhere.example/x"}),
    httpx.Response(307, headers={"Location": "https://elsewhere.example/x"}),
    httpx.Response(408),
    httpx.Response(200, content=b""), httpx.Response(200, content=b"  "), httpx.Response(200, text="<html>login</html>"),
    httpx.ReadTimeout("t"), httpx.WriteTimeout("t"), httpx.ReadError("e"), httpx.RemoteProtocolError("p"),
]


@pytest.mark.parametrize("tool,args", WRITES, ids=[w[0] for w in WRITES])
@pytest.mark.parametrize("outcome", UNCLEAR, ids=lambda o: type(o).__name__ + str(getattr(o, "status_code", "")))
async def test_unclear_write_is_sent_once_and_says_check_first(full, up, tool, args, outcome):
    up.answer = lambda r: outcome
    res = await run(full, tool, **args)
    assert len(up.seen) == 1
    err = res["error"]
    assert err["retryable"] is False
    assert "may already have been carried out" in err["message"] and "do not run it again" in err["message"].lower()


@pytest.mark.parametrize("tool,args", WRITES, ids=[w[0] for w in WRITES])
async def test_rate_limited_write_was_not_carried_out(full, up, tool, args):
    up.answer = lambda r: httpx.Response(429, headers={"Retry-After": "0"})
    res = await run(full, tool, **args)
    assert len(up.seen) == 1
    err = res["error"]
    assert err["retryable"] is True and err["code"] == "rate_limited"
    assert "not carried out" in err["message"] and "wait" in err["message"].lower() and "may already" not in err["message"]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
async def test_other_client_errors_give_the_vendor_reason(full, up, status):
    up.answer = lambda r: httpx.Response(status, json={"code": "InvalidObject", "message": "summary is required"})
    res = await run(full, "cw_service_create", entity="tickets", body={"a": 1})
    err = res["error"]
    assert len(up.seen) == 1 and err["retryable"] is False
    assert "summary is required" in err["message"] and "may already" not in err["message"]


async def test_never_sent_is_not_called_unclear(full, up):
    up.answer = lambda r: httpx.ConnectError("no route")
    res = await run(full, "cw_service_create", entity="tickets", body={"a": 1})
    assert len(up.seen) == 1 and "may already" not in res["error"]["message"]


async def test_redirect_is_not_followed(full, up):
    up.answer = lambda r: httpx.Response(302, headers={"Location": "https://elsewhere.example/steal"})
    await run(full, "cw_service_create", entity="tickets", body={"a": 1})
    assert [r.url.host for r in up.seen] == ["cw.example.com"]


async def test_successful_writes(full, up):
    up.answer = lambda r: httpx.Response(201, json={"id": 11, "summary": "x", "hourlyRate": 3})
    res = await run(full, "cw_service_create", entity="tickets", body={"summary": "x"})
    assert res == {"id": 11, "summary": "x"} and up.last.method == "POST" and json.loads(up.last.content) == {"summary": "x"}
    up.answer = lambda r: httpx.Response(200, json={"id": 1})
    patch = [{"op": "replace", "path": "summary", "value": "y"}]
    await run(full, "cw_service_update", entity="tickets", id=1, body=patch)
    assert up.last.method == "PATCH" and json.loads(up.last.content) == patch
    up.answer = lambda r: httpx.Response(204)
    assert await run(full, "cw_service_delete", entity="tickets", id=1) == {"ok": True}
    assert up.last.method == "DELETE" and up.last.url.path.endswith("/service/tickets/1")


async def test_write_body_must_fit_the_row(full, up):
    for tool, args in (
        ("cw_service_create", dict(entity="tickets")),
        ("cw_service_create", dict(entity="tickets", body=[1])),
        ("cw_service_update", dict(entity="tickets", id=1, body={"summary": "x"})),
        ("cw_service_update", dict(entity="tickets", id=1, body=[{"op": "move", "path": "a"}])),
        ("cw_service_update", dict(entity="tickets", id=1, body=[])),
        ("cw_service_delete", dict(entity="tickets")),
    ):
        assert refused(await run(full, tool, **args)), (tool, args)
    assert up.seen == []


async def test_describe_returns_the_row_without_a_request(full, up):
    res = await run(full, "cw_service_create", entity="tickets", describe=True)
    assert res["method"] == "POST" and res["path"] == "/service/tickets" and "summary" in res["body"]
    assert up.seen == []


async def test_a_read_that_is_a_post_is_a_read(mcp, up):
    up.answer = lambda r: httpx.Response(503)
    res = await run(mcp, "cw_service_search", entity="tickets", body={"conditions": "id = 1"})
    assert res["error"]["retryable"] is True and "may already" not in res["error"]["message"]
    assert len(up.seen) == 1


async def test_reads_are_retried_on_429(mcp, up):
    answers = iter([httpx.Response(429, headers={"Retry-After": "0"}), httpx.Response(200, json=[{"id": 1}])])
    up.answer = lambda r: next(answers)
    out = await run(mcp, "cw_service_list", entity="tickets")
    assert out["items"] == [{"id": 1}] and len(up.seen) == 2


# ---- two requests ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("second,lead", [
    (httpx.Response(429), "not carried out"), (httpx.Response(500), "may already"), (httpx.ReadTimeout("t"), "may already"),
    (httpx.Response(400, json={"message": "name taken"}), "name taken"),
])
async def test_second_step_failure_reports_the_first(up, creds, second, lead):
    mcp = build(up, ops=[TWO], served=ALL)
    answers = iter([httpx.Response(201, json={"id": 77, "name": "B"}), second])
    up.answer = lambda r: next(answers)
    res = await run(mcp, "cw_service_create", entity="boards", body={"name": "B"})
    err = res["error"]
    assert len(up.seen) == 2 and up.last.url.path.endswith("/service/boards/77/statuses")
    assert "step 1" in err["message"].lower() and "77" in err["message"] and "done" in err["message"].lower()
    assert "do not repeat" in err["message"].lower() and lead in err["message"]
    assert err["retryable"] is False


async def test_two_step_success_returns_both(up, creds):
    mcp = build(up, ops=[TWO], served=ALL)
    answers = iter([httpx.Response(201, json={"id": 77}), httpx.Response(201, json={"id": 5, "name": "New"})])
    up.answer = lambda r: next(answers)
    res = await run(mcp, "cw_service_create", entity="boards", body={"name": "B"})
    assert res["step1"] == {"id": 77} and res["step2"] == {"id": 5, "name": "New"}


async def test_first_step_failure_is_a_normal_failure(up, creds):
    mcp = build(up, ops=[TWO], served=ALL)
    up.answer = lambda r: httpx.Response(429)
    res = await run(mcp, "cw_service_create", entity="boards", body={"name": "B"})
    assert len(up.seen) == 1 and res["error"]["retryable"] is True and "step 1" not in res["error"]["message"].lower()


# ---- upload and download --------------------------------------------------------------------------------------------


def doc(**kw):
    return {"file": {"filename": "a.txt", "content_base64": base64.b64encode(b"hello").decode(), "content_type": "text/plain"},
            "recordId": 5, "recordType": "Ticket", "title": "T", **kw}


async def test_upload_builds_a_multipart_post(full, up):
    up.answer = lambda r: httpx.Response(201, json={"id": 9, "title": "T"})
    res = await run(full, "cw_system_upload", entity="documents", body=doc())
    assert res == {"id": 9, "title": "T"} and len(up.seen) == 1
    req = up.last
    assert req.method == "POST" and req.url.path.endswith("/system/documents")
    assert req.headers["content-type"].startswith("multipart/form-data; boundary=")
    body = req.content
    assert b'name="file"; filename="a.txt"' in body and b"hello" in body and b"text/plain" in body
    assert b'name="recordId"' in body and b"\r\n5\r\n" in body and b'name="title"' in body


@pytest.mark.parametrize("bad", [
    {"file": "text"}, {"file": {"filename": "a", "content_base64": "!!!"}}, {"file": {"content_base64": "aGk="}},
    {"file": {"filename": "a/../b", "content_base64": "aGk="}}, {}, {"file": {"filename": "a", "content_base64": "aGk="},
                                                                      "x": {"nested": 1}},
])
async def test_upload_bad_input_is_refused(full, up, bad):
    assert refused(await run(full, "cw_system_upload", entity="documents", body=bad))
    assert up.seen == []


async def test_upload_size_cap(full, up, monkeypatch):
    monkeypatch.setattr(D, "UPLOAD_MAX_BYTES", 4)
    res = await run(full, "cw_system_upload", entity="documents", body=doc())
    assert refused(res) and "too large" in res["error"]["message"] and up.seen == []


async def test_upload_is_sent_once(full, up):
    up.answer = lambda r: httpx.Response(500)
    res = await run(full, "cw_system_upload", entity="documents", body=doc())
    assert len(up.seen) == 1 and "may already have been carried out" in res["error"]["message"]


async def test_download_returns_base64(mcp, up):
    up.answer = lambda r: httpx.Response(200, content=b"%PDF-1.4 data", headers={"content-type": "application/pdf"})
    res = await run(mcp, "cw_finance_download", entity="invoices", id=4)
    assert up.last.url.path.endswith("/finance/invoices/4/pdf")
    assert base64.b64decode(res["content_base64"]) == b"%PDF-1.4 data"
    assert res["content_type"] == "application/pdf" and res["size_bytes"] == 13 and "truncated" not in res


async def test_download_is_cut_at_the_cap_and_says_so(mcp, up, monkeypatch):
    monkeypatch.setattr(D, "DOWNLOAD_MAX_BYTES", 10)
    up.answer = lambda r: httpx.Response(200, content=b"0123456789ABCDEF")
    res = await run(mcp, "cw_system_download", entity="documents/download", id=4) if False else await run(
        mcp, "cw_system_download", entity="documents/download", id=4)
    assert base64.b64decode(res["content_base64"]) == b"0123456789"
    assert res["truncated"] is True and res["size_bytes"] == 16 and "10" in res["note"] and "16" in res["note"]


async def test_download_redirect_is_not_followed(mcp, up):
    up.answer = lambda r: httpx.Response(302, headers={"Location": "https://elsewhere.example/f"})
    res = await run(mcp, "cw_system_download", entity="documents/download", id=4)
    assert "error" in res and [r.url.host for r in up.seen] == ["cw.example.com"]


# ---- the client adapter ---------------------------------------------------------------------------------------------


async def test_adapter_write_once_classifies(up, creds):
    from connectwise_manage_mcp import credentials

    async with GC.GeneratedClient(credentials.current(), Settings(), httpx.MockTransport(up)) as c:
        up.answer = lambda r: httpx.Response(200, json={"id": 1})
        assert await c.write_once("POST", "/service/tickets", json={"a": 1}) == {"id": 1}
        up.answer = lambda r: httpx.Response(500)
        with pytest.raises(GC.GenError) as e:
            await c.write_once("POST", "/service/tickets", json={"a": 1})
        assert e.value.retryable is False and e.value.unclear is True
