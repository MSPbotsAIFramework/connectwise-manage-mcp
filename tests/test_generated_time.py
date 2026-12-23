"""The time module through the real dispatcher: rows, withheld rates and amounts, write-once, paging (mock upstream only)."""

MODULE = "time"
PAGED_ENTITY = "accruals"
BAD = [
    "hourlyCost", "hourlyRate", "overageRate", "hourlyCostDecimal", "agreementAmount", "agreementAdjustment", "adjustment",
    "extendedInvoiceAmount", "billableAmount", "nonBillableAmt", "agreementAmountCovered", "agreementAdjustmentFirm",
    "agreementAdjustmentTotal", "invoiceAdjustmentFirm", "invoiceAdjustmentTotal", "rate", "costMultiplier", "customFields",
]
TARGETS = [
    ("cw_time_list", "changelogs", {}, "conditions"), ("cw_time_list", "changelogs", {}, "orderBy"), ("cw_time_list", "changelogs", {}, "fields"),
    ("cw_time_list", "workRoles/locations", {"parent_id": 7}, "conditions"), ("cw_time_list", "workRoles/locations", {"parent_id": 7}, "orderBy"),
    ("cw_time_list", "workRoles/locations", {"parent_id": 7}, "fields"),
    ("cw_time_list", "workTypes/info", {}, "fields"), ("cw_time_list", "sheets", {}, "conditions"),
    ("cw_time_get", "workRoles", {"id": 8}, "fields"), ("cw_time_get", "workRoles/locations", {"id": 8, "parent_id": 7}, "fields"),
    ("cw_time_get", "workTypes", {"id": 8}, "fields"), ("cw_time_get", "workRoles/info", {"id": 8}, "fields"),
    ("cw_time_count", "entries", {}, "conditions"), ("cw_time_count", "workRoles", {}, "conditions"),
    ("cw_time_count", "workTypes", {}, "conditions"), ("cw_time_count", "workRoles/locations", {"parent_id": 7}, "conditions"),
    ("cw_time_count", "workTypes/info", {}, "conditions"),
]
CHANGELOG_BAD = [n for n in BAD if n not in ("rate", "costMultiplier", "hourlyRate") or n == "hourlyRate"]
RESPONSES = [
    ("changelogs", "cw_time_list", "changelogs", {}, {}, ["hourlyCost", "hourlyCostDecimal", "hourlyRate", "billableAmount", "nonBillableAmt",
     "agreementAmountCovered", "agreementAdjustmentFirm", "agreementAdjustmentTotal", "invoiceAdjustmentFirm", "invoiceAdjustmentTotal",
     "customFields"], ["billableHours", "hoursActual", "notes"]),
    ("workRole", "cw_time_get", "workRoles", {"id": 8}, {}, ["hourlyRate", "customFields"], ["name", "inactiveFlag"]),
    ("workRoleLocation", "cw_time_get", "workRoles/locations", {"id": 8, "parent_id": 7}, {}, ["hourlyRate"], ["location"]),
    ("workRoleLocations", "cw_time_list", "workRoles/locations", {"parent_id": 7}, {}, ["hourlyRate"], ["location"]),
    ("workType", "cw_time_get", "workTypes", {"id": 8}, {}, ["rate", "costMultiplier", "hourlyRate"], ["name", "billTime"]),
    ("sheet", "cw_time_get", "sheets", {"id": 8}, {}, ["customFields"], ["status", "hours"]),
]
ABSENT = [
    ("list", "entries", {}), ("get", "entries", {"id": 1}), ("create", "entries", {}), ("update", "entries", {"id": 1}),
    ("delete", "entries", {"id": 1}), ("action", "entries", {"id": 1}), ("list", "workRoles", {}), ("list", "workTypes", {}),
    ("get", "tickets", {"id": 1}), ("action", "sheets", {"id": 1}), ("create", "sheets", {}), ("update", "sheets", {"id": 1}),
]

import asyncio
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
pytestmark = [pytest.mark.skipif(not GO.OPS, reason="no generated rows"), pytest.mark.usefixtures("creds")]

ROWS = [r for r in GO.OPS if r["module"].lower() == MODULE]
READ_ROWS = [r for r in ROWS if r["kind"] in D.READ_KINDS]
WRITE_ROWS = [r for r in ROWS if r["kind"] in D.WRITE_KINDS]
IDS = {"parent_id": 7, "id": 8}
WIRE = {"{parentId}": "7", "{id}": "8", "{memberRecId}": "9"}


def rid(row):
    return f"{D.tool_name(row)}:{row['entity']}:{row['method']}"


class Rig:
    """The real dispatcher registered on a FastMCP, talking to a mock upstream."""

    def __init__(self, served=ALL):
        self.seen = []
        self.respond = None
        self.mcp = FastMCP("t")
        D.register(self.mcp, Settings(max_retries=2, call_budget_seconds=10), check_grant=lambda _n: True, served=served,
                   transport=httpx.MockTransport(self._handle))
        self.names = {t.name for t in self.mcp._tool_manager.list_tools()}

    def _handle(self, request):
        self.seen.append(request)
        out = self.respond(request) if callable(self.respond) else self.respond
        if isinstance(out, Exception):
            raise out
        return out

    def call(self, name, **args):
        async def go():
            out = await self.mcp.call_tool(name, args)
            blocks = out[0] if isinstance(out, tuple) else out
            return json.loads(blocks[0].text)

        return asyncio.run(go())

    def reset(self, respond=None):
        self.seen.clear()
        self.respond = respond if respond is not None else httpx.Response(200, json=[])


@pytest.fixture(scope="module")
def _rig():
    return Rig()


@pytest.fixture
def rig(_rig, creds):
    _rig.reset()
    return _rig


def row_args(row):
    ids, others = D._row_ids(row)
    a = {k: v for k, v in IDS.items() if k in ids}
    if others:
        a["path_args"] = {k: 9 for k in others}
    return a


def expected_path(row):
    p = row["path"]
    for k, v in WIRE.items():
        p = p.replace(k, v)
    if row["kind"] in ("list", "create") and row.get("sp", "").endswith("/"):
        p += "/"  # the spec path ends with a slash and is sent as it is
    return p


def body_for(row):
    if row["body"] is None:
        return None
    return {"patch": [{"op": "replace", "path": "name", "value": "x"}], "array": [{"name": "x"}]}.get(D._body_shape(row), {"name": "x"})


def write_args(row):
    a = row_args(row)
    b = body_for(row)
    if b is not None:
        a["body"] = b
    if row["kind"] == "delete" and "id" not in D._row_ids(row)[0]:
        a["query"] = {"conditions": "id < 100"}  # a delete that names no record needs a filter
    return a


def all_keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from all_keys(v)
    elif isinstance(o, list):
        for v in o:
            yield from all_keys(v)


def err(res):
    assert "error" in res, res
    return res["error"]


# ---- (a) every (kind, entity) resolves to its row ------------------------------------------------------------------


@pytest.mark.parametrize("row", READ_ROWS, ids=rid)
def test_read_row_resolves(rig, row):
    rig.reset(httpx.Response(200, json=[] if row["kind"] == "list" else {"id": 8, "count": 3}))
    res = rig.call(D.tool_name(row), entity=row["entity"], **row_args(row))
    assert "error" not in res, res
    assert len(rig.seen) == 1
    req = rig.seen[0]
    assert req.method == row["method"] and req.url.path.endswith(expected_path(row)), (req.url.path, row["path"])


@pytest.mark.parametrize("row", [r for r in READ_ROWS if r["kind"] == "count"], ids=rid)
def test_count_entity_without_suffix(rig, row):
    rig.reset(httpx.Response(200, json={"count": 3}))
    res = rig.call(D.tool_name(row), entity=row["entity"][: -len("/count")], **row_args(row))
    assert "error" not in res, res
    assert rig.seen[0].url.path.endswith(expected_path(row))


@pytest.mark.parametrize("row", WRITE_ROWS, ids=rid)
def test_write_row_resolves(rig, row):
    rig.reset(httpx.Response(204) if row["kind"] == "delete" else httpx.Response(200, json={"id": 8, "name": "x"}))
    res = rig.call(D.tool_name(row), entity=row["entity"], **write_args(row))
    assert "error" not in res, res
    assert len(rig.seen) == 1
    req = rig.seen[0]
    assert req.method == row["method"] and req.url.path.endswith(expected_path(row)), (req.url.path, row["path"])
    if row["body"] is not None:
        assert json.loads(req.content) == body_for(row)


def test_kind_and_tool_names_match_rows():
    for r in ROWS:
        assert D.tool_name(r) == f"cw_{MODULE}_{r['kind']}" and r["cls"] != "restricted_read"
    assert {"read", "write", "high_risk"} >= {r["cls"] for r in ROWS}


def test_wrong_ids_for_entity_refused(rig):
    row = next(r for r in READ_ROWS if r["kind"] == "get" and not D._row_ids(r)[1] and D._row_ids(r)[0] == {"id"})
    tool = D.tool_name(row)
    for bad in ({}, {"id": 8, "parent_id": 7}, {"parent_id": 7}, {"id": "abc"}, {"id": 0}, {"id": -1}, {"id": "8/../9"}, {"id": True}):
        res = rig.call(tool, entity=row["entity"], **bad)
        assert err(res)["code"] == "invalid_argument", bad
    assert rig.seen == []


def test_unknown_entity_refused(rig):
    for e in ("nope", "tickets", "../system/members", "entries/../x", "a b", "", "%2e%2e"):
        res = rig.call(f"cw_{MODULE}_list", entity=e)
        assert err(res)["code"] == "invalid_argument", e
    assert rig.seen == []


# ---- (b) withheld fields -------------------------------------------------------------------------------------------


def target_id(t):
    return f"{t[0]}:{t[1]}:{t[3]}"


def build_cases(targets, bad):
    out = []
    for tool, entity, ids, arg in targets:
        for name in bad:
            out.append((tool, entity, ids, arg, name))
    return out


def _attack_values(arg, name):
    if arg == "conditions":
        return [f"{name} > 1", f"{name.upper()} > 1", f"id > 1 and {name} = 2", f"({name} = 1)", f"id = 1 or {name} like \"a%\""]
    if arg == "orderBy":
        return [name, f"{name} desc", f"id, {name} asc"]
    return [name, f"id,{name}", f" {name.upper()} "]


def _run_attack(rig, tool, entity, ids, arg, name):
    for value in _attack_values(arg, name):
        res = rig.call(tool, entity=entity, **ids, **{arg: value})
        e = err(res)
        assert e["code"] == "invalid_argument" and not e["retryable"], (value, res)
    assert rig.seen == [], "a refused query must send nothing"


def _positive(rig, tool, entity, ids, arg):
    good = {"conditions": "id > 1", "orderBy": "id desc", "fields": "id"}[arg]
    rig.reset(httpx.Response(200, json={"count": 1}))
    res = rig.call(tool, entity=entity, **ids, **{arg: good})
    assert "error" not in res, res
    assert dict(rig.seen[0].url.params)[arg] == good


@pytest.mark.parametrize("case", build_cases(TARGETS, BAD), ids=lambda c: f"{c[0]}:{c[1]}:{c[3]}:{c[4]}")
def test_withheld_field_refused_in_query(rig, case):
    tool, entity, ids, arg, name = case
    _run_attack(rig, tool, entity, ids, arg, name)


@pytest.mark.parametrize("target", TARGETS, ids=target_id)
def test_clean_query_still_works(rig, target):
    tool, entity, ids, arg = target
    _positive(rig, tool, entity, ids, arg)


@pytest.mark.parametrize("name", BAD)
def test_withheld_field_not_in_allow_list(name):
    for t in {r["rs"] for r in READ_ROWS if r.get("rs")}:
        names = {n.lower() for n in (GO.FIELDS.get(t) or "").split()}
        assert name.lower() not in names and not any(n.split("/")[-1] == name.lower() for n in names), (t, name)


def test_query_parts_that_hide_fields_are_refused(rig):
    tool = f"cw_{MODULE}_list"
    entity = next(r["entity"] for r in READ_ROWS if r["kind"] == "list" and not D._row_ids(r)[0] and GO.FIELDS.get(r["rs"]))
    for kw in ({"query": {"customFieldConditions": "a"}}, {"query": {"childConditions": "a"}}, {"query": {"conditions": "id > 1"}},
               {"conditions": "customFields/id = 1"}, {"fields": "customFields"}, {"conditions": "id > 1 /* x */"}, {"fields": "id,*"}):
        assert err(rig.call(tool, entity=entity, **kw))["code"] == "invalid_argument", kw
    assert rig.seen == []
    # arguments the tool does not declare are never forwarded upstream
    rig.reset()
    try:
        rig.call(tool, entity=entity, childConditions="x", customFieldConditions="y")
    except Exception:
        pass
    for r in rig.seen:
        assert not {"childConditions", "customFieldConditions"} & set(r.url.params)


def _upstream(rig, payload, **kw):
    rig.reset(httpx.Response(200, json=payload, **kw))


@pytest.mark.parametrize("case", RESPONSES, ids=lambda c: c[0])
def test_withheld_keys_never_returned(rig, case):
    _, tool, entity, ids, extra, bad, good = case
    record = {"id": 8, **dict.fromkeys(good, 1), **dict.fromkeys(bad, 123.45)}
    record["nested"] = {"id": 1, **dict.fromkeys(bad, 5)}
    record["rows"] = [dict.fromkeys(bad, 5)]
    for shape in ("one", "list"):
        _upstream(rig, [record] if shape == "list" else record)
        res = rig.call(tool, entity=entity, **ids, **extra)
        assert "error" not in res, res
        keys = set(all_keys(res))
        assert not keys & set(bad), keys & set(bad)
        for g in good:
            assert g in keys, (shape, g)


def test_slim_does_not_hide_ids_and_hours(rig):
    _upstream(rig, {"id": 8, "name": "n"})
    row = next(r for r in READ_ROWS if r["kind"] == "get" and D._row_ids(r)[0] == {"id"} and not D._row_ids(r)[1])
    res = rig.call(D.tool_name(row), entity=row["entity"], id=8)
    assert res == {"id": 8, "name": "n"}


# ---- (c) a change is sent once -------------------------------------------------------------------------------------

UNCLEAR = "may already have been carried out"


def _scenarios():
    return [
        ("429", httpx.Response(429, headers={"Retry-After": "1"}, json={"message": "slow down"}), "rate_limited", True),
        ("500", httpx.Response(500, json={"message": "boom"}), "upstream_error", False),
        ("502", httpx.Response(502, text="bad gateway"), "upstream_error", False),
        ("503", httpx.Response(503, text="x"), "upstream_error", False),
        ("504", httpx.Response(504, text=""), "upstream_error", False),
        ("408", httpx.Response(408, text=""), "upstream_error", False),
        ("timeout", httpx.ReadTimeout("t"), "upstream_error", False),
        ("write_timeout", httpx.WriteTimeout("t"), "upstream_error", False),
        ("dropped", httpx.RemoteProtocolError("closed"), "upstream_error", False),
        ("301", httpx.Response(301, headers={"Location": "https://elsewhere.example/x"}), "upstream_error", False),
        ("302", httpx.Response(302, headers={"Location": "https://elsewhere.example/x"}), "upstream_error", False),
        ("307", httpx.Response(307, headers={"Location": "https://elsewhere.example/x"}), "upstream_error", False),
        ("308", httpx.Response(308, headers={"Location": "https://elsewhere.example/x"}), "upstream_error", False),
        ("empty200", httpx.Response(200, content=b""), "upstream_error", False),
        ("null200", httpx.Response(200, content=b"null"), "upstream_error", False),
        ("notjson200", httpx.Response(200, content=b"<html>"), "upstream_error", False),
    ]


SCENARIOS = _scenarios()


def _assert_scenario(rig, name, code, retryable, res):
    e = err(res)
    assert len(rig.seen) == 1, f"{name}: sent {len(rig.seen)} requests"
    assert not any(r.url.host == "elsewhere.example" for r in rig.seen)
    assert e["code"] == code and e["retryable"] is retryable, (name, e)
    if name == "429":
        assert "not carried out" in e["message"].lower() and "nothing was changed" in e["message"].lower()
    else:
        assert UNCLEAR in e["message"] and "Check in ConnectWise" in e["message"], (name, e)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s[0])
@pytest.mark.parametrize("row", WRITE_ROWS, ids=rid)
def test_write_sent_once(rig, row, scenario):
    name, response, code, retryable = scenario
    rig.reset(response)
    res = rig.call(D.tool_name(row), entity=row["entity"], **write_args(row))
    _assert_scenario(rig, name, code, retryable, res)


CLIENT_ERRORS = [(400, "InvalidObject", "Name is required"), (401, "Unauthorized", "bad key"), (403, "Forbidden", "no permission"),
                 (404, "NotFound", "no such record"), (409, "Conflict", "already exists"), (422, "Unprocessable", "bad value")]


@pytest.mark.parametrize("status,code,message", CLIENT_ERRORS)
@pytest.mark.parametrize("row", WRITE_ROWS, ids=rid)
def test_write_other_4xx_gives_vendor_reason(rig, row, status, code, message):
    rig.reset(httpx.Response(status, json={"code": code, "message": message}))
    res = rig.call(D.tool_name(row), entity=row["entity"], **write_args(row))
    e = err(res)
    assert len(rig.seen) == 1
    assert e["retryable"] is False and message in e["message"], e
    assert UNCLEAR not in e["message"]


def test_write_redirect_target_never_requested(rig):
    row = WRITE_ROWS[0]
    rig.reset(lambda r: httpx.Response(302, headers={"Location": "https://elsewhere.example/x"}) if r.url.host != "elsewhere.example"
              else httpx.Response(200, json={"id": 1}))
    res = rig.call(D.tool_name(row), entity=row["entity"], **write_args(row))
    assert len(rig.seen) == 1 and err(res)["retryable"] is False


def test_write_no_credentials_leak_in_errors(rig):
    row = WRITE_ROWS[0]
    rig.reset(httpx.Response(400, json={"message": "bad YOUR_PRIVATE_KEY and YOUR_PUBLIC_KEY"}))
    res = rig.call(D.tool_name(row), entity=row["entity"], **write_args(row))
    text = json.dumps(res)
    assert "YOUR_PRIVATE_KEY" not in text and "YOUR_PUBLIC_KEY" not in text


@pytest.mark.parametrize("row", WRITE_ROWS, ids=rid)
def test_write_refusals_send_nothing(rig, row):
    tool = D.tool_name(row)
    ids, _ = D._row_ids(row)
    if "id" in ids:
        a = write_args(row)
        a["id"] = "abc"
        assert err(rig.call(tool, entity=row["entity"], **a))["code"] == "invalid_argument"
    if row["body"] is None:
        a = write_args(row)
        a["body"] = {"x": 1}
        assert err(rig.call(tool, entity=row["entity"], **a))["code"] == "invalid_argument"
    elif row["body"].get("req"):
        a = write_args(row)
        a.pop("body")
        assert err(rig.call(tool, entity=row["entity"], **a))["code"] == "invalid_argument"
    assert rig.seen == []


def test_patch_body_must_be_json_patch(rig):
    row = next(r for r in WRITE_ROWS if r["kind"] == "update")
    for body in ({"name": "x"}, [], [{"op": "move", "path": "/a"}], [{"op": "replace"}], [{"op": "replace", "path": "", "value": 1}], "x"):
        a = row_args(row)
        res = rig.call(D.tool_name(row), entity=row["entity"], body=body, **a)
        assert err(res)["code"] == "invalid_argument", body
    assert rig.seen == []


def test_write_success_echo_is_slimmed(rig):
    row = next(r for r in WRITE_ROWS if r["kind"] == "create")
    rig.reset(httpx.Response(201, json={"id": 5, "name": "n", "customFields": [{"id": 1, "value": "s"}], "hourlyRate": 5}))
    res = rig.call(D.tool_name(row), entity=row["entity"], **write_args(row))
    assert res["id"] == 5 and "customFields" not in res and "hourlyRate" not in res


# ---- (d) classes and kinds that are not registered -----------------------------------------------------------------


def test_default_served_registers_reads_only():
    only = Rig(served=("read",))
    mine = {n for n in only.names if n.startswith(f"cw_{MODULE}_")}
    assert mine and all(n.rsplit("_", 1)[1] in D.READ_KINDS for n in mine), mine
    assert not {n for n in mine if n.rsplit("_", 1)[1] in ("create", "update", "replace", "delete", "action", "upload")}
    assert f"cw_{MODULE}_delete" not in only.names


def test_no_restricted_tools_for_module(_rig):
    assert not {n for n in _rig.names if n.startswith(f"cw_{MODULE}_") and n.endswith("_restricted")}
    assert not {n for n in _rig.names if n.startswith(f"cw_{MODULE}_") and n.endswith("_high_risk")}


def test_kinds_without_rows_have_no_tool(_rig):
    kinds = {r["kind"] for r in ROWS}
    for kind in set(D.READ_KINDS + D.WRITE_KINDS) - kinds:
        assert f"cw_{MODULE}_{kind}" not in _rig.names, kind
    for kind in kinds:
        assert f"cw_{MODULE}_{kind}" in _rig.names, kind


def test_every_entity_is_in_the_tool_description(_rig):
    tools = {t.name: t for t in _rig.mcp._tool_manager.list_tools()}
    for r in ROWS:
        d = tools[D.tool_name(r)].description
        e = r["entity"]
        if r["kind"] in ("count", "search"):
            e = e.rsplit("/", 1)[0]
        assert e in d, (D.tool_name(r), e)
    for t in tools.values():
        if t.name.startswith(f"cw_{MODULE}_"):
            assert t.description.endswith("[not yet tested with a live account]") and t.meta["requiresExplicitGrant"] is True


def test_grant_required():
    closed = FastMCP("t")
    D.register(closed, Settings(), check_grant=lambda _n: False, served=ALL, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
    res = asyncio_call(closed, f"cw_{MODULE}_list", entity=ROWS[0]["entity"])
    assert err(res)["code"] == "unauthorized"


def asyncio_call(mcp, name, **args):
    async def go():
        out = await mcp.call_tool(name, args)
        blocks = out[0] if isinstance(out, tuple) else out
        return json.loads(blocks[0].text)

    return asyncio.run(go())


def test_absent_entities_are_refused(rig):
    for kind, entity, ids in ABSENT:
        res = rig.call(f"cw_{MODULE}_{kind}", entity=entity, **ids)
        assert err(res)["code"] == "invalid_argument" and "Unknown entity" in err(res)["message"], (kind, entity)
    assert rig.seen == []


def test_describe_sends_nothing(rig):
    for kind in {r["kind"] for r in ROWS}:
        tool = f"cw_{MODULE}_{kind}"
        res = rig.call(tool, describe=True)
        assert res["entities"], tool
        e = next(r["entity"] for r in ROWS if r["kind"] == kind)
        e = e.rsplit("/", 1)[0] if kind in ("count", "search") and e.endswith(("/count", "/search")) else e
        res = rig.call(tool, describe=True, entity=e)
        assert "error" not in res and ("method" in res or "variants" in res), (tool, e, res)
    assert rig.seen == []


# ---- (e) paging text -----------------------------------------------------------------------------------------------


def _list_row():
    return next(r for r in READ_ROWS if r["kind"] == "list" and not D._row_ids(r)[0] and "pageSize" in {p["wire"] for p in r["params"]}
                and r["entity"] == PAGED_ENTITY)


def _rows(n, size=0):
    return [{"id": i + 1, "notes": "n" * size} for i in range(n)]


def test_paging_next_from_link_header(rig):
    row = _list_row()
    rig.reset(httpx.Response(200, json=_rows(3), headers={"Link": '<https://x/y?page=2>; rel="next"'}))
    res = rig.call(D.tool_name(row), entity=row["entity"])
    p = dict(rig.seen[0].url.params)
    assert p["page"] == "1" and p["pageSize"] == "25"
    assert res["has_more"] is True and res["count"] == 3 and res["page"] == 1
    assert "page=2" in res["next"] and "pageSize=25" in res["next"] and "same entity" in res["next"]


def test_paging_no_next_link_means_done(rig):
    row = _list_row()
    rig.reset(httpx.Response(200, json=_rows(25), headers={"Link": '<https://x/y?page=1>; rel="prev"'}))
    res = rig.call(D.tool_name(row), entity=row["entity"], page=3)
    assert res["has_more"] is False and "next" not in res


def test_paging_full_page_without_link_header_offers_next(rig):
    row = _list_row()
    rig.reset(httpx.Response(200, json=_rows(10)))
    res = rig.call(D.tool_name(row), entity=row["entity"], page=3, pageSize=10)
    assert res["has_more"] is True and "page=4" in res["next"] and "pageSize=10" in res["next"]
    rig.reset(httpx.Response(200, json=_rows(9)))
    assert rig.call(D.tool_name(row), entity=row["entity"], pageSize=10)["has_more"] is False


def test_page_size_is_capped(rig):
    row = _list_row()
    rig.reset(httpx.Response(200, json=[]))
    rig.call(D.tool_name(row), entity=row["entity"], pageSize=500)
    assert dict(rig.seen[0].url.params)["pageSize"] == "50"


def test_cursor_paging_text(rig):
    row = next((r for r in READ_ROWS if r["kind"] == "list" and not D._row_ids(r)[0] and {"pageId", "pageSize"} <= {p["wire"] for p in r["params"]}), None)
    if row is None:
        pytest.skip("no cursor paged entity")
    rig.reset(httpx.Response(200, json=_rows(5), headers={"Link": '<https://x/y?pageId=5>; rel="next"'}))
    res = rig.call(D.tool_name(row), entity=row["entity"], pageId=100, pageSize=5)
    p = dict(rig.seen[0].url.params)
    assert p["pageId"] == "100" and "page" not in p
    assert res["has_more"] is True and "pageId=5" in res["next"] and "pageSize=5" in res["next"]


def test_oversize_page_is_cut_and_says_how_to_continue(rig):
    row = _list_row()
    rig.reset(httpx.Response(200, json=_rows(50, 1500), headers={"Link": '<https://x/y?page=2>; rel="next"'}))
    res = rig.call(D.tool_name(row), entity=row["entity"], page=2, pageSize=50)
    assert res["truncated"] is True and res["has_more"] is True
    shown = res["count"]
    assert 0 < shown < 50 and len(res["items"]) == shown
    assert "Cut to" in res["note"] and f"pageSize={shown}" in res["next"]
    npage = int(res["next"].split("page=")[1].split(" ")[0])
    assert (npage - 1) * shown == 50 + shown, "the next page must start right after the last row shown"
    assert len(json.dumps(res)) <= D.MAX_CHARS


def test_oversize_page_without_next_link_still_continues(rig):
    row = _list_row()
    rig.reset(httpx.Response(200, json=[{"id": i, **{f"n{j}": "v" * 200 for j in range(10)}} for i in range(50)],
                             headers={"Link": '<https://x/y?page=1>; rel="prev"'}))
    res = rig.call(D.tool_name(row), entity=row["entity"], pageSize=50)
    assert res["truncated"] is True and res["has_more"] is True and "next" in res


def test_bad_paging_arguments_refused(rig):
    row = _list_row()
    for kw in ({"pageSize": 0}, {"pageSize": -1}, {"pageSize": "abc"}, {"page": 0}, {"page": -3}, {"pageSize": True}, {"page": 1.5}):
        assert err(rig.call(D.tool_name(row), entity=row["entity"], **kw))["code"] == "invalid_argument", kw
    assert rig.seen == []


def test_unpaged_entity_refuses_paging_and_empty_answer(rig):
    row = next((r for r in READ_ROWS if r["kind"] == "list" and "pageSize" not in {p["wire"] for p in r["params"]}), None)
    if row is None:
        pytest.skip("every list is paged")
    res = rig.call(D.tool_name(row), entity=row["entity"], **row_args(row), page=2)
    assert err(res)["code"] == "invalid_argument"


def test_empty_list_answer(rig):
    row = _list_row()
    rig.reset(httpx.Response(204))
    res = rig.call(D.tool_name(row), entity=row["entity"])
    assert res == {"items": [], "count": 0, "has_more": False}


def test_read_failures_are_retryable_and_get_not_found(rig):
    row = next(r for r in READ_ROWS if r["kind"] == "get" and D._row_ids(r)[0] == {"id"} and not D._row_ids(r)[1])
    rig.reset(httpx.Response(404, json={"code": "NotFound", "message": "Object not found"}))
    e = err(rig.call(D.tool_name(row), entity=row["entity"], id=8))
    assert e["code"] == "not_found" and e["retryable"] is False


# Rate and amount values may be written (they are needed to create or change a record); answers never echo them.
BODY_MONEY = ["hourlyRate", "agreementAmount", "agreementAdjustment", "adjustment", "extendedInvoiceAmount", "billableAmount",
              "nonBillableAmt", "agreementAmountCovered", "agreementAdjustmentFirm", "agreementAdjustmentTotal",
              "invoiceAdjustmentFirm", "invoiceAdjustmentTotal"]


@pytest.mark.parametrize("name", ["customFields", "userDefinedFields", "password"] + [n for n in BAD if n not in BODY_MONEY])
def test_withheld_fields_in_a_write_body_are_refused(rig, name):
    for row in (r for r in WRITE_ROWS if r["kind"] in ("create", "replace", "update") and r["body"]):
        body = [{"op": "replace", "path": f"/{name}", "value": 1}] if row["kind"] == "update" else {"ok": 1, "deep": {"list": [{name: 1}]}}
        assert err(rig.call(D.tool_name(row), entity=row["entity"], body=body, **row_args(row)))["code"] == "invalid_argument", (row["entity"], name)
    assert rig.seen == []


def test_rates_and_amounts_may_be_written_but_are_not_echoed(rig):
    row = next(r for r in WRITE_ROWS if r["kind"] == "create" and r["entity"] == "workRoles")
    rig.reset(httpx.Response(200, json={"id": 8, "name": "x", "hourlyRate": 90, "billableAmount": 5}))
    res = rig.call(D.tool_name(row), entity="workRoles", body={"name": "x", "hourlyRate": 90}, **row_args(row))
    assert "error" not in res and res.get("name") == "x" and "hourlyRate" not in res and "billableAmount" not in res, res
    assert json.loads(rig.seen[-1].content)["hourlyRate"] == 90


# ---- time specifics ------------------------------------------------------------------------------------------------


def test_rate_type_is_not_dropped_as_a_rate(rig):
    _upstream(rig, {"id": 8, "name": "w", "rateType": "Hourly", "rate": 5})
    res = rig.call("cw_time_get", entity="workTypes", id=8)
    assert res.get("rateType") == "Hourly" and "rate" not in res


def test_entries_defaults_echo_drops_rates_and_amounts(rig):
    bad = ["hourlyCost", "hourlyRate", "overageRate", "agreementAmount", "agreementAdjustment", "adjustment", "extendedInvoiceAmount", "customFields"]
    rig.reset(httpx.Response(200, json={"id": 1, "actualHours": 1.5, **dict.fromkeys(bad, 9)}))
    res = rig.call("cw_time_action", entity="entries/defaults", body={"company": {"id": 1}})
    assert len(rig.seen) == 1 and rig.seen[0].method == "POST" and rig.seen[0].url.path.endswith("/time/entries/defaults")
    assert res.get("actualHours") == 1.5 and not set(all_keys(res)) & set(bad), res


def test_entries_replace_echo_drops_rates_and_amounts(rig):
    bad = ["hourlyCost", "hourlyRate", "overageRate", "agreementAmount", "adjustment", "extendedInvoiceAmount"]
    rig.reset(httpx.Response(200, json={"id": 8, "actualHours": 1, **dict.fromkeys(bad, 9)}))
    res = rig.call("cw_time_replace", entity="entries", id=8, body={"actualHours": 1})
    assert not set(all_keys(res)) & set(bad), res


def test_hours_stay_readable(rig):
    _upstream(rig, [{"id": 1, "actualHours": 2, "hoursBilled": 1, "invoiceHours": 1, "agreementHours": 1}])
    res = rig.call("cw_time_list", entity="changelogs")
    assert set(res["items"][0]) == {"id", "actualHours", "hoursBilled", "invoiceHours", "agreementHours"}


SHEET_ACTIONS = [("approve", True), ("reject", True), ("reverse", False), ("submit", False)]


@pytest.mark.parametrize("action,takes_body", SHEET_ACTIONS)
def test_sheet_action_posts_once(rig, action, takes_body):
    rig.reset(httpx.Response(200, json={"success": True}))
    kw = {"body": {"approvalType": "Time", "id": 8}} if takes_body else {}
    res = rig.call("cw_time_action", entity=f"sheets/{action}", id=8, **kw)
    assert res == {"success": True}
    assert len(rig.seen) == 1 and rig.seen[0].method == "POST" and rig.seen[0].url.path.endswith(f"/time/sheets/8/{action}")
    assert (json.loads(rig.seen[0].content) if rig.seen[0].content else None) == kw.get("body")


@pytest.mark.parametrize("action,takes_body", SHEET_ACTIONS)
def test_sheet_action_checks_arguments(rig, action, takes_body):
    tool, entity = "cw_time_action", f"sheets/{action}"
    assert err(rig.call(tool, entity=entity))["code"] == "invalid_argument"
    assert err(rig.call(tool, entity=entity, id="x"))["code"] == "invalid_argument"
    assert err(rig.call(tool, entity=entity, id=1, parent_id=2))["code"] == "invalid_argument"
    if takes_body:
        assert err(rig.call(tool, entity=entity, id=1))["code"] == "invalid_argument"
        assert err(rig.call(tool, entity=entity, id=1, body=[1]))["code"] == "invalid_argument"
    else:
        assert err(rig.call(tool, entity=entity, id=1, body={"a": 1}))["code"] == "invalid_argument"
    assert rig.seen == []


@pytest.mark.parametrize("action,takes_body", SHEET_ACTIONS)
def test_sheet_action_outcomes(rig, action, takes_body):
    kw = {"body": {"approvalType": "Time", "id": 8}} if takes_body else {}
    tool, entity = "cw_time_action", f"sheets/{action}"
    rig.reset(httpx.Response(429))
    e = err(rig.call(tool, entity=entity, id=8, **kw))
    assert e["retryable"] is True and "not carried out" in e["message"].lower() and len(rig.seen) == 1
    rig.reset(httpx.Response(503))
    e = err(rig.call(tool, entity=entity, id=8, **kw))
    assert e["retryable"] is False and UNCLEAR in e["message"] and len(rig.seen) == 1
    rig.reset(httpx.ReadTimeout("t"))
    e = err(rig.call(tool, entity=entity, id=8, **kw))
    assert e["retryable"] is False and UNCLEAR in e["message"] and len(rig.seen) == 1
    rig.reset(httpx.Response(400, json={"code": "InvalidObject", "message": "Time sheet is not in Submitted status"}))
    e = err(rig.call(tool, entity=entity, id=8, **kw))
    assert "not in Submitted status" in e["message"] and e["retryable"] is False and UNCLEAR not in e["message"] and len(rig.seen) == 1


def test_entry_actions_resolve(rig):
    for action, kw in (("reject", {"body": {"approvalType": "Time", "id": 8, "comment": "c"}}), ("cancelReject", {"body": {"approvalType": "Time", "id": 8}}), ("detach", {})):
        rig.reset(httpx.Response(200, json={"id": 8}))
        res = rig.call("cw_time_action", entity=f"entries/{action}", id=8, **kw)
        assert "error" not in res and rig.seen[0].url.path.endswith(f"/time/entries/8/{action}"), (action, res)


def test_delete_is_one_delete_request(rig):
    rig.reset(httpx.Response(204))
    res = rig.call("cw_time_delete", entity="workRoles/locations", id=8, parent_id=7)
    assert res == {"ok": True} and len(rig.seen) == 1 and rig.seen[0].method == "DELETE"
    assert rig.seen[0].url.path.endswith("/time/workRoles/7/locations/8")


def test_bulk_changelog_delete_needs_a_filter_and_is_once(rig):
    for q in (None, {}, {"conditions": ""}, {"conditions": "x"}, {"conditions": 5}):
        kw = {} if q is None else {"query": q}
        assert err(rig.call("cw_time_delete", entity="changelogs", **kw))["code"] == "invalid_argument", q
    assert rig.seen == []
    rig.reset(httpx.Response(500))
    e = err(rig.call("cw_time_delete", entity="changelogs", query={"conditions": "id < 100"}))
    assert len(rig.seen) == 1 and UNCLEAR in e["message"]


@pytest.mark.parametrize("name", ["hourlyCost", "hourlyRate", "billableAmount", "customFields/id"])
def test_bulk_changelog_delete_filter_cannot_name_withheld_fields(rig, name):
    res = rig.call("cw_time_delete", entity="changelogs", query={"conditions": f"{name} > 1"})
    assert err(res)["code"] == "invalid_argument" and rig.seen == []


def test_default_period_setup_needs_no_id(rig):
    _upstream(rig, {"startDate": "x"})
    rig.call("cw_time_get", entity="timePeriodSetups/default")
    assert rig.seen[0].url.path.endswith("/time/timePeriodSetups/default")
    rig.reset(httpx.Response(200, json={"id": 8}))
    rig.call("cw_time_get", entity="timePeriodSetups", id=8)
    assert rig.seen[0].url.path.endswith("/time/timePeriodSetups/8")
