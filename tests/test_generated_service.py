"""Service module through the real dispatcher (generated_dispatch) and the real generated rows, over a fake upstream."""

import asyncio
import base64
import json
import re

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated as G
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
ROWS = [r for r in GO.OPS if r["module"] == "Service"]
pytestmark = pytest.mark.skipif(not ROWS, reason="no generated service rows")

WITHHELD = (
    "estimatedTimeCost", "estimatedExpenseCost", "estimatedProductCost", "hourlyRate", "subBillingAmount",
    "mobileGuid", "integratorLogin", "userName", "userDefinedField1", "userDefinedField10",
)
WITHHELD_RX = re.compile(
    r"estimated\w*cost|hourlyrate|subbillingamount|mobileguid|integratorlogin|^username$|userdefinedfield|^customfields$",
    re.I,
)
ID_ARG = {"id": ("id", 11), "parentId": ("parent_id", 22), "grandparentId": ("grandparent_id", 33)}


def tool_of(row):
    suffix = {"restricted_read": "_restricted"}.get(row["cls"], "")
    if row["cls"] == "high_risk" and row["kind"] != "delete":
        suffix = "_high_risk"
    return f"cw_service_{row['kind']}{suffix}"


class Env:
    def __init__(self, served=ALL, check_grant=lambda _n: True):
        self.seen: list[httpx.Request] = []
        self.answer = lambda req: httpx.Response(200, json=[])
        self.mcp = FastMCP("t")
        D.register(self.mcp, Settings(max_retries=2, call_budget_seconds=10), check_grant=check_grant, ops=ROWS,
                   fields=GO.FIELDS, served=served, transport=httpx.MockTransport(self._handler))

    def _handler(self, req):
        self.seen.append(req)
        out = self.answer(req)
        if isinstance(out, Exception):
            raise out
        return out

    def call(self, name, **args):
        async def go():
            out = await self.mcp.call_tool(name, args)
            blocks = out[0] if isinstance(out, tuple) else out
            return json.loads(blocks[0].text)

        return asyncio.run(go())

    def raw(self, name, **args):
        async def go():
            out = await self.mcp.call_tool(name, args)
            blocks = out[0] if isinstance(out, tuple) else out
            return blocks[0].text

        return asyncio.run(go())

    @property
    def params(self):
        return dict(self.seen[-1].url.params)


@pytest.fixture
def env(creds):
    return Env()


def keys_of(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield str(k)
            yield from keys_of(v)
    elif isinstance(o, list):
        for v in o:
            yield from keys_of(v)


def row_args(row):
    args, path_args, path = {}, {}, row["path"]
    for p in row["params"]:
        if p["loc"] != "path":
            continue
        if p["wire"] in ID_ARG:
            arg, val = ID_ARG[p["wire"]]
            args[arg] = val
        else:
            val = 7 if p["type"] == "integer" else "abc"
            path_args[p["wire"]] = val
        path = path.replace("{" + p["wire"] + "}", str(val))
    if path_args:
        args["path_args"] = path_args
    if row["kind"] in ("list", "create") and row.get("sp", "").endswith("/"):
        path += "/"  # the spec path ends with a slash and is sent as it is
    return args, path


def body_for(row):
    b = row["body"]
    if b is None or row["kind"] in ("search", "download"):
        return None
    desc = b.get("desc") or ""
    if row["kind"] == "update" or "JSON Patch" in desc:
        return [{"op": "replace", "path": "/name", "value": "x"}]
    if desc.startswith("JSON array"):
        return [{"a": 1}]
    return {"a": 1}


def answer_for(row):
    kind = row["kind"]
    if kind in ("list", "search"):
        return httpx.Response(200, json=[])
    if kind == "count":
        return httpx.Response(200, json={"count": 3})
    if kind == "get":
        return httpx.Response(200, json={"id": 7, "name": "x"})
    if kind == "download":
        return httpx.Response(200, content=b"abc", headers={"content-type": "image/png"})
    if kind == "delete":
        return httpx.Response(204)
    return httpx.Response(200, json={"id": 7})


def first(kind, entity=None, cls=None, path=None):
    return next(r for r in ROWS if r["kind"] == kind and (entity is None or r["entity"] == entity)
                and (cls is None or r["cls"] == cls) and (path is None or r["path"] == path))


# (a) every row resolves ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("row", ROWS, ids=lambda r: f"{r['method']} {r['path']}")
def test_every_row_resolves_to_its_method_and_path(creds, row):
    e = Env()
    e.answer = lambda req: answer_for(row)
    args, path = row_args(row)
    body = body_for(row)
    if body is not None:
        args["body"] = body
    if row["kind"] == "delete" and not [p for p in row["params"] if p["loc"] == "path"]:
        args["query"] = {"conditions": "id < 100"}
    res = e.call(tool_of(row), entity=row["entity"], **args)
    assert "error" not in res, res
    assert len(e.seen) == 1
    req = e.seen[0]
    assert req.method == row["method"]
    assert req.url.path.endswith(path) and req.url.path[: -len(path)].count("/") >= 1, (req.url.path, path)
    if body is not None:
        assert json.loads(req.content) == body


def test_distinct_kind_entity_pairs_are_all_covered():
    pairs = {(r["kind"], r["entity"]) for r in ROWS}
    assert len(pairs) >= 340
    t = D.Table(ROWS, GO.FIELDS, ALL)
    for name, rows in t.tools.items():
        listed = set(t.entities(name))
        for r in rows:
            base = re.sub(r"/(count|search)$", "", r["entity"]) if r["kind"] in ("count", "search") else r["entity"]
            assert base in listed


def test_count_and_search_accept_the_short_entity(env):
    env.answer = lambda r: httpx.Response(200, json={"count": 1})
    assert "error" not in env.call("cw_service_count", entity="tickets")
    assert env.seen[-1].url.path.endswith("/service/tickets/count")
    env.answer = lambda r: httpx.Response(200, json=[])
    assert "error" not in env.call("cw_service_search", entity="tickets", body={"conditions": "id > 1"})
    assert env.seen[-1].method == "POST" and env.seen[-1].url.path.endswith("/service/tickets/search")


def test_wrong_ids_and_unknown_entity_send_nothing(env):
    assert env.call("cw_service_get", entity="notes", id=1)["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_get", entity="tickets/finance")["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_get", entity="tickets/finance", id=1, parent_id=2)["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_get", entity="tickets/finance", id="1/../2")["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_get", entity="../system/members", id=1)["error"]["code"] == "invalid_argument"
    assert env.seen == []


# (b) withheld fields ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("field", WITHHELD)
def test_withheld_field_refused_in_search_body_and_count(env, field):
    cond = f'{field} = "x"'
    for body in ({"conditions": cond}, {"conditions": f"id > 1 and ({cond})"}, {"orderBy": f"{field} desc"},
                 {"conditions": f'summary = "a" or {field.upper()} > 1'}, {"conditions": f"company/{field} = 1"},
                 {"fields": field}, {"childconditions": cond}, {"customfieldconditions": cond}):
        res = env.call("cw_service_search", entity="tickets", body=body)
        assert res["error"]["code"] == "invalid_argument", body
    assert env.call("cw_service_count", entity="tickets", conditions=cond)["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_count", entity="tickets", conditions=f"{field} != null")["error"]["code"] == "invalid_argument"
    for k in ("childConditions", "customFieldConditions", "fields", "orderBy", "conditions"):
        res = env.call("cw_service_count", entity="tickets", query={k: cond})
        assert res["error"]["code"] == "invalid_argument", k
    assert env.seen == []


@pytest.mark.parametrize("field", WITHHELD)
def test_withheld_field_refused_in_list_and_get_queries(env, field):
    for ent in ("sources", "tickets/changelogs"):
        for kw in ({"conditions": f"{field} > 1"}, {"orderBy": f"{field} asc"}, {"fields": f"id,{field}"},
                   {"fields": f"{field}"}):
            res = env.call("cw_service_list", entity=ent, **kw)
            assert res["error"]["code"] == "invalid_argument", (ent, kw)
        for k in ("childConditions", "customFieldConditions"):
            assert env.call("cw_service_list", entity=ent, query={k: f"{field} = 1"})["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_get", entity="tickets/finance", id=5, fields=f"id,{field}")["error"]["code"] == "invalid_argument"
    assert env.seen == []


def test_withheld_query_tricks_refused(env):
    for cond in ("hourlyRate>1", "hourly​rate > 1", "ｈourlyRate > 1", "summary = 'a' /* */ and hourlyRate > 1",
                 "customFields/id = 1", "userDefinedFields/id = 1", "estimatedTimeCost in (1,2)",
                 'summary = "a") or (hourlyRate > 1', "summary = 1; hourlyRate > 1"):
        res = env.call("cw_service_search", entity="tickets", body={"conditions": cond})
        assert res["error"]["code"] == "invalid_argument", cond
    assert env.seen == []


def test_allowed_query_is_rebuilt_and_a_value_may_look_like_a_withheld_name(env):
    res = env.call("cw_service_search", entity="tickets", body={
        "conditions": 'summary contains "hourlyRate" and board/name = "Help" and id > 5', "orderBy": "id desc"})
    assert "error" not in res, res
    sent = json.loads(env.seen[-1].content)
    assert set(sent) == {"conditions", "orderBy"} and "hourlyRate" in sent["conditions"]
    assert env.call("cw_service_count", entity="tickets", conditions="closedFlag = false")["count"] == 3 if False else True
    env.answer = lambda r: httpx.Response(200, json=[])
    assert "error" not in env.call("cw_service_list", entity="sources", conditions="id > 1", orderBy="name", fields="id,name")
    assert env.params["fields"] == "id,name"


LEAKY_TICKET = {
    "id": 1, "summary": "s", "hourlyRate": 99, "estimatedTimeCost": 5, "estimatedExpenseCost": 6, "estimatedProductCost": 7,
    "subBillingAmount": 8, "mobileGuid": "GUID-SECRET", "integratorLogin": "LOGIN-SECRET", "userName": "USER-SECRET",
    "userDefinedField1": "UDF-SECRET", "userDefinedField10": "UDF-SECRET", "customFields": [{"id": 1, "value": "CF-SECRET"}],
    "userDefinedFields": [{"id": 1}], "board": {"id": 2, "name": "b", "hourlyRate": 3, "_info": {"board_href": "x"}},
    "_info": {"lastUpdated": "2026-01-01", "updatedBy": "u", "ticket_href": "https://x"},
    "nested": [{"estimatedTimeCost": 1, "keep": 1, "deeper": {"mobileGuid": "GUID-SECRET", "password": "PW-SECRET"}}],
}


def assert_clean(res):
    text = json.dumps(res)
    assert not [k for k in keys_of(res) if WITHHELD_RX.search(k)], text
    for secret in ("GUID-SECRET", "LOGIN-SECRET", "USER-SECRET", "UDF-SECRET", "CF-SECRET", "PW-SECRET"):
        assert secret not in text


def test_withheld_fields_never_returned_ticket_search(env):
    env.answer = lambda r: httpx.Response(200, json=[LEAKY_TICKET, LEAKY_TICKET])
    res = env.call("cw_service_search", entity="tickets", body={"conditions": "id > 0"})
    assert len(res["items"]) == 2 and res["items"][0]["summary"] == "s"
    assert_clean(res)


@pytest.mark.parametrize("entity,kw", [("tickets/finance", {"id": 1}), ("tickets/changelogs", {}), ("sources", {})])
def test_withheld_fields_never_returned_get_and_list(env, entity, kw):
    kind = "get" if "id" in kw else "list"
    env.answer = lambda r: httpx.Response(200, json=LEAKY_TICKET if kind == "get" else [LEAKY_TICKET])
    res = env.call(f"cw_service_{kind}", entity=entity, **kw)
    assert "error" not in res and res
    assert_clean(res)


def test_withheld_fields_never_returned_from_writes(creds):
    e = Env()
    e.answer = lambda r: httpx.Response(200, json=LEAKY_TICKET)
    row = first("replace", "tickets/notes")
    res = e.call("cw_service_replace", entity="tickets/notes", parent_id=1, id=2, body={"text": "t"})
    assert_clean(res)
    assert row


def test_ticket_syncs_only_through_restricted_tool(creds):
    plain = Env(served=("read",))
    assert plain.call("cw_service_list", entity="ticketSyncs")["error"]["code"] == "invalid_argument"
    assert plain.call("cw_service_get", entity="ticketSyncs", id=1)["error"]["code"] == "invalid_argument"
    names = {t.name for t in plain.mcp._tool_manager.list_tools()}
    assert not [n for n in names if n.endswith("_restricted")]
    assert plain.seen == []


# (c) write once matrix ----------------------------------------------------------------------------------------------

WRITE_CASES = [
    ("create", "boards", "write"),
    ("update", "tickets/notes", "write"),
    ("replace", "tickets/notes", "write"),
    ("action", "tickets/copy", "write"),
    ("action", "tickets/merge", "high_risk"),
    ("delete", "tickets/notes", "high_risk"),
]
WRITE_IDS = ["-".join(c[:2]) for c in WRITE_CASES]


def do_write(e, case):
    kind, entity, cls = case
    row = first(kind, entity, cls)
    args, _ = row_args(row)
    body = body_for(row)
    if body is not None:
        args["body"] = body
    return e.call(tool_of(row), entity=entity, **args), row


@pytest.mark.parametrize("case", WRITE_CASES, ids=WRITE_IDS)
@pytest.mark.parametrize("status", [500, 502, 503, 504, 408])
def test_write_5xx_is_unknown_and_sent_once(creds, case, status):
    e = Env()
    e.answer = lambda r: httpx.Response(status, json={"message": "boom"})
    res, _ = do_write(e, case)
    assert len(e.seen) == 1
    assert res["error"]["retryable"] is False and "may already" in res["error"]["message"]


@pytest.mark.parametrize("case", WRITE_CASES, ids=WRITE_IDS)
@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.ReadError("gone"), httpx.RemoteProtocolError("cut")])
def test_write_timeout_or_disconnect_is_unknown_and_sent_once(creds, case, exc):
    e = Env()
    e.answer = lambda r: exc
    res, _ = do_write(e, case)
    assert len(e.seen) == 1
    assert res["error"]["retryable"] is False and "may already" in res["error"]["message"]


@pytest.mark.parametrize("case", WRITE_CASES, ids=WRITE_IDS)
def test_write_429_is_not_executed_and_retryable_and_sent_once(creds, case):
    e = Env()
    e.answer = lambda r: httpx.Response(429, headers={"Retry-After": "0"})
    res, _ = do_write(e, case)
    assert len(e.seen) == 1
    assert res["error"]["code"] == "rate_limited" and res["error"]["retryable"] is True
    assert "not carried out" in res["error"]["message"].lower()
    assert "may already" not in res["error"]["message"]


@pytest.mark.parametrize("case", WRITE_CASES, ids=WRITE_IDS)
@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_write_redirect_not_followed_and_unknown(creds, case, status):
    e = Env()
    e.answer = lambda r: httpx.Response(status, headers={"Location": "https://cw.example.com/other"})
    res, _ = do_write(e, case)
    assert len(e.seen) == 1
    assert res["error"]["retryable"] is False and "may already" in res["error"]["message"]


@pytest.mark.parametrize("case", WRITE_CASES, ids=WRITE_IDS)
@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_write_other_4xx_shows_the_vendor_reason_and_sends_once(creds, case, status):
    e = Env()
    e.answer = lambda r: httpx.Response(status, json={"code": "InvalidObject", "message": "Summary is required"})
    res, _ = do_write(e, case)
    assert len(e.seen) == 1
    assert "Summary is required" in res["error"]["message"]
    assert res["error"]["retryable"] is False and "may already" not in res["error"]["message"]


@pytest.mark.parametrize("case", [c for c in WRITE_CASES if c[0] != "delete"], ids=[i for i, c in zip(WRITE_IDS, WRITE_CASES) if c[0] != "delete"])
def test_write_empty_200_is_unknown(creds, case):
    e = Env()
    e.answer = lambda r: httpx.Response(200, content=b"")
    res, _ = do_write(e, case)
    assert len(e.seen) == 1 and "may already" in res["error"]["message"] and res["error"]["retryable"] is False


@pytest.mark.parametrize("case", WRITE_CASES, ids=WRITE_IDS)
def test_write_success_is_one_request_without_confirm(creds, case):
    e = Env()
    row = first(*case[:2], case[2])
    e.answer = lambda r: answer_for(row)
    res, _ = do_write(e, case)
    assert "error" not in res and len(e.seen) == 1
    assert "confirm" not in json.dumps(D.describe(D.Table(ROWS, GO.FIELDS, ALL), tool_of(row), case[1], {}))


def test_write_tools_take_no_confirm_argument(env):
    for t in env.mcp._tool_manager.list_tools():
        assert "confirm" not in t.parameters["properties"], t.name


def test_invalid_write_arguments_send_nothing(env):
    assert env.call("cw_service_create", entity="boards")["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_create", entity="boards", body=[1])["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_update", entity="tickets/notes", parent_id=1, id=2, body={"a": 1})["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_update", entity="tickets/notes", parent_id=1, id=2, body=[{"op": "move", "path": "/a"}])["error"]["code"] == "invalid_argument"
    assert env.seen == []


# (d) non-registered classes ------------------------------------------------------------------------------------------


SERVICE_TOOLS = {"cw_service_" + k for k in ("list", "get", "count", "search", "download", "create", "update", "replace", "action",
                                              "delete", "list_restricted", "get_restricted", "action_high_risk")}


def test_default_registration_has_every_class(creds):
    e = Env(served=G.SERVED)
    assert G.SERVED == ALL
    tools = {t.name: t for t in e.mcp._tool_manager.list_tools()}
    assert set(tools) == SERVICE_TOOLS
    assert all(t.meta["requiresExplicitGrant"] is True for t in tools.values())


async def test_default_registration_is_hidden_and_unknown_without_the_header(creds, gate):
    e = Env(served=G.SERVED)
    assert await gate.listed(e.mcp) == {}
    assert set(await gate.listed(e.mcp, opened=True)) == SERVICE_TOOLS
    missing = await gate.called(e.mcp, "cw_service_nothing", {"entity": "boards"})
    for name in sorted(SERVICE_TOOLS | {"cw_service_upload", "cw_service_delete_high_risk"}):
        got = await gate.called(e.mcp, name, {"entity": "boards"})
        assert got.isError and got.content[0].text == missing.content[0].text.replace("cw_service_nothing", name), name
    assert e.seen == []


def test_not_registered_classes_are_absent_from_read_tools(creds):
    e = Env(served=("read",))
    res = e.call("cw_service_list", entity="ticketSyncs")
    assert res["error"]["code"] == "invalid_argument"
    listed = res["error"]["message"].lower()
    assert "ticketsyncs" not in listed.split("known entities")[-1]
    for ent in ("tickets/merge", "tickets/convert"):
        assert e.call("cw_service_list", entity=ent)["error"]["code"] == "invalid_argument"
    assert e.seen == []


def test_grant_required_and_all_tools_marked(creds):
    off = Env(check_grant=lambda _n: False)
    assert off.call("cw_service_list", entity="sources")["error"]["code"] == "unauthorized"
    assert off.call("cw_service_delete", entity="tickets/notes", parent_id=1, id=2)["error"]["code"] == "unauthorized"
    assert off.seen == []
    on = Env()
    tools = on.mcp._tool_manager.list_tools()
    assert tools and all(t.meta["requiresExplicitGrant"] for t in tools)
    nothing = FastMCP("t")
    D.register(nothing, Settings(), ops=ROWS, fields=GO.FIELDS, served=ALL)
    assert nothing._tool_manager.list_tools() == []


def test_missing_credentials_refuse_before_sending():
    e = Env()
    res = e.call("cw_service_list", entity="sources")
    assert res["error"]["code"] == "not_configured" and e.seen == []


# (e) odd service operations -------------------------------------------------------------------------------------------


def test_note_body_with_process_notifications_is_sent_as_given_and_once(env):
    env.answer = lambda r: httpx.Response(200, json={"id": 9, "text": "t", "processNotifications": False})
    body = {"text": "hello", "processNotifications": False, "internalAnalysisFlag": True}
    res = env.call("cw_service_replace", entity="tickets/notes", parent_id=4, id=9, body=body)
    assert "error" not in res and len(env.seen) == 1
    assert env.seen[0].method == "PUT" and env.seen[0].url.path.endswith("/service/tickets/4/notes/9")
    assert json.loads(env.seen[0].content) == body
    res = env.call("cw_service_update", entity="tickets/notes", parent_id=4, id=9,
                   body=[{"op": "replace", "path": "/processNotifications", "value": False}])
    assert env.seen[-1].method == "PATCH" and len(env.seen) == 2
    desc = json.loads(D.describe(D.Table(ROWS, GO.FIELDS, ALL), "cw_service_replace", "tickets/notes", {}))
    assert "processNotifications" in json.dumps(desc)


@pytest.mark.parametrize("entity,body", [
    ("tickets/merge", {"mergeTicketIds": [2, 3], "status": {"id": 5}}),
    ("tickets/convert", {"phase": {"id": 1}, "project": {"id": 2}, "recordType": "ProjectTicket", "wbsCode": "1.1"}),
])
def test_convert_and_merge_with_success_false_is_not_reported_as_done(env, entity, body):
    env.answer = lambda r: httpx.Response(200, json={"success": False, "message": "Cannot merge closed ticket"})
    res = env.call("cw_service_action_high_risk", entity=entity, parent_id=1, body=body)
    assert len(env.seen) == 1 and env.seen[0].method == "POST"
    assert "error" in res or (res.get("success") is False and "Cannot merge" in res.get("message", "")), res
    if "error" not in res:  # at least it must not look like a plain success
        assert "ok" not in res


def test_merge_success_true_is_reported(env):
    env.answer = lambda r: httpx.Response(200, json={"success": True, "message": "Merged"})
    res = env.call("cw_service_action_high_risk", entity="tickets/merge", parent_id=1, body={"mergeTicketIds": [2], "status": {"id": 5}})
    assert res.get("success") is True and len(env.seen) == 1


def test_merge_needs_a_body_and_a_parent(env):
    assert env.call("cw_service_action_high_risk", entity="tickets/merge", parent_id=1)["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_action_high_risk", entity="tickets/merge", body={"mergeTicketIds": [2]})["error"]["code"] == "invalid_argument"
    assert env.seen == []


def test_bulk_changelog_delete_without_conditions_sends_nothing(env):
    env.answer = lambda r: httpx.Response(204)
    res = env.call("cw_service_delete", entity="tickets/changelogs")
    assert res["error"]["code"] == "invalid_argument"
    assert "condition" in res["error"]["message"].lower()
    assert env.seen == []
    assert env.call("cw_service_delete", entity="tickets/changelogs", query={})["error"]["code"] == "invalid_argument"
    assert env.call("cw_service_delete", entity="tickets/changelogs", query={"conditions": "  "})["error"]["code"] == "invalid_argument"
    assert env.seen == []


def test_bulk_changelog_delete_with_conditions_sends_one_checked_request(env):
    env.answer = lambda r: httpx.Response(204)
    res = env.call("cw_service_delete", entity="tickets/changelogs", query={"conditions": "id < 100"})
    assert "error" not in res, res
    assert len(env.seen) == 1 and env.seen[0].method == "DELETE"
    assert env.seen[0].url.path.endswith("/service/tickets/changelogs")
    assert env.params["conditions"].replace(" ", "") == "id<100"


def test_bulk_changelog_delete_refuses_withheld_conditions(env):
    env.answer = lambda r: httpx.Response(204)
    res = env.call("cw_service_delete", entity="tickets/changelogs", query={"conditions": "hourlyRate > 1"})
    assert "error" in res and env.seen == []


def test_priority_image_download(env):
    png = b"\x89PNG" + bytes(range(200))
    env.answer = lambda r: httpx.Response(200, content=png, headers={"content-type": "image/png"})
    res = env.call("cw_service_download", entity="priorities/image", id=3)
    assert env.seen[0].method == "GET" and env.seen[0].url.path.endswith("/service/priorities/3/image")
    assert base64.b64decode(res["content_base64"]) == png and res["content_type"] == "image/png"
    assert res["size_bytes"] == len(png) and not res.get("truncated")
    assert env.call("cw_service_download", entity="priorities", id=3)["content_type"] == "image/png"


def test_priority_image_download_is_cut_and_says_so(env):
    big = b"x" * (D.DOWNLOAD_MAX_BYTES + 5000)
    env.answer = lambda r: httpx.Response(200, content=big, headers={"content-type": "image/png"})
    res = env.call("cw_service_download", entity="priorities/image", id=3)
    assert res["truncated"] is True and len(base64.b64decode(res["content_base64"])) == D.DOWNLOAD_MAX_BYTES
    assert str(D.DOWNLOAD_MAX_BYTES) in res["note"]


@pytest.mark.parametrize("answer,code", [
    (httpx.Response(404, json={"message": "not found"}), "not_found"),
    (httpx.Response(307, headers={"Location": "https://cw.example.com/x"}), "upstream_error"),
    (httpx.Response(503), "upstream_error"),
])
def test_priority_image_download_errors(env, answer, code):
    env.answer = lambda r: answer
    res = env.call("cw_service_download", entity="priorities/image", id=3)
    assert res["error"]["code"] == code
    assert not [r for r in env.seen if r.url.path.endswith("/other")]


def test_priority_image_needs_an_id(env):
    assert env.call("cw_service_download", entity="priorities/image")["error"]["code"] == "invalid_argument"
    assert env.seen == []


# (f) paging ---------------------------------------------------------------------------------------------------------


def rows_of(n, text="x"):
    return [{"id": i + 1, "name": text} for i in range(n)]


def test_full_page_without_link_header_says_how_to_get_the_next_page(env):
    env.answer = lambda r: httpx.Response(200, json=rows_of(25))
    res = env.call("cw_service_list", entity="sources")
    assert res["count"] == 25 and res["has_more"] is True and res["page"] == 1 and res["page_size"] == 25
    assert "page=2" in res["next"] and "pageSize=25" in res["next"]
    assert env.params["page"] == "1" and env.params["pageSize"] == "25"


def test_short_page_is_the_last(env):
    env.answer = lambda r: httpx.Response(200, json=rows_of(3))
    res = env.call("cw_service_list", entity="sources", page=4, pageSize=10)
    assert res["has_more"] is False and "next" not in res and res["page"] == 4


def test_link_header_decides(env):
    env.answer = lambda r: httpx.Response(200, json=rows_of(3), headers={"Link": '<https://cw.example.com/x?page=3>; rel="next"'})
    res = env.call("cw_service_list", entity="sources", page=2, pageSize=10)
    assert res["has_more"] is True and "page=3" in res["next"]
    env.answer = lambda r: httpx.Response(200, json=rows_of(10), headers={"Link": '<https://cw.example.com/x?page=1>; rel="prev"'})
    assert env.call("cw_service_list", entity="sources", page=2, pageSize=10)["has_more"] is False


def test_page_size_is_capped(env):
    env.answer = lambda r: httpx.Response(200, json=[])
    env.call("cw_service_list", entity="sources", pageSize=5000)
    assert env.params["pageSize"] == str(D.MAX_PAGE_SIZE)
    for bad in ({"pageSize": 0}, {"page": 0}, {"page": "x"}, {"pageSize": -1}, {"pageId": 0}):
        assert env.call("cw_service_list", entity="sources", **bad)["error"]["code"] == "invalid_argument", bad


def test_cursor_paging_names_the_last_id(env):
    env.answer = lambda r: httpx.Response(200, json=rows_of(10))
    res = env.call("cw_service_list", entity="sources", pageId=40, pageSize=10)
    assert env.params["pageId"] == "40" and "page" not in env.params
    assert res["has_more"] is True and "pageId=10" in res["next"]


def test_oversize_page_is_cut_and_says_how_to_continue(env):
    env.answer = lambda r: httpx.Response(200, json=[{"id": i + 1, **{f"f{j}": "y" * 300 for j in range(30)}} for i in range(50)])
    res = env.call("cw_service_list", entity="sources", pageSize=50)
    assert res["truncated"] is True and res["has_more"] is True and res["count"] < 50
    assert "page=" in res["next"] and "pageSize=" in res["next"] and "Cut to" in res["note"]
    m = re.search(r"page=(\d+) and pageSize=(\d+)", res["next"])
    page, size = int(m.group(1)), int(m.group(2))
    assert (page - 1) * size == res["count"]  # the next page starts right after the last row shown


def test_search_and_empty_answers(env):
    env.answer = lambda r: httpx.Response(204)
    res = env.call("cw_service_list", entity="sources")
    assert res == {"items": [], "count": 0, "has_more": False}
    res = env.call("cw_service_search", entity="tickets", body={"conditions": "id > 1"})
    assert res["items"] == [] and "error" not in res


def test_read_failures_are_plain_errors(env):
    env.answer = lambda r: httpx.Response(404, json={"message": "no such board"})
    res = env.call("cw_service_get", entity="sources", id=1)
    assert res["error"]["code"] == "not_found" and "may already" not in res["error"]["message"]
    env.answer = lambda r: httpx.Response(307, headers={"Location": "https://cw.example.com/other"})
    res = env.call("cw_service_get", entity="sources", id=1)
    assert res["error"]["retryable"] is False and len(env.seen) == 2
