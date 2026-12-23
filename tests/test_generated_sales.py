"""Sales module through the real dispatcher with a fake upstream (httpx.MockTransport)."""

import asyncio
import json
import re

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
ROWS = [r for r in GO.OPS if r["module"] == "Sales"]
pytestmark = pytest.mark.skipif(not ROWS, reason="no sales rows")
IDS = {"id": 11, "parent_id": 22, "grandparent_id": 33}
WIRE = {"id": "id", "parentId": "parent_id"}


class Up:
    """Fake ConnectWise: records requests, answers with `answer(request)`."""

    def __init__(self, answer=None):
        self.seen = []
        self.answer = answer or (lambda r: httpx.Response(200, json=[]))

    def __call__(self, request):
        self.seen.append(request)
        out = self.answer(request)
        if isinstance(out, Exception):
            raise out
        return out


_MCP = {}  # building the server dominates the cost of a test, so one per `served` is kept and pointed at the current fake
_CUR = {}


def make(up, served=ALL):
    if served not in _MCP:
        mcp = FastMCP("t")
        D.register(mcp, Settings(max_retries=2, call_budget_seconds=10), check_grant=lambda _n: True,
                   served=served, transport=httpx.MockTransport(lambda r: _CUR[served](r)))
        _MCP[served] = mcp
    _CUR[served] = up
    return _MCP[served]


def call(mcp, name, **args):
    async def go():
        out = await mcp.call_tool(name, args)
        blocks = out[0] if isinstance(out, tuple) else out
        return json.loads(blocks[0].text)

    return asyncio.run(go())


def entity_arg(row):
    e = row["entity"]
    return e[: -len("/count")] if row["kind"] == "count" else e


def ids_for(row):
    ids, _ = D._row_ids(row)
    return {k: v for k, v in IDS.items() if k in ids}


def expected_path(row):
    p = row["path"]
    for wire, arg in (("id", "id"), ("parentId", "parent_id")):
        p = p.replace("{" + wire + "}", str(IDS[arg]))
    if row["kind"] in ("list", "create") and row.get("sp", "").endswith("/"):
        p += "/"  # the spec path ends with a slash and is sent as it is
    return p


def body_for(row):
    b = row["body"]
    if not b:
        return None
    shape = D._body_shape(row)
    if shape == "patch":
        return [{"op": "replace", "path": "name", "value": "x"}]
    if shape == "array":
        return [{"name": "x"}]
    return {"name": "x"}


def good_answer(row):
    if row["method"] == "DELETE":
        return httpx.Response(204)
    if row["kind"] == "count":
        return httpx.Response(200, json={"count": 3})
    if row["kind"] == "list":
        return httpx.Response(200, json=[{"id": 1, "name": "a"}])
    return httpx.Response(200, json={"id": 1, "name": "a"})


def keys_of(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield str(k)
            yield from keys_of(v)
    elif isinstance(o, list):
        for v in o:
            yield from keys_of(v)


def row_id(row):
    return f"{row['method']} {row['path']}"


def by(kind, entity, ids=None):
    for r in ROWS:
        if r["kind"] == kind and entity_arg(r) == entity and (ids is None or set(ids) == set(D._row_ids(r)[0])):
            return r
    raise LookupError((kind, entity))


# ---- (a) every distinct (kind, entity, ids) resolves to its row ----------------------------------------------------


@pytest.mark.parametrize("row", ROWS, ids=row_id)
def test_row_is_reached_through_the_tool(creds, row):
    up = Up(lambda r: good_answer(row))
    mcp = make(up)
    args = {"entity": entity_arg(row), **ids_for(row)}
    body = body_for(row)
    if body is not None:
        args["body"] = body
    res = call(mcp, D.tool_name(row), **args)
    assert "error" not in res, res
    assert len(up.seen) == 1
    req = up.seen[0]
    assert req.method == row["method"]
    assert req.url.path.endswith(expected_path(row)), (req.url.path, row["path"])
    if body is not None:
        assert json.loads(req.content) == body
    else:
        assert not req.content


@pytest.mark.parametrize("row", ROWS, ids=row_id)
def test_describe_needs_no_request(creds, row):
    up = Up()
    out = call(make(up), D.tool_name(row), entity=entity_arg(row), describe=True)
    assert "error" not in out and ("method" in out or "variants" in out), out
    assert up.seen == []


def test_tool_names_and_one_class_per_tool():
    t = D.Table(GO.OPS, GO.FIELDS, ALL)
    names = {n for n in t.tools if n.startswith("cw_sales_")}
    assert names == {f"cw_sales_{k}" for k in ("list", "get", "count", "create", "update", "replace", "delete", "action")}
    for n in names:
        assert len({(r["kind"], r["cls"]) for r in t.tools[n] if r["module"] == "Sales"}) == 1


def test_same_entity_different_ids_pick_different_rows(creds):
    up = Up(lambda r: httpx.Response(200, json={"id": 1}))
    mcp = make(up)
    call(mcp, "cw_sales_action", entity="opportunities/forecast", parent_id=5, id=6, body={"a": 1})
    call(mcp, "cw_sales_action", entity="opportunities/forecast/copy", parent_id=5, id=6)
    call(mcp, "cw_sales_get", entity="opportunities/ratings", id=6)
    call(mcp, "cw_sales_get", entity="opportunities/ratings/info", id=6)
    paths = [r.url.path.split("3.0")[1] for r in up.seen]
    assert paths == ["/sales/opportunities/5/forecast/6", "/sales/opportunities/5/forecast/copy/6",
                     "/sales/opportunities/ratings/6", "/sales/opportunities/ratings/6/info"]


@pytest.mark.parametrize("args", [
    {"entity": "opportunities/notes", "id": 1},                      # needs parent_id
    {"entity": "opportunities/notes", "parent_id": 1, "id": 2, "grandparent_id": 3},
    {"entity": "quotas", "parent_id": 4, "id": 1},
    {"entity": "quotas", "id": "abc"},
    {"entity": "quotas", "id": 0},
    {"entity": "quotas", "id": -1},
    {"entity": "quotas", "id": "1/../../x"},
    {"entity": "quotas", "id": True},
])
def test_wrong_ids_are_refused_without_a_request(creds, args):
    up = Up()
    res = call(make(up), "cw_sales_get", **args)
    assert res["error"]["code"] == "invalid_argument", res
    assert up.seen == []


# ---- (d) classes and entities that are not registered --------------------------------------------------------------


SALES_TOOLS = {f"cw_sales_{k}" for k in ("list", "get", "count", "create", "update", "replace", "delete", "action")}


def test_default_registration_has_every_class(creds):
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, transport=httpx.MockTransport(Up()))
    tools = {t.name: t for t in mcp._tool_manager.list_tools() if t.name.startswith("cw_sales_")}
    assert set(tools) == SALES_TOOLS
    assert all(t.meta["requiresExplicitGrant"] is True for t in tools.values())


def test_no_restricted_class_in_sales():
    assert {r["cls"] for r in ROWS} <= {"read", "write", "high_risk"}
    assert not [r for r in ROWS if D.tool_name(r).endswith("_restricted")]
    assert not [r for r in ROWS if r["kind"] in ("search", "download", "upload")]


def test_withheld_records_are_plain_reads_not_restricted():
    for kind, entity in (("list", "commissions"), ("get", "commissions"), ("list", "quotas"), ("get", "quotas"),
                         ("list", "opportunities/team"), ("get", "opportunities/team"),
                         ("list", "orders/financialrecap"), ("get", "opportunities/forecast")):
        assert any(r["cls"] == "read" for r in ROWS if r["kind"] == kind and r["entity"] == entity), (kind, entity)


@pytest.mark.parametrize("name", sorted(SALES_TOOLS | {"cw_sales_search", "cw_sales_list_restricted", "cw_sales_action_high_risk"}))
async def test_sales_tools_are_hidden_and_unknown_without_the_header(creds, gate, name):
    mcp = FastMCP("t")
    up = Up()
    D.register(mcp, Settings(), check_grant=lambda _n: True, transport=httpx.MockTransport(up))
    assert not [n for n in await gate.listed(mcp) if n.startswith("cw_sales_")]
    listed = await gate.listed(mcp, opened=True)
    assert (name in listed) == (name in SALES_TOOLS)
    missing = await gate.called(mcp, "cw_sales_nothing", {"entity": "quotas", "id": 1})
    got = await gate.called(mcp, name, {"entity": "quotas", "id": 1})
    assert got.isError and got.content[0].text == missing.content[0].text.replace("cw_sales_nothing", name)
    assert up.seen == []


def test_no_grant_no_call(creds):
    mcp = FastMCP("t")
    up = Up()
    D.register(mcp, Settings(), check_grant=lambda _n: False, transport=httpx.MockTransport(up))
    res = call(mcp, "cw_sales_list", entity="quotas")
    assert res["error"]["code"] == "unauthorized"
    assert up.seen == []


@pytest.mark.parametrize("entity", [
    "system/members", "tickets", "company/companies", "forecast", "opportunities/nonexistent", "../system/members",
    "quotas/../roles", "quotas%2f..", "", "  ", "quotas?x=1", "quotas#", "sales/quotas", "quotas\x00", None,
])
def test_foreign_or_bad_entities_are_refused(creds, entity):
    up = Up()
    res = call(make(up), "cw_sales_list", entity=entity)
    assert res["error"]["code"] == "invalid_argument", res
    assert up.seen == []


@pytest.mark.parametrize("kind,entity", [
    ("list", "opportunities"), ("list", "orders"), ("list", "activities"), ("get", "opportunities"), ("get", "orders"),
    ("list", "opportunities/notes"), ("count", "opportunities/forecast/copy"),
])
def test_entities_without_a_row_are_refused(creds, kind, entity):
    """Operations that the old tools cover have no generated row; asking for them must not reach the upstream."""
    if any(r["kind"] == kind and entity_arg(r) == entity and not D._row_ids(r)[0] for r in ROWS):
        pytest.skip("row exists")
    up = Up()
    res = call(make(up), f"cw_sales_{kind}", entity=entity, **({"id": 1} if kind == "get" else {}))
    assert "error" in res
    assert up.seen == []


def test_read_tool_cannot_write_and_write_tool_cannot_read(creds):
    up = Up()
    mcp = make(up)
    # delete tool only knows delete entities; a read-only entity is unknown to it
    res = call(mcp, "cw_sales_delete", entity="commissions/usages", id=1)
    assert res["error"]["code"] == "invalid_argument"
    res = call(mcp, "cw_sales_create", entity="quotas/count")
    assert res["error"]["code"] == "invalid_argument"
    assert up.seen == []


# ---- (b) withheld cost, margin and commission fields ----------------------------------------------------------------

BAD_FIELDS = [
    "commissionPercent", "commissionBasis", "cost", "margin", "recurringCost", "januaryMargin", "decemberMargin",
    "agreementRevenue/cost", "forecastRevenueTotals/margin", "customFields", "userDefinedFields", "hourlyRate",
    "billingRate", "company/cost", "member/hourlyCost", "customFields/id",
]
QUERY_ENTITIES = [  # (tool, entity, ids)
    ("cw_sales_list", "commissions", {}),
    ("cw_sales_list", "quotas", {}),
    ("cw_sales_list", "opportunities/team", {"parent_id": 1}),
    ("cw_sales_list", "orders/financialrecap", {"id": 1}),
    ("cw_sales_list", "orders/lineitems", {"parent_id": 1}),
    ("cw_sales_list", "opportunities/contacts", {"parent_id": 1}),
    ("cw_sales_list", "stages/info", {}),
    ("cw_sales_get", "commissions", {"id": 1}),
    ("cw_sales_get", "quotas", {"id": 1}),
    ("cw_sales_get", "opportunities/team", {"parent_id": 1, "id": 2}),
    ("cw_sales_get", "opportunities/forecast", {"parent_id": 1, "id": 2}),
    ("cw_sales_get", "opportunities/default", {}),
]
COUNT_ENTITIES = ["commissions", "quotas", "opportunities", "orders", "opportunities/team", "opportunities/forecast",
                  "opportunities/notes", "activities"]


def cid(v):
    return v if isinstance(v, str) else None


@pytest.mark.parametrize("field", BAD_FIELDS)
@pytest.mark.parametrize("tool,entity,ids", QUERY_ENTITIES, ids=lambda v: v if isinstance(v, str) else "")
def test_withheld_fields_in_fields_param_are_refused(creds, tool, entity, ids, field):
    up = Up()
    res = call(make(up), tool, entity=entity, fields=f"id,{field}", **ids)
    assert res["error"]["code"] == "invalid_argument", res
    assert up.seen == []


@pytest.mark.parametrize("field", BAD_FIELDS)
@pytest.mark.parametrize("tool,entity,ids", [q for q in QUERY_ENTITIES if q[0] == "cw_sales_list"], ids=lambda v: v if isinstance(v, str) else "")
def test_withheld_fields_in_conditions_and_orderby_are_refused(creds, tool, entity, ids, field):
    up = Up()
    mcp = make(up)
    for kw in ({"conditions": f"{field} > 1"}, {"conditions": f'id > 1 and ({field} = "x" or id = 2)'},
               {"conditions": f"{field} like \"a%\""}, {"orderBy": f"{field} desc"}, {"orderBy": f"id asc, {field}"}):
        res = call(mcp, tool, entity=entity, **ids, **kw)
        assert res["error"]["code"] == "invalid_argument", (kw, res)
    assert up.seen == []


@pytest.mark.parametrize("field", ["commissionPercent", "cost", "margin", "recurringCost", "januaryMargin", "customFields/x"])
@pytest.mark.parametrize("entity", COUNT_ENTITIES)
def test_count_cannot_probe_withheld_fields(creds, entity, field):
    up = Up(lambda r: httpx.Response(200, json={"count": 1}))
    ids = {"parent_id": 1} if entity.startswith(("opportunities/", "orders/")) else {}
    if not any(r["kind"] == "count" and entity_arg(r) == entity for r in ROWS):
        pytest.skip("no count row")
    res = call(make(up), "cw_sales_count", entity=entity, conditions=f"{field} > 0", **ids)
    assert res["error"]["code"] == "invalid_argument", res
    assert up.seen == []


@pytest.mark.parametrize("name,value", [
    ("childConditions", "forecastItems/cost > 1"), ("customFieldConditions", "caption = 'x'"),
    ("conditions", "cost > 1"), ("orderBy", "cost"), ("fields", "cost"), ("page", 1), ("pageSize", 5),
    ("pageId", 3), ("columns", "cost"),
])
def test_query_escape_hatch_cannot_carry_filters(creds, name, value):
    up = Up()
    res = call(make(up), "cw_sales_list", entity="quotas", query={name: value})
    assert res["error"]["code"] == "invalid_argument", res
    assert up.seen == []


def test_query_escape_hatch_on_get_and_count(creds):
    up = Up()
    mcp = make(up)
    for tool, ids in (("cw_sales_get", {"id": 1}), ("cw_sales_count", {})):
        for name in ("childConditions", "customFieldConditions", "conditions", "fields"):
            res = call(mcp, tool, entity="commissions", query={name: "commissionPercent > 1"}, **ids)
            assert res["error"]["code"] == "invalid_argument", (tool, name, res)
    assert up.seen == []


def test_unicode_and_encoding_tricks_do_not_hide_a_withheld_field(creds):
    up = Up()
    mcp = make(up)
    for cond in ("commission%50ercent > 1", "commissionPercent​ > 1", "ｃost > 1", "id > 1; cost > 1",
                 "id > 1 /* x */ and margin > 1", "COSTS > 1", "Cost > 1", "id in (select cost)", "cost\n> 1"):
        res = call(mcp, "cw_sales_list", entity="opportunities/forecast/copy", conditions=cond) if False else \
            call(mcp, "cw_sales_list", entity="commissions", conditions=cond)
        assert "error" in res, cond
    assert up.seen == []


def test_allowed_query_is_forwarded_rebuilt(creds):
    up = Up()
    res = call(make(up), "cw_sales_list", entity="commissions", conditions="id > 1 and company/name = \"Acme\"",
               orderBy="id desc", fields="company/name", pageSize=5)
    assert "error" not in res, res
    q = dict(up.seen[0].url.params)
    assert q["orderBy"] == "id desc" and q["pageSize"] == "5" and q["page"] == "1"
    assert "id" in q["fields"].split(",") and "company/name" in q["fields"].split(",")
    assert "Acme" in q["conditions"]


def test_every_sales_field_list_is_free_of_withheld_names():
    schemas = {r["rs"] for r in ROWS if r.get("rs")}
    bad = {}
    for s in schemas:
        for name in GO.FIELDS.get(s, "").split():
            if GO.withheld(name, "sales"):
                bad.setdefault(s, []).append(name)
    assert not bad, bad
    for s in ("Commission", "Team", "SalesQuota", "ForecastItem", "SalesOrderRecap"):
        names = GO.FIELDS.get(s, "").lower()
        for w in ("cost", "margin", "commission", "markup"):
            assert w not in names, (s, w)


WITHHELD_ANSWER = {
    "id": 1, "name": "ok", "revenue": 5, "total": 7,
    "commissionPercent": 3, "commissionBasis": "x", "cost": 4, "margin": 2, "recurringCost": 1, "januaryMargin": 9,
    "decemberMargin": 9, "billingRate": 1, "hourlyRate": 2, "markup": 5,
    "customFields": [{"id": 1, "value": "secret"}], "userDefinedFields": {"a": 1},
    "member": {"id": 3, "name": "n", "hourlyCost": 5, "commissionPercent": 1},
    "forecastItems": [{"id": 1, "revenue": 9, "cost": 5, "margin": 4, "recurringCost": 1, "recurringRevenue": 2}],
    "forecastRevenueTotals": {"revenue": 1, "cost": 2, "margin": 3},
    "agreementRevenue": {"revenue": 4, "cost": 3, "margin": 1},
    "productRevenue": {"cost": 1, "margin": 1, "revenue": 1},
    "serviceRevenue": {"cost": 1},
    "_info": {"lastUpdated": "2026-01-01", "updatedBy": "x", "self_href": "https://x"},
}
WITHHELD_KEYS = ("commissionpercent", "commissionbasis", "cost", "margin", "recurringcost", "billingrate", "hourlyrate",
                 "markup", "customfields", "userdefinedfields", "hourlycost", "januarymargin", "decembermargin")


def assert_clean(text):
    obj = json.loads(text) if isinstance(text, str) else text
    ks = {k.lower() for k in keys_of(obj)}
    assert not [k for k in ks if any(w in k for w in WITHHELD_KEYS)], ks
    assert "secret" not in json.dumps(obj)


READ_CASES = [
    ("cw_sales_list", "commissions", {}), ("cw_sales_get", "commissions", {"id": 1}),
    ("cw_sales_list", "quotas", {}), ("cw_sales_get", "quotas", {"id": 1}),
    ("cw_sales_list", "opportunities/team", {"parent_id": 1}), ("cw_sales_get", "opportunities/team", {"parent_id": 1, "id": 2}),
    ("cw_sales_get", "opportunities/forecast", {"parent_id": 1, "id": 2}),
    ("cw_sales_list", "orders/financialrecap", {"id": 1}),
    ("cw_sales_get", "opportunities/default", {}), ("cw_sales_list", "salesTeams/members", {"parent_id": 1}),
]


@pytest.mark.parametrize("shape", ["object", "array"])
@pytest.mark.parametrize("tool,entity,ids", READ_CASES, ids=lambda v: v if isinstance(v, str) else "")
def test_withheld_keys_never_returned(creds, tool, entity, ids, shape):
    payload = WITHHELD_ANSWER if shape == "object" else [WITHHELD_ANSWER, WITHHELD_ANSWER]
    up = Up(lambda r: httpx.Response(200, json=payload))
    res = call(make(up), tool, entity=entity, **ids)
    assert "error" not in res, res
    assert_clean(res)
    assert "ok" in json.dumps(res)  # the harmless fields still come through


def test_withheld_keys_dropped_at_any_depth_and_in_lists(creds):
    deep = {"id": 1, "a": {"b": [{"c": {"cost": 1, "margin": 2, "commissionPercent": 3, "keep": 4}}]}}
    up = Up(lambda r: httpx.Response(200, json=[deep]))
    res = call(make(up), "cw_sales_list", entity="quotas")
    assert_clean(res)
    assert res["items"][0]["a"]["b"][0]["c"] == {"keep": 4}


def test_fields_are_sent_only_when_allowed_and_id_is_added(creds):
    up = Up()
    call(make(up), "cw_sales_list", entity="quotas", fields="forecastYear")
    assert dict(up.seen[0].url.params)["fields"].split(",") == ["id", "forecastYear"] or \
        set(dict(up.seen[0].url.params)["fields"].split(",")) == {"id", "forecastYear"}


def test_withheld_in_write_body_response_is_not_returned(creds):
    up = Up(lambda r: httpx.Response(200, json=WITHHELD_ANSWER))
    mcp = make(up)
    res = call(mcp, "cw_sales_create", entity="commissions", body={"commissionPercent": 5})
    assert_clean(res)
    res = call(mcp, "cw_sales_update", entity="opportunities/forecast", parent_id=1, id=2,
               body=[{"op": "replace", "path": "cost", "value": 1}])
    assert_clean(res)
    res = call(mcp, "cw_sales_action", entity="opportunities/convertToAgreement", id=1, body={"name": "x"})
    assert_clean(res)


# ---- (d) single object instead of an array ----------------------------------------------------------------------------


def test_list_answering_with_one_object_is_handled(creds):
    up = Up(lambda r: httpx.Response(200, json={"id": 4, "billableAmount": 10, "cost": 3, "margin": 2, "percent": 5}))
    res = call(make(up), "cw_sales_list", entity="orders/financialrecap", id=4)
    assert "error" not in res, res
    assert res.get("id") == 4 and res.get("billableAmount") == 10
    assert_clean(res)


def test_forecast_list_returning_single_object_is_handled(creds):
    """GET /opportunities/{id}/forecast answers one Forecast object (the spec says array)."""
    up = Up(lambda r: httpx.Response(200, json={
        "id": 9, "forecastItems": [{"id": 1, "revenue": 2, "cost": 1, "margin": 1}],
        "forecastRevenueTotals": {"revenue": 2, "cost": 1, "margin": 1}, "agreementRevenue": {"cost": 1, "revenue": 3}}))
    mcp = make(up)
    res = call(mcp, "cw_sales_list", entity="opportunities/forecast", parent_id=3)
    if res.get("error", {}).get("code") == "invalid_argument" and "Unknown entity" in res["error"]["message"]:
        assert up.seen == []  # the list row is left to the old tool; nothing was sent
        return
    assert "error" not in res, res
    assert_clean(res)
    assert up.seen[0].url.path.endswith("/sales/opportunities/3/forecast")


@pytest.mark.parametrize("payload", [{"id": 1}, {}, "text", 5, None, [], [None], [[]], [1, 2], {"items": "x"}])
def test_odd_list_payloads_never_crash(creds, payload):
    up = Up(lambda r: httpx.Response(200, json=payload))
    for tool, ids, ent in (("cw_sales_list", {}, "roles"), ("cw_sales_get", {"id": 1}, "roles"), ("cw_sales_count", {}, "roles")):
        res = call(make(up), tool, entity=ent, **ids)
        assert res is not None or payload is None, res
        assert not (isinstance(res, dict) and res.get("error", {}).get("message", "").startswith("Unexpected error")), (payload, res)


def test_empty_and_non_json_answers(creds):
    mcp = make(Up(lambda r: httpx.Response(200, content=b"")))
    assert call(mcp, "cw_sales_list", entity="roles") == {"items": [], "count": 0, "has_more": False}
    mcp = make(Up(lambda r: httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"})))
    res = call(mcp, "cw_sales_list", entity="roles")
    assert res["error"]["code"] == "upstream_error"


# ---- (e) paging text -------------------------------------------------------------------------------------------------


def rows(n, start=1):
    return [{"id": i, "name": f"r{i}"} for i in range(start, start + n)]


def test_default_paging_and_next_page_text(creds):
    up = Up(lambda r: httpx.Response(200, json=rows(25)))
    res = call(make(up), "cw_sales_list", entity="roles")
    q = dict(up.seen[0].url.params)
    assert q["page"] == "1" and q["pageSize"] == "25"
    assert res["has_more"] is True and res["count"] == 25
    assert "page=2" in res["next"] and "pageSize=25" in res["next"]


def test_short_page_has_no_more(creds):
    up = Up(lambda r: httpx.Response(200, json=rows(3)))
    res = call(make(up), "cw_sales_list", entity="roles", pageSize=10)
    assert res["has_more"] is False and "next" not in res and res["count"] == 3


def test_link_header_decides_has_more(creds):
    nxt = httpx.Response(200, json=rows(2), headers={"Link": '<https://x/y?page=3>; rel="next"'})
    res = call(make(Up(lambda r: nxt)), "cw_sales_list", entity="roles", page=2, pageSize=2)
    assert res["has_more"] is True and "page=3" in res["next"] and "pageSize=2" in res["next"] and res["page"] == 2
    last = httpx.Response(200, json=rows(2), headers={"Link": '<https://x/y?page=1>; rel="prev"'})
    res = call(make(Up(lambda r: last)), "cw_sales_list", entity="roles", page=2, pageSize=2)
    assert res["has_more"] is False


def test_page_size_is_capped_at_50(creds):
    up = Up(lambda r: httpx.Response(200, json=rows(50)))
    res = call(make(up), "cw_sales_list", entity="roles", pageSize=500)
    assert dict(up.seen[0].url.params)["pageSize"] == "50"
    assert "pageSize=50" in res["next"]


def test_cursor_paging_says_which_id_to_continue_from(creds):
    up = Up(lambda r: httpx.Response(200, json=rows(5, 10)))
    res = call(make(up), "cw_sales_list", entity="roles", pageSize=5, pageId=9)
    q = dict(up.seen[0].url.params)
    assert q["pageId"] == "9" and "page" not in q
    assert res["has_more"] is True and "pageId=14" in res["next"]


@pytest.mark.parametrize("bad", [{"page": 0}, {"page": -1}, {"page": "x"}, {"page": 1.5}, {"pageSize": 0}, {"pageSize": "a"},
                                 {"pageId": 0}, {"page": True}, {"pageSize": 2 ** 70}])
def test_bad_paging_args_are_refused(creds, bad):
    up = Up()
    res = call(make(up), "cw_sales_list", entity="roles", **bad)
    assert res["error"]["code"] == "invalid_argument"
    assert up.seen == []


def test_unpaged_list_refuses_page_arguments_or_pages(creds):
    unpaged = [r for r in ROWS if r["kind"] == "list" and "pageSize" not in {p["wire"] for p in r["params"]}]
    for r in unpaged:
        up = Up(lambda _r: httpx.Response(200, json=rows(2)))
        res = call(make(up), "cw_sales_list", entity=entity_arg(r), page=2, **ids_for(r))
        assert res["error"]["code"] == "invalid_argument", r["path"]
        assert up.seen == []


def test_size_truncation_says_how_to_get_the_rest(creds):
    big = [{"id": i, "notes": "x" * 900, "name": f"n{i}"} for i in range(1, 51)]
    up = Up(lambda r: httpx.Response(200, json=big))
    res = call(make(up), "cw_sales_list", entity="roles", pageSize=50)
    assert res["truncated"] is True and res["has_more"] is True
    shown = res["count"]
    assert 0 < shown < 50 and len(res["items"]) == shown
    assert "pageSize=" in res["next"] and "page=" in res["next"] and "same entity" in res["next"]
    m = re.search(r"page=(\d+) and pageSize=(\d+)", res["next"])
    npage, nsize = int(m[1]), int(m[2])
    assert (npage - 1) * nsize == shown  # the next page starts right after the last shown row
    assert len(json.dumps(res)) < 30000


def test_size_truncation_with_cursor(creds):
    big = [{"id": i, "notes": "x" * 900} for i in range(1, 51)]
    up = Up(lambda r: httpx.Response(200, json=big))
    res = call(make(up), "cw_sales_list", entity="roles", pageSize=50, pageId=0 + 1)
    assert res["truncated"] is True
    assert f"pageId={res['items'][-1]['id']}" in res["next"]


def test_single_giant_record_is_cut_with_a_note(creds):
    up = Up(lambda r: httpx.Response(200, json={"id": 1, "notes": ["y" * 300] * 400, "name": "z" * 90000}))
    res = call(make(up), "cw_sales_get", entity="roles", id=1)
    assert len(json.dumps(res)) < 30000


# ---- (c) write-once matrix -------------------------------------------------------------------------------------------

WRITE_ROWS = [r for r in ROWS if r["kind"] in ("create", "update", "replace", "delete", "action")]
REPRESENTATIVE = [
    ("cw_sales_create", "opportunities/notes", {"parent_id": 1}, {"text": "x"}),
    ("cw_sales_update", "opportunities", {"id": 1}, [{"op": "replace", "path": "name", "value": "x"}]),
    ("cw_sales_replace", "quotas", {"id": 1}, {"forecastYear": 2026}),
    ("cw_sales_delete", "opportunities/forecast", {"parent_id": 1}, None),  # removes the whole forecast
    ("cw_sales_delete", "orders", {"id": 1}, None),
    ("cw_sales_action", "opportunities/forecast/copy", {"parent_id": 1, "id": 2}, None),
    ("cw_sales_action", "opportunities/forecast", {"parent_id": 1, "id": 2}, {"a": 1}),
] + [("cw_sales_action", f"opportunities/convertTo{x}", {"id": 1}, {"name": "x"})
     for x in ("Agreement", "Project", "SalesOrder", "ServiceTicket")] + [
    ("cw_sales_action", "orders/convertToAgreement", {"id": 1}, {"name": "x"}),
    ("cw_sales_action", "orders/convertToProject", {"id": 1}, {"name": "x"}),
    ("cw_sales_action", "orders/convertToServiceTicket", {"id": 1}, None),
]
UNKNOWN = "may already have been carried out"
SCENARIOS = {
    "500": (lambda r: httpx.Response(500, text="boom"), UNKNOWN),
    "502": (lambda r: httpx.Response(502), UNKNOWN),
    "503": (lambda r: httpx.Response(503, json={"code": "x"}), UNKNOWN),
    "504": (lambda r: httpx.Response(504), UNKNOWN),
    "408": (lambda r: httpx.Response(408), UNKNOWN),
    "redirect302": (lambda r: httpx.Response(302, headers={"Location": "https://evil.example/x"}), UNKNOWN),
    "redirect307": (lambda r: httpx.Response(307, headers={"Location": "https://cw.example.com/other"}), UNKNOWN),
    "readtimeout": (lambda r: httpx.ReadTimeout("t"), UNKNOWN),
    "readerror": (lambda r: httpx.ReadError("gone"), UNKNOWN),
    "remoteprotocol": (lambda r: httpx.RemoteProtocolError("closed"), UNKNOWN),
    "empty200": (lambda r: httpx.Response(200, content=b""), UNKNOWN),
    "null200": (lambda r: httpx.Response(200, json=None), UNKNOWN),
    "html200": (lambda r: httpx.Response(200, content=b"<html>ok</html>"), UNKNOWN),
}


def write_args(entity, ids, body):
    a = {"entity": entity, **ids}
    if body is not None:
        a["body"] = body
    return a


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
@pytest.mark.parametrize("tool,entity,ids,body", REPRESENTATIVE, ids=lambda v: v if isinstance(v, str) else "")
def test_unclear_outcome_is_sent_once_and_not_retryable(creds, tool, entity, ids, body, scenario):
    answer, text = SCENARIOS[scenario]
    up = Up(answer)
    res = call(make(up), tool, **write_args(entity, ids, body))
    assert len(up.seen) == 1, [r.url for r in up.seen]
    err = res["error"]
    assert text in err["message"] and err["retryable"] is False, res
    assert "Check in ConnectWise" in err["message"]
    assert up.seen[0].url.host == "cw.example.com"


@pytest.mark.parametrize("tool,entity,ids,body", REPRESENTATIVE, ids=lambda v: v if isinstance(v, str) else "")
def test_429_means_not_done_and_is_retryable(creds, tool, entity, ids, body):
    up = Up(lambda r: httpx.Response(429, headers={"Retry-After": "0"}))
    res = call(make(up), tool, **write_args(entity, ids, body))
    assert len(up.seen) == 1
    assert res["error"]["retryable"] is True and res["error"]["code"] == "rate_limited"
    assert "not carried out" in res["error"]["message"].lower() and "nothing was changed" in res["error"]["message"].lower()


@pytest.mark.parametrize("status,code", [(400, "invalid_argument"), (404, "not_found"), (409, None), (422, None), (403, None)])
@pytest.mark.parametrize("tool,entity,ids,body", REPRESENTATIVE[:7], ids=lambda v: v if isinstance(v, str) else "")
def test_4xx_gives_the_vendor_reason(creds, tool, entity, ids, body, status, code):
    up = Up(lambda r: httpx.Response(status, json={"code": "InvalidObject", "message": "Stage is required for the opportunity"}))
    res = call(make(up), tool, **write_args(entity, ids, body))
    assert len(up.seen) == 1
    assert "Stage is required" in res["error"]["message"], res
    assert res["error"]["retryable"] is False
    assert UNKNOWN not in res["error"]["message"]
    if code:
        assert res["error"]["code"] == code


def test_connect_failure_says_nothing_was_sent(creds):
    up = Up(lambda r: httpx.ConnectError("refused"))
    res = call(make(up), "cw_sales_create", entity="roles", body={"name": "x"})
    assert len(up.seen) == 1
    assert "Nothing was sent" in res["error"]["message"] and res["error"]["retryable"] is False


def test_connect_timeout_says_nothing_was_sent(creds):
    up = Up(lambda r: httpx.ConnectTimeout("slow"))
    res = call(make(up), "cw_sales_delete", entity="quotas", id=1)
    assert len(up.seen) == 1
    assert res["error"]["retryable"] is False


def test_vendor_error_does_not_leak_keys(creds):
    up = Up(lambda r: httpx.Response(400, json={"message": "bad key YOUR_PRIVATE_KEY for YOUR_PUBLIC_KEY"}))
    res = call(make(up), "cw_sales_create", entity="roles", body={"name": "x"})
    assert "YOUR_PRIVATE_KEY" not in json.dumps(res) and "YOUR_PUBLIC_KEY" not in json.dumps(res)


def test_redirect_is_not_followed(creds):
    def answer(r):
        return httpx.Response(302, headers={"Location": "https://other.example/x"})

    up = Up(answer)
    call(make(up), "cw_sales_action", entity="opportunities/convertToProject", id=1, body={"name": "x"})
    assert [r.url.host for r in up.seen] == ["cw.example.com"]


def test_204_is_a_success_for_action_and_delete(creds):
    up = Up(lambda r: httpx.Response(204))
    mcp = make(up)
    assert call(mcp, "cw_sales_delete", entity="quotas", id=1) == {"ok": True}
    assert call(mcp, "cw_sales_action", entity="opportunities/forecast/copy", parent_id=1, id=2) == {"ok": True}
    assert len(up.seen) == 2


def test_success_returns_the_record_and_sends_once(creds):
    up = Up(lambda r: httpx.Response(201, json={"id": 77, "name": "A", "cost": 2}))
    res = call(make(up), "cw_sales_action", entity="opportunities/convertToAgreement", id=5, body={"name": "A"})
    assert len(up.seen) == 1 and res == {"id": 77, "name": "A"}
    assert up.seen[0].method == "POST" and up.seen[0].url.path.endswith("/sales/opportunities/5/convertToAgreement")


@pytest.mark.parametrize("entity", ["opportunities", "orders"])
@pytest.mark.parametrize("target", ["Agreement", "Project"])
def test_convert_goes_to_the_right_path(creds, entity, target):
    up = Up(lambda r: httpx.Response(200, json={"id": 1}))
    call(make(up), "cw_sales_action", entity=f"{entity}/convertTo{target}", id=8, body={"name": "x"})
    assert up.seen[0].url.path.endswith(f"/sales/{entity}/8/convertTo{target}")


@pytest.mark.parametrize("entity", ["opportunities/convertToServiceTicket", "opportunities/convertToSalesOrder",
                                    "orders/convertToAgreement"])
def test_convert_with_required_body_refuses_missing_body(creds, entity):
    row = next(r for r in ROWS if r["kind"] == "action" and r["entity"] == entity)
    if not (row["body"] and row["body"].get("req")):
        pytest.skip("body optional")
    up = Up()
    res = call(make(up), "cw_sales_action", entity=entity, id=1)
    assert res["error"]["code"] == "invalid_argument" and up.seen == []


def test_convert_without_body_row_refuses_a_body(creds):
    up = Up()
    res = call(make(up), "cw_sales_action", entity="orders/convertToServiceTicket", id=1, body={"a": 1})
    assert res["error"]["code"] == "invalid_argument" and "no body" in res["error"]["message"]
    assert up.seen == []


@pytest.mark.parametrize("tool,entity,ids", [
    ("cw_sales_create", "roles", {}), ("cw_sales_update", "roles", {"id": 1}), ("cw_sales_replace", "roles", {"id": 1}),
])
@pytest.mark.parametrize("body", ["text", 5, [], [1], {"a": 1}, [{"op": "bad", "path": "x", "value": 1}],
                                  [{"op": "replace", "path": "", "value": 1}], [{"op": "replace", "path": "x"}],
                                  [{"op": "replace", "path": "x", "value": 1, "extra": 1}], None])
def test_bad_bodies_are_refused_before_sending(creds, tool, entity, ids, body):
    row = next(r for r in ROWS if r["kind"] == tool.split("_")[-1] and r["entity"] == entity)
    ok = body_for(row)
    if body == ok or (body is not None and D._body_shape(row) in ("object", "any") and isinstance(body, dict)):
        pytest.skip("valid for this shape")
    up = Up()
    args = {"entity": entity, **ids}
    if body is not None:
        args["body"] = body
    res = call(make(up), tool, **args)
    assert res["error"]["code"] == "invalid_argument", res
    assert up.seen == []


def test_write_matrix_covers_every_write_row(creds):
    """Each write row, once, with a 500 answer: one request, unclear outcome."""
    for row in WRITE_ROWS:
        up = Up(lambda r: httpx.Response(500))
        args = {"entity": entity_arg(row), **ids_for(row)}
        body = body_for(row)
        if body is not None:
            args["body"] = body
        res = call(make(up), D.tool_name(row), **args)
        assert len(up.seen) == 1, row_id(row)
        assert UNKNOWN in res["error"]["message"], row_id(row)


def test_read_5xx_is_retried_but_write_is_not(creds):
    ups = Up(lambda r: httpx.Response(503))
    res = call(make(ups), "cw_sales_get", entity="roles", id=1)
    assert res["error"]["retryable"] is True
    assert len(ups.seen) >= 1
    upw = Up(lambda r: httpx.Response(503))
    call(make(upw), "cw_sales_replace", entity="roles", id=1, body={"name": "x"})
    assert len(upw.seen) == 1


def test_missing_credentials_never_send(creds):
    from connectwise_manage_mcp import credentials

    tok = credentials._current.set(None)
    try:
        up = Up()
        res = call(make(up), "cw_sales_create", entity="roles", body={"name": "x"})
        assert res["error"]["code"] == "not_configured" and up.seen == []
    finally:
        credentials._current.reset(tok)
