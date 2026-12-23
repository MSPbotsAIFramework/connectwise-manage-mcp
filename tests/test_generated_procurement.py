"""Procurement module through the real dispatcher and the real generated rows, with a fake upstream."""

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
MARK = "[not yet tested with a live account]"
ROWS = [r for r in GO.OPS if r["module"] == "Procurement"]
pytestmark = pytest.mark.skipif(not ROWS, reason="no procurement rows")

STATE = {"seen": [], "respond": None}


def _upstream(request: httpx.Request) -> httpx.Response:
    STATE["seen"].append(request)
    out = STATE["respond"](request)
    if isinstance(out, Exception):
        raise out
    return out


def make_mcp(served=ALL, grant=lambda _n: True):
    mcp = FastMCP("t")
    D.register(mcp, Settings(call_budget_seconds=10), check_grant=grant, ops=ROWS, fields=GO.FIELDS, served=served,
               transport=httpx.MockTransport(_upstream))
    return mcp


@pytest.fixture(scope="module")
def mcp():
    return make_mcp()


@pytest.fixture(autouse=True)
def reset():
    STATE["seen"] = []
    STATE["respond"] = lambda r: httpx.Response(200, json={})


def call(mcp, name, **args):
    async def go():
        out = await mcp.call_tool(name, args)
        blocks = out[0] if isinstance(out, tuple) else out
        return json.loads(blocks[0].text)

    return asyncio.run(go())


def reply(status=200, body=None, headers=None, **kw):
    if body is not None:
        kw["json"] = body
    STATE["respond"] = lambda r: httpx.Response(status, headers=headers, **kw)


def row_of(kind, entity, ids=None):
    for r in ROWS:
        if r["kind"] == kind and r["entity"] == entity and (ids is None or D._row_ids(r)[0] == frozenset(ids)):
            return r
    raise LookupError((kind, entity))


def args_for(row):
    ids, others = D._row_ids(row)
    a = {i: 7 for i in D.IDS if i in ids}
    if others:
        a["path_args"] = {k: (7 if p["type"] == "integer" else "x") for k, p in others.items()}
    return a


def expected_path(row):
    ids, others = D._row_ids(row)
    vals = {"id": "7", "parentId": "7", "grandparentId": "7", "grandParentId": "7"}
    vals.update({k: ("7" if p["type"] == "integer" else "x") for k, p in others.items()})
    path = re.sub(r"\{(\w+)\}", lambda m: vals[m.group(1)], row["path"])
    if row["kind"] in ("list", "create") and row.get("sp", "").endswith("/"):
        path += "/"  # the spec path ends with a slash and is sent as it is
    return path


def body_for(row):
    if row["body"] is None:
        return None
    if row["kind"] == "search":
        return {"conditions": "id > 1"}
    shape = D._body_shape(row)
    if shape == "patch":
        return [{"op": "replace", "path": "/name", "value": "x"}]
    if shape == "array":
        return [{"name": "x"}]
    return {"name": "x"}


def payload_for(row):
    a = args_for(row)
    b = body_for(row)
    if b is not None:
        a["body"] = b
    return a


def sent_path(req):
    return req.url.path.split("/apis/3.0", 1)[-1]


def key(row):
    return f"{row['kind']}:{row['method']}:{row['path']}"


READS = [r for r in ROWS if r["kind"] in ("list", "get", "count", "search")]
WRITES = [r for r in ROWS if r["kind"] in ("create", "update", "replace", "action", "delete")]


def ok_body(row):
    if row["kind"] in ("list", "search"):
        return []
    if row["kind"] == "count":
        return {"count": 3}
    return {"id": 7}


# ---- (a) routing ---------------------------------------------------------------------------------------------------


def test_rows_are_present_and_all_in_served_classes():
    assert len(ROWS) > 300
    assert {r["cls"] for r in ROWS} <= {"read", "write", "high_risk"}
    assert {r["kind"] for r in ROWS} <= {"list", "get", "count", "search", "create", "update", "replace", "action", "delete"}


def test_no_two_rows_collide_on_kind_entity_and_ids():
    seen = {}
    for r in ROWS:
        k = (r["kind"], r["entity"].lower(), D._row_ids(r)[0], frozenset(D._row_ids(r)[1]))
        assert k not in seen, (key(r), key(seen[k]))
        seen[k] = r


def variants(entity):
    return {"exact": entity, "upper": entity.upper(), "lower": entity.lower(), "slash": entity + "/", "lead": "/" + entity + "/"}


ROUTE = [(r, v) for r in ROWS for v in ("exact", "upper", "lower", "slash", "lead")]


@pytest.mark.parametrize("row,variant", ROUTE, ids=[f"{key(r)}|{v}" for r, v in ROUTE])
def test_each_row_resolves_to_its_own_operation(mcp, creds, row, variant):
    if row["kind"] in ("list", "search", "get", "count"):
        STATE["respond"] = lambda r: httpx.Response(200, json=ok_body(row))
    elif row["kind"] == "delete":
        STATE["respond"] = lambda r: httpx.Response(204)
    else:
        STATE["respond"] = lambda r: httpx.Response(200, json={"id": 7})
    a = payload_for(row)
    out = call(mcp, D.tool_name(row), entity=variants(row["entity"])[variant], **a)
    assert "error" not in out, out
    assert len(STATE["seen"]) == 1
    req = STATE["seen"][0]
    assert req.method == row["method"]
    assert sent_path(req) == expected_path(row), (row["path"], req.url)


@pytest.mark.parametrize(
    "tool,entity,args,method,path",
    [
        ("cw_procurement_list", "changeorder", {}, "GET", "/procurement/changeorder"),
        ("cw_procurement_list", "ChangeOrder", {}, "GET", "/procurement/changeorder"),
        ("cw_procurement_count", "changeorders", {}, "GET", "/procurement/changeorders/count"),
        ("cw_procurement_count", "changeorders/count", {}, "GET", "/procurement/changeorders/count"),
        ("cw_procurement_delete", "changeorder", {"id": 3}, "DELETE", "/procurement/changeorder/3"),
        ("cw_procurement_get", "rmaTags/default", {}, "GET", "/procurement/rmaTags/default"),
        ("cw_procurement_get", "RMATAGS/DEFAULT", {}, "GET", "/procurement/rmaTags/default"),
        ("cw_procurement_get", "rmaTags", {"id": 3}, "GET", "/procurement/rmaTags/3"),
        ("cw_procurement_get", "rmaTags/", {"id": 3}, "GET", "/procurement/rmaTags/3"),
        ("cw_procurement_list", "rmatags", {}, "GET", "/procurement/rmaTags"),
        ("cw_procurement_count", "purchaseorderstatuses/Info/count", {}, "GET", "/procurement/purchaseorderstatuses/Info/count"),
        ("cw_procurement_count", "purchaseorderstatuses/info/count", {}, "GET", "/procurement/purchaseorderstatuses/Info/count"),
        ("cw_procurement_count", "purchaseorderstatuses/info", {}, "GET", "/procurement/purchaseorderstatuses/Info/count"),
        ("cw_procurement_list", "purchaseorderstatuses/Info", {}, "GET", "/procurement/purchaseorderstatuses/info"),
        ("cw_procurement_get", "purchaseorderstatuses/Info", {"id": 4}, "GET", "/procurement/purchaseorderstatuses/4/info"),
        ("cw_procurement_list", "subcategories/info/", {}, "GET", "/procurement/subcategories/info/"),
        ("cw_procurement_list", "categories/subcategories/", {"parent_id": 2}, "GET", "/procurement/categories/2/subcategories/"),
        ("cw_procurement_get", "categories/subcategories", {"parent_id": 2, "id": 5}, "GET", "/procurement/categories/2/subcategories/5"),
        ("cw_procurement_list", "Categories/SubCategories/Info/", {"parent_id": 2}, "GET", "/procurement/categories/2/subcategories/info"),
        ("cw_procurement_list", "subcategories/info", {}, "GET", "/procurement/subcategories/info/"),
        ("cw_procurement_list", "pricingschedules/details/breaks", {"grandparent_id": 1, "parent_id": 2}, "GET",
         "/procurement/pricingschedules/1/details/2/breaks"),
        ("cw_procurement_get", "catalog/quantityOnHand", {"path_args": {"catalogItemIdentifier": "AB-1"}}, "GET",
         "/procurement/catalog/AB-1/quantityOnHand"),
        ("cw_procurement_list", "RMADispositions", {}, "GET", "/procurement/RMADispositions"),
        ("cw_procurement_list", "rmadispositions/info", {}, "GET", "/procurement/RMADispositions/info"),
        ("cw_procurement_list", "manufacturers/info", {}, "GET", "/procurement/manufacturers/info"),
        ("cw_procurement_count", "manufacturers/count/info", {}, "GET", "/procurement/manufacturers/count/info"),
        ("cw_procurement_list", "catalog/vendors", {"parent_id": 9}, "GET", "/procurement/catalog/vendors/9"),
    ],
)
def test_named_entity_shapes(mcp, creds, tool, entity, args, method, path):
    kind = tool.split("_")[2]
    STATE["respond"] = lambda r: httpx.Response(204 if kind == "delete" else 200, json=None if kind == "delete" else ([] if kind == "list" else {"id": 1}))
    out = call(mcp, tool, entity=entity, **args)
    assert "error" not in out, out
    (req,) = STATE["seen"]
    assert req.method == method and sent_path(req) == path


def test_rma_tags_default_is_not_taken_for_an_id(mcp, creds):
    out = call(mcp, "cw_procurement_get", entity="rmaTags", id="default")
    assert out["error"]["code"] == "invalid_argument" and STATE["seen"] == []


def test_info_count_case_does_not_leak_between_entities(mcp, creds):
    reply(200, {"count": 2})
    call(mcp, "cw_procurement_count", entity="adjustments/types/INFO")
    assert sent_path(STATE["seen"][0]) == "/procurement/adjustments/types/info/count"


@pytest.mark.parametrize("entity", ["nope", "", "../system/members", "tickets", "rmaTags/../x", "rmaTags?x=1", "rmaTags%2f", "a b", None])
def test_unknown_or_malformed_entity_is_refused_without_a_request(mcp, creds, entity):
    out = call(mcp, "cw_procurement_list", entity=entity) if entity is not None else call(mcp, "cw_procurement_list")
    assert out["error"]["code"] == "invalid_argument" and STATE["seen"] == []


@pytest.mark.parametrize(
    "tool,entity,args",
    [
        ("cw_procurement_get", "rmaTags", {}),
        ("cw_procurement_get", "rmaTags", {"id": 1, "parent_id": 2}),
        ("cw_procurement_list", "rmaTags", {"id": 1}),
        ("cw_procurement_list", "categories/subcategories", {}),
        ("cw_procurement_list", "categories/subcategories", {"id": 3}),
        ("cw_procurement_list", "pricingschedules/details/breaks", {"parent_id": 1}),
        ("cw_procurement_get", "catalog/quantityOnHand", {}),
        ("cw_procurement_get", "catalog/quantityOnHand", {"path_args": {"other": "x"}}),
        ("cw_procurement_get", "rmaTags", {"id": 0}),
        ("cw_procurement_get", "rmaTags", {"id": -4}),
        ("cw_procurement_get", "rmaTags", {"id": "1/../2"}),
        ("cw_procurement_get", "rmaTags", {"id": True}),
        ("cw_procurement_get", "rmaTags", {"id": 1.5}),
        ("cw_procurement_get", "rmaTags", {"id": 2**70}),
        ("cw_procurement_get", "catalog/quantityOnHand", {"path_args": {"catalogItemIdentifier": "../x"}}),
        ("cw_procurement_get", "catalog/quantityOnHand", {"path_args": {"catalogItemIdentifier": "a/b"}}),
        ("cw_procurement_get", "catalog/quantityOnHand", {"path_args": {"catalogItemIdentifier": "a?b"}}),
    ],
)
def test_wrong_ids_are_refused_without_a_request(mcp, creds, tool, entity, args):
    out = call(mcp, tool, entity=entity, **args)
    assert out["error"]["code"] == "invalid_argument" and STATE["seen"] == []


def test_identifier_with_odd_characters_is_encoded_in_one_segment(mcp, creds):
    reply(200, {"count": 1})
    out = call(mcp, "cw_procurement_get", entity="catalog/quantityOnHand", path_args={"catalogItemIdentifier": "a b&c"})
    assert "error" not in out
    assert "/catalog/a%20b%26c/quantityOnHand" in str(STATE["seen"][0].url)


def test_same_entity_is_a_different_operation_per_tool(mcp, creds):
    reply(200, [])
    call(mcp, "cw_procurement_list", entity="rmaTags")
    call(mcp, "cw_procurement_count", entity="rmaTags")
    reply(204)
    call(mcp, "cw_procurement_delete", entity="rmaTags", id=1)
    assert [(r.method, sent_path(r)) for r in STATE["seen"]] == [
        ("GET", "/procurement/rmaTags"), ("GET", "/procurement/rmaTags/count"), ("DELETE", "/procurement/rmaTags/1")]


def test_search_tool_posts_to_count_path(mcp, creds):
    reply(200, [])
    out = call(mcp, "cw_procurement_search", entity="invoicegrouping/count", body={"conditions": "id > 1", "orderBy": "id desc"})
    assert "error" not in out, out
    (req,) = STATE["seen"]
    assert req.method == "POST" and sent_path(req) == "/procurement/invoicegrouping/count"
    assert json.loads(req.content) == {"conditions": "id > 1", "orderBy": "id desc"}
    reply(200, [])
    out = call(mcp, "cw_procurement_search", entity="InvoiceGrouping/Count/")
    assert "error" not in out and STATE["seen"][-1].method == "POST"


def test_missing_credentials_are_reported_after_argument_checks(mcp):
    out = call(mcp, "cw_procurement_list", entity="rmaTags")
    assert out["error"]["code"] == "not_configured" and STATE["seen"] == []
    out = call(mcp, "cw_procurement_list", entity="rmaTags", conditions="unitCost > 1")
    assert out["error"]["code"] == "invalid_argument"


def test_describe_works_for_every_entity_without_a_request(mcp, creds):
    for name in sorted({D.tool_name(r) for r in ROWS}):
        listed = call(mcp, name, describe=True)
        assert listed["entities"]
        for e in listed["entities"]:
            out = call(mcp, name, describe=True, entity=e)
            assert "error" not in out, (name, e, out)
    assert STATE["seen"] == []


def test_describe_never_lists_withheld_fields(mcp, creds):
    for e in call(mcp, "cw_procurement_list", describe=True)["entities"]:
        out = call(mcp, "cw_procurement_list", describe=True, entity=e)
        rows = out.get("variants", [out])
        for r in rows:
            for f in r.get("fields", []):
                assert not GO.withheld(f, "procurement"), (e, f)


# ---- (b) withheld fields -------------------------------------------------------------------------------------------

COST_NAMES = ["calculatedCost", "cost", "extCost", "freightCost", "unitCost", "recurringCost", "wonCost", "margin",
              "markupPercentage", "markupFlag", "autoUpdateUnitCostFlag", "calculatedCostFlag", "disableCostUpdatesFlag",
              "serializedCostFlag", "customFields", "userDefinedFields"]


def test_allow_lists_of_procurement_records_hold_no_withheld_name():
    schemas = {r["rs"] for r in ROWS if r.get("rs")}
    bad = [(s, f) for s in schemas for f in GO.FIELDS.get(s, "").split() if GO.withheld(f, "procurement")]
    assert bad == []
    all_names = {f for s in schemas for f in GO.FIELDS.get(s, "").split()}
    assert not {n for n in COST_NAMES if n in all_names or n.lower() in {x.lower() for x in all_names}}


PROBES = ["unitCost > 1", "cost = 1", "extCost<1", "calculatedCost > 0", "freightCost > 0", "margin < 1", "markupPercentage = 1",
          "customFields/id = 1", "company/cost > 1", "product/unitCost > 1", "id > 0 and wonCost > 1", "(id > 0) or (UnitCost = 2)",
          "unitcost > 1", 'id in (1,2) and recurringCost > 1', "id > 0 and\tmargin>1", "markupFlag = true", "serializedCostFlag = true"]
CHAN = [("conditions", p) for p in PROBES[:8]] + [("orderBy", "unitCost desc"), ("orderBy", "id, margin"), ("fields", "id,unitCost"),
                                                  ("fields", "cost"), ("fields", "customFields"), ("fields", "id,markupPercentage")]
LISTS = [r for r in READS if r["kind"] == "list"]
GETS = [r for r in READS if r["kind"] == "get"]
COUNTS = [r for r in READS if r["kind"] == "count"]


@pytest.mark.parametrize("row", LISTS, ids=[key(r) for r in LISTS])
def test_list_refuses_withheld_names_in_every_channel(mcp, creds, row):
    for argname, val in CHAN:
        out = call(mcp, "cw_procurement_list", entity=row["entity"], **{argname: val}, **args_for(row))
        assert out["error"]["code"] == "invalid_argument", (argname, val, out)
    assert STATE["seen"] == []


@pytest.mark.parametrize("probe", PROBES)
def test_conditions_probe_variants_refused(mcp, creds, probe):
    for tool, e, a in (("cw_procurement_list", "purchaseorders/lineitems", {"parent_id": 1}),
                       ("cw_procurement_count", "purchaseorders/lineitems", {"parent_id": 1}),
                       ("cw_procurement_list", "products/components", {"parent_id": 1}),
                       ("cw_procurement_list", "catalog/components", {"parent_id": 1})):
        out = call(mcp, tool, entity=e, conditions=probe, **a)
        assert out["error"]["code"] == "invalid_argument", (tool, e, out)
    assert STATE["seen"] == []


@pytest.mark.parametrize("row", GETS, ids=[key(r) for r in GETS])
def test_get_refuses_withheld_fields(mcp, creds, row):
    for f in ("unitCost", "id,extCost", "customFields", "margin", "company/cost"):
        out = call(mcp, "cw_procurement_get", entity=row["entity"], fields=f, **args_for(row))
        assert out["error"]["code"] == "invalid_argument", (f, out)
    assert STATE["seen"] == []


@pytest.mark.parametrize("row", COUNTS, ids=[key(r) for r in COUNTS])
def test_count_refuses_withheld_conditions(mcp, creds, row):
    for p in ("unitCost > 1", "id > 0 and cost = 3", "customFields/id = 1", "markupPercentage > 0", "margin>0"):
        out = call(mcp, "cw_procurement_count", entity=row["entity"], conditions=p, **args_for(row))
        assert out["error"]["code"] == "invalid_argument", (p, out)
    assert STATE["seen"] == []


def test_search_body_refuses_withheld_names(mcp, creds):
    for body in ({"conditions": "unitCost > 1"}, {"orderBy": "cost desc"}, {"conditions": "id > 1 and margin < 3"},
                 {"conditions": "customFields/id = 1"}, {"childConditions": "x = 1"}, {"customFieldConditions": "x = 1"},
                 {"fields": "id,cost"}, {"conditions": "id>1", "pageSize": 5}, ["cost"], "cost > 1"):
        out = call(mcp, "cw_procurement_search", entity="invoicegrouping/count", body=body)
        assert out["error"]["code"] == "invalid_argument", (body, out)
    assert STATE["seen"] == []


def test_query_argument_cannot_smuggle_standard_or_custom_filters(mcp, creds):
    for q in ({"conditions": "unitCost > 1"}, {"customFieldConditions": "x=1"}, {"childConditions": "cost=1"},
              {"orderBy": "cost"}, {"fields": "cost"}, {"unknown": 1}):
        for tool, e, a in (("cw_procurement_list", "rmaTags", {}), ("cw_procurement_count", "rmaTags", {}),
                           ("cw_procurement_get", "rmaTags", {"id": 1})):
            out = call(mcp, tool, entity=e, query=q, **a)
            assert out["error"]["code"] == "invalid_argument", (q, out)
    assert STATE["seen"] == []


def test_a_legitimate_query_is_sent_whitelisted(mcp, creds):
    reply(200, [])
    out = call(mcp, "cw_procurement_list", entity="products/components", parent_id=3, conditions="id > 1 and quantity < 9",
               orderBy="id desc", fields="id,quantity")
    assert "error" not in out, out
    p = dict(STATE["seen"][0].url.params)
    assert p["fields"].split(",")[0] == "id" and "quantity" in p["fields"]
    assert p["orderBy"] == "id desc" and "customFieldConditions" not in p and "childConditions" not in p


def test_value_text_that_looks_like_a_withheld_name_is_not_a_field(mcp, creds):
    reply(200, [])
    out = call(mcp, "cw_procurement_list", entity="rmaTags", conditions='summary contains "unitCost"')
    assert "error" not in out, out


DIRTY = {
    "id": 7, "name": "keep", "quantity": 2, "unitPrice": 10, "price": 12, "extPrice": 24, "vendorSku": "V1",
    "calculatedCost": 1, "cost": 2, "extCost": 3, "freightCost": 4, "unitCost": 5, "recurringCost": 6, "wonCost": 7,
    "margin": 8, "markupPercentage": 9, "markupFlag": True, "autoUpdateUnitCostFlag": True, "calculatedCostFlag": True,
    "disableCostUpdatesFlag": True, "serializedCostFlag": True, "customFields": [{"id": 1, "value": "s"}],
    "userDefinedFields": {"a": 1}, "UnitCost": 5, "EXTCOST": 3, "hourlyRate": 99, "billingRate": 5,
    "product": {"id": 3, "name": "p", "unitCost": 5, "cost": 1, "customFields": [1]},
    "lines": [{"id": 1, "extCost": 4, "unitPrice": 3}], "_info": {"lastUpdated": "x", "cost_href": "u", "other_href": "z"},
}
SECRET_KEYS = {k.lower() for k in COST_NAMES} | {"hourlyrate", "billingrate", "cost_href", "other_href"}


def all_keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from all_keys(v)
    elif isinstance(o, list):
        for v in o:
            yield from all_keys(v)


def test_answers_never_carry_withheld_keys(mcp, creds):
    cases = [("cw_procurement_list", "products/components", {"parent_id": 1}, [DIRTY, DIRTY]),
             ("cw_procurement_get", "purchaseorders/lineitems", {"parent_id": 1, "id": 7}, DIRTY),
             ("cw_procurement_get", "catalog/components", {"parent_id": 1, "id": 7}, DIRTY),
             ("cw_procurement_search", "invoicegrouping/count", {}, [DIRTY]),
             ("cw_procurement_create", "purchaseorders/lineitems", {"parent_id": 1, "body": {"quantity": 1}}, DIRTY),
             ("cw_procurement_update", "rmaTags", {"id": 1, "body": [{"op": "replace", "path": "/summary", "value": "a"}]}, DIRTY),
             ("cw_procurement_replace", "rmaTags", {"id": 1, "body": {"summary": "a"}}, DIRTY)]
    for tool, e, a, data in cases:
        reply(200, data)
        out = call(mcp, tool, entity=e, **a)
        assert "error" not in out, (tool, out)
        keys = {k.lower() for k in all_keys(out)}
        assert not (keys & SECRET_KEYS), (tool, keys & SECRET_KEYS)
        item = out["items"][0] if "items" in out else out.get("step1", out)
        assert item.get("unitPrice") == 10 and item.get("name") == "keep", (tool, item)


def test_cost_fields_in_a_write_body_are_refused_before_sending(mcp, creds):
    # The audit allowed writing cost fields; the dispatcher refuses them. Either way the answer must not carry them.
    out = call(mcp, "cw_procurement_create", entity="purchaseorders/lineitems", parent_id=1, body={"unitCost": 99})
    assert out["error"]["code"] == "invalid_argument" and STATE["seen"] == []


# ---- (c) write once ------------------------------------------------------------------------------------------------

WRITE_CASES = [
    ("cw_procurement_create", {"entity": "rmaTags", "body": {"summary": "x"}}),
    ("cw_procurement_update", {"entity": "rmaTags", "id": 4, "body": [{"op": "replace", "path": "/summary", "value": "x"}]}),
    ("cw_procurement_replace", {"entity": "rmaTags", "id": 4, "body": {"summary": "x"}}),
    ("cw_procurement_action", {"entity": "products/detach", "id": 4, "body": {"summary": "x"}}),
    ("cw_procurement_delete", {"entity": "rmaTags", "id": 4}),
]
WIDS = [t.rsplit("_", 1)[1] for t, _ in WRITE_CASES]


def unclear_ok(out):
    e = out["error"]
    assert e["retryable"] is False and "may already" in e["message"], out
    assert "Check in ConnectWise" in e["message"], out


@pytest.mark.parametrize("tool,args", WRITE_CASES, ids=WIDS)
@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 599])
def test_write_5xx_is_unclear_and_sent_once(mcp, creds, tool, args, status):
    reply(status, {"message": "boom"})
    unclear_ok(call(mcp, tool, **args))
    assert len(STATE["seen"]) == 1


@pytest.mark.parametrize("tool,args", WRITE_CASES, ids=WIDS)
@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.RemoteProtocolError("closed"), httpx.ReadError("r"),
                                 httpx.WriteTimeout("w")], ids=lambda e: type(e).__name__)
def test_write_timeout_or_disconnect_is_unclear_and_sent_once(mcp, creds, tool, args, exc):
    STATE["respond"] = lambda r: exc
    unclear_ok(call(mcp, tool, **args))
    assert len(STATE["seen"]) == 1


@pytest.mark.parametrize("tool,args", WRITE_CASES, ids=WIDS)
def test_write_connect_error_says_nothing_was_sent(mcp, creds, tool, args):
    STATE["respond"] = lambda r: httpx.ConnectError("no route")
    out = call(mcp, tool, **args)
    assert out["error"]["retryable"] is False and "Nothing was sent" in out["error"]["message"]


@pytest.mark.parametrize("tool,args", WRITE_CASES, ids=WIDS)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_write_redirect_is_not_followed_and_is_unclear(mcp, creds, tool, args, status):
    reply(status, headers={"location": "https://other.example.com/x"})
    unclear_ok(call(mcp, tool, **args))
    assert len(STATE["seen"]) == 1


@pytest.mark.parametrize("tool,args", WRITE_CASES, ids=WIDS)
def test_write_429_was_not_executed_and_is_retryable(mcp, creds, tool, args):
    reply(429, {"message": "slow down"}, headers={"retry-after": "1"})
    out = call(mcp, tool, **args)
    assert out["error"]["code"] == "rate_limited" and out["error"]["retryable"] is True
    assert "Nothing was changed" in out["error"]["message"] and "may already" not in out["error"]["message"]
    assert len(STATE["seen"]) == 1


@pytest.mark.parametrize("tool,args", [c for c in WRITE_CASES if "delete" not in c[0]], ids=[w for w in WIDS if w != "delete"])
@pytest.mark.parametrize("content", [b"", b"  ", b"null", b'""'], ids=["empty", "blank", "null", "emptystr"])
def test_write_200_without_a_record_is_unclear(mcp, creds, tool, args, content):
    reply(200, content=content)
    unclear_ok(call(mcp, tool, **args))
    assert len(STATE["seen"]) == 1


def test_write_200_with_html_body_is_unclear(mcp, creds):
    reply(200, content=b"<html>login</html>", headers={"content-type": "text/html"})
    unclear_ok(call(mcp, "cw_procurement_create", entity="rmaTags", body={"summary": "x"}))


@pytest.mark.parametrize("tool,args", WRITE_CASES, ids=WIDS)
@pytest.mark.parametrize("status,msg", [(400, "Summary is required"), (401, "bad key"), (403, "No permission to Procurement"),
                                        (404, "Record not found"), (409, "Conflict with PO 5"), (422, "Invalid status")])
def test_write_4xx_gives_the_vendor_reason_and_is_not_unclear(mcp, creds, tool, args, status, msg):
    reply(status, {"code": "X", "message": msg})
    out = call(mcp, tool, **args)
    assert msg in out["error"]["message"] or status in (401, 403, 404), out
    assert "may already" not in out["error"]["message"], out
    assert out["error"]["retryable"] is False
    assert len(STATE["seen"]) == 1


def test_write_4xx_does_not_echo_credentials(mcp, creds):
    reply(400, {"message": "bad YOUR_PRIVATE_KEY and YOUR_PUBLIC_KEY and YOUR_CLIENT_ID"})
    out = call(mcp, "cw_procurement_create", entity="rmaTags", body={"summary": "x"})
    text = json.dumps(out)
    assert "YOUR_PRIVATE_KEY" not in text and "YOUR_PUBLIC_KEY" not in text and "YOUR_CLIENT_ID" not in text


@pytest.mark.parametrize("tool,args", WRITE_CASES, ids=WIDS)
def test_write_success_sends_one_request_with_the_body(mcp, creds, tool, args):
    reply(204) if "delete" in tool else reply(200, {"id": 4, "summary": "x"})
    out = call(mcp, tool, **args)
    assert "error" not in out, out
    (req,) = STATE["seen"]
    if "body" in args:
        assert json.loads(req.content) == args["body"]
    else:
        assert req.content == b""
    assert req.method == {"create": "POST", "update": "PATCH", "replace": "PUT", "action": "POST", "delete": "DELETE"}[tool.rsplit("_", 1)[1]]


@pytest.mark.parametrize("tool,args", WRITE_CASES, ids=WIDS)
def test_write_error_after_a_204_to_a_record_write_is_not_retried(mcp, creds, tool, args):
    # a 204 on a write that should answer with a record is accepted as done (no retry); only ok=True is returned
    reply(204)
    out = call(mcp, tool, **args)
    assert out == {"ok": True} and len(STATE["seen"]) == 1


@pytest.mark.parametrize("tool,args", [
    ("cw_procurement_create", {"entity": "rmaTags", "body": [1]}),
    ("cw_procurement_create", {"entity": "rmaTags", "body": "x"}),
    ("cw_procurement_create", {"entity": "rmaTags"}),
    ("cw_procurement_update", {"entity": "rmaTags", "id": 1, "body": {"a": 1}}),
    ("cw_procurement_update", {"entity": "rmaTags", "id": 1, "body": []}),
    ("cw_procurement_update", {"entity": "rmaTags", "id": 1, "body": [{"op": "move", "path": "/a", "value": 1}]}),
    ("cw_procurement_update", {"entity": "rmaTags", "id": 1, "body": [{"op": "replace", "path": "/a"}]}),
    ("cw_procurement_update", {"entity": "rmaTags", "id": 1, "body": [{"op": "replace", "path": "/a", "value": 1, "x": 1}]}),
    ("cw_procurement_replace", {"entity": "rmaTags", "id": 1, "body": [{}]}),
    ("cw_procurement_replace", {"entity": "rmaTags", "body": {"a": 1}}),
    ("cw_procurement_delete", {"entity": "rmaTags"}),
    ("cw_procurement_delete", {"entity": "rmaTags", "id": 1, "body": {"a": 1}}),
    ("cw_procurement_delete", {"entity": "rmaTags", "id": 1, "query": {"conditions": "x=1"}}),
    ("cw_procurement_action", {"entity": "products/detach", "id": 1}),
    ("cw_procurement_action", {"entity": "rmaTags", "body": {}}),
], ids=lambda x: x if isinstance(x, str) else None)
def test_bad_write_arguments_are_refused_without_a_request(mcp, creds, tool, args):
    out = call(mcp, tool, **args)
    assert out["error"]["code"] == "invalid_argument" and STATE["seen"] == []


def test_every_write_row_is_sent_exactly_once_on_5xx(mcp, creds):
    STATE["respond"] = lambda r: httpx.Response(503)
    for row in WRITES:
        STATE["seen"] = []
        unclear_ok(call(mcp, D.tool_name(row), entity=row["entity"], **payload_for(row)))
        assert len(STATE["seen"]) == 1, key(row)


def test_bulk_delete_and_lineitem_delete_by_query_id(mcp, creds):
    reply(204)
    out = call(mcp, "cw_procurement_delete", entity="purchaseorders/lineitems", parent_id=3, query={"id": 9})
    assert "error" not in out, out
    (req,) = STATE["seen"]
    assert req.method == "DELETE" and sent_path(req) == "/procurement/purchaseorders/3/lineitems" and req.url.params["id"] == "9"


def test_delete_tool_is_annotated_destructive_and_not_read_only(mcp):
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    for n in ("cw_procurement_delete", "cw_procurement_replace", "cw_procurement_update"):
        assert tools[n].annotations.destructiveHint is True and tools[n].annotations.readOnlyHint is False
    for n in ("cw_procurement_list", "cw_procurement_get", "cw_procurement_count", "cw_procurement_search"):
        assert tools[n].annotations.readOnlyHint is True


# ---- (d) non-registered classes, gating -----------------------------------------------------------------------------


ALL_TOOLS = {f"cw_procurement_{k}" for k in ("list", "get", "count", "search", "create", "update", "replace", "action", "delete")}


def test_default_served_registers_every_class_and_gates_them():
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, ops=ROWS, fields=GO.FIELDS, transport=httpx.MockTransport(_upstream))
    assert D.SERVED == ("read", "restricted_read", "write", "high_risk")
    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert names == ALL_TOOLS
    for t in mcp._tool_manager.list_tools():
        assert t.meta["requiresExplicitGrant"] is True and t.description.endswith(MARK)


@pytest.mark.parametrize("name", sorted(ALL_TOOLS))
async def test_every_tool_is_unlisted_and_unknown_without_the_header(name, gate, creds):
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, ops=ROWS, fields=GO.FIELDS, transport=httpx.MockTransport(_upstream))
    assert await gate.listed(mcp) == {}
    assert name in await gate.listed(mcp, opened=True)
    missing = await gate.called(mcp, "cw_procurement_nothing", {"entity": "rmaTags", "id": 1})
    got = await gate.called(mcp, name, {"entity": "rmaTags", "id": 1})
    assert got.isError and got.content[0].text == missing.content[0].text.replace("cw_procurement_nothing", name)
    assert STATE["seen"] == []


@pytest.mark.parametrize("name", ["cw_procurement_delete_high_risk", "cw_procurement_list_restricted", "cw_procurement_get_restricted",
                                  "cw_procurement_upload", "cw_procurement_download", "cw_procurement_action_high_risk"])
async def test_tools_that_do_not_exist_are_unknown_even_with_the_header(name, gate, creds):
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, ops=ROWS, fields=GO.FIELDS, transport=httpx.MockTransport(_upstream))
    assert name not in {t.name for t in mcp._tool_manager.list_tools()}
    for opened in (False, True):
        got = await gate.called(mcp, name, {"entity": "rmaTags", "id": 1}, opened=opened)
        assert got.isError and "Unknown tool" in got.content[0].text
    assert STATE["seen"] == []


def test_full_served_set_has_no_restricted_or_high_risk_variant_for_procurement():
    names = {t.name for t in make_mcp()._tool_manager.list_tools()}
    assert names == {f"cw_procurement_{k}" for k in ("list", "get", "count", "search", "create", "update", "replace", "action", "delete")}


def test_without_grant_every_tool_answers_unauthorized(creds):
    mcp = make_mcp(grant=lambda _n: False)
    for t in mcp._tool_manager.list_tools():
        out = call(mcp, t.name, entity="rmaTags")
        assert out["error"]["code"] == "unauthorized", t.name
    assert STATE["seen"] == []


def test_no_check_grant_registers_nothing():
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=None, ops=ROWS, fields=GO.FIELDS)
    assert mcp._tool_manager.list_tools() == []


def test_excluded_and_covered_operations_are_absent():
    paths = {(r["method"], r["path"]) for r in ROWS}
    assert ("PATCH", "/procurement/catalog/{parentId}/vendors/{id}{id}") not in paths
    assert not [p for _, p in paths if "{id}{id}" in p]
    for covered in ("/procurement/catalog", "/procurement/catalog/{id}", "/procurement/products", "/procurement/products/{id}",
                    "/procurement/purchaseorders", "/procurement/purchaseorders/{id}"):
        assert ("GET", covered) not in paths, covered
    assert all(r["path"].startswith("/procurement/") for r in ROWS)


@pytest.mark.parametrize("entity", ["catalog", "products", "purchaseorders", "adjustments/details", "system/members", "tickets",
                                    "catalog/{id}/vendors/{id}"])
def test_covered_or_foreign_entities_are_unknown_to_plain_tools(mcp, creds, entity):
    out = call(mcp, "cw_procurement_get", entity=entity, id=1)
    assert out["error"]["code"] == "invalid_argument" and STATE["seen"] == []


def test_description_lists_entities_and_stays_small(mcp):
    for t in mcp._tool_manager.list_tools():
        assert len(t.description) < 8000
    d = {t.name: t.description for t in mcp._tool_manager.list_tools()}
    assert "rmaTags" in d["cw_procurement_list"] and "changeorders" in d["cw_procurement_count"]


# ---- (e) paging text -----------------------------------------------------------------------------------------------


def rows_n(n, start=1):
    return [{"id": i, "summary": "s"} for i in range(start, start + n)]


def test_list_default_page_size_and_cap(mcp, creds):
    reply(200, rows_n(1))
    call(mcp, "cw_procurement_list", entity="rmaTags")
    p = STATE["seen"][0].url.params
    assert p["pageSize"] == "25" and p["page"] == "1"
    call(mcp, "cw_procurement_list", entity="rmaTags", pageSize=5000)
    assert STATE["seen"][1].url.params["pageSize"] == "50"


def test_link_next_header_gives_the_next_page_text(mcp, creds):
    reply(200, rows_n(2), headers={"link": '<https://x.example.com/a?page=4>; rel="next"'})
    out = call(mcp, "cw_procurement_list", entity="rmaTags", page=3, pageSize=2)
    assert out["has_more"] is True and out["page"] == 3 and out["count"] == 2
    assert "page=4" in out["next"] and "pageSize=2" in out["next"]


def test_no_next_link_means_no_more(mcp, creds):
    reply(200, rows_n(2), headers={"link": '<https://x.example.com/a?page=1>; rel="prev"'})
    out = call(mcp, "cw_procurement_list", entity="rmaTags", page=2, pageSize=2)
    assert out["has_more"] is False and "next" not in out


def test_full_page_without_link_header_is_assumed_to_have_more(mcp, creds):
    reply(200, rows_n(3))
    out = call(mcp, "cw_procurement_list", entity="rmaTags", pageSize=3)
    assert out["has_more"] is True and "page=2" in out["next"]
    reply(200, rows_n(2))
    out = call(mcp, "cw_procurement_list", entity="rmaTags", pageSize=3)
    assert out["has_more"] is False and "next" not in out


def test_cursor_paging_points_at_the_last_id(mcp, creds):
    reply(200, rows_n(3, start=10), headers={"link": '<https://x.example.com/a?pageId=12>; rel="next"'})
    out = call(mcp, "cw_procurement_list", entity="rmaTags", pageId=9, pageSize=3)
    assert dict(STATE["seen"][0].url.params)["pageId"] == "9" and "page" not in STATE["seen"][0].url.params
    assert out["has_more"] is True and "pageId=12" in out["next"] and "page_id" in out


def test_big_rows_are_cut_and_the_text_says_how_to_continue(mcp, creds):
    big = [{"id": i, "summary": "y" * 900, "description": "z" * 900} for i in range(1, 51)]
    reply(200, big, headers={"link": '<https://x.example.com/a?page=2>; rel="next"'})
    out = call(mcp, "cw_procurement_list", entity="rmaTags", pageSize=50)
    assert out["truncated"] is True and out["has_more"] is True and out["count"] < 50
    n = out["count"]
    assert f"pageSize={n}" in out["next"] and "page=" in out["next"]
    assert len(json.dumps(out)) <= D.MAX_CHARS + 200


def test_cut_page_resumes_exactly_where_it_stopped(mcp, creds):
    big = [{"id": i, "summary": "y" * 900, "description": "z" * 900} for i in range(1, 51)]
    reply(200, big)
    out = call(mcp, "cw_procurement_list", entity="rmaTags", page=2, pageSize=50)
    n = out["count"]
    m = re.search(r"page=(\d+) and pageSize=(\d+)", out["next"])
    npage, nsize = int(m.group(1)), int(m.group(2))
    # the next request must start at row index 100 + n
    assert (npage - 1) * nsize == 50 + n, (n, out["next"])


@pytest.mark.parametrize("bad", [0, -1, "abc", True, 1.5, 2**70, "1; drop", [1]])
def test_bad_paging_values_are_refused(mcp, creds, bad):
    for k in ("page", "pageSize", "pageId"):
        out = call(mcp, "cw_procurement_list", entity="rmaTags", **{k: bad})
        assert out["error"]["code"] == "invalid_argument", (k, bad, out)
    assert STATE["seen"] == []


def test_204_and_empty_list_answers(mcp, creds):
    reply(204)
    assert call(mcp, "cw_procurement_list", entity="rmaTags") == {"items": [], "count": 0, "has_more": False}
    reply(200, [])
    out = call(mcp, "cw_procurement_list", entity="rmaTags")
    assert out["items"] == [] and out["has_more"] is False


def test_count_answer_and_conditions_pass_through(mcp, creds):
    reply(200, {"count": 12})
    out = call(mcp, "cw_procurement_count", entity="rmaTags", conditions="id > 3")
    assert out == {"count": 12}
    assert STATE["seen"][0].url.params["conditions"] == "id > 3"


def test_read_errors_say_retry_for_429_and_5xx(mcp, creds):
    reply(500)
    out = call(mcp, "cw_procurement_list", entity="rmaTags")
    assert out["error"]["retryable"] is True
    reply(404, {"message": "gone"})
    out = call(mcp, "cw_procurement_get", entity="rmaTags", id=99)
    assert out["error"]["code"] == "not_found" and out["error"]["retryable"] is False
    reply(302, headers={"location": "https://other.example.com"})
    out = call(mcp, "cw_procurement_list", entity="rmaTags")
    assert out["error"]["retryable"] is False and len(STATE["seen"]) >= 3


@pytest.mark.parametrize("body", [{"UnitCost": 1}, {"product": {"cost": 1}}, {"lines": [{"extCost": 1}]}, {"customFields": []},
                                  {"markupPercentage": 5}, {"margin": 1}])
def test_withheld_names_in_create_bodies_are_refused(mcp, creds, body):
    out = call(mcp, "cw_procurement_create", entity="purchaseorders/lineitems", parent_id=1, body=body)
    assert out["error"]["code"] == "invalid_argument" and STATE["seen"] == []


@pytest.mark.parametrize("path", ["/unitCost", "/product/cost", "/customFields/0", "/UnitCost", "/extCost"])
def test_withheld_names_in_patch_paths_are_refused(mcp, creds, path):
    out = call(mcp, "cw_procurement_update", entity="purchaseorders/lineitems", parent_id=1, id=2,
               body=[{"op": "replace", "path": path, "value": 1}])
    assert out["error"]["code"] == "invalid_argument" and STATE["seen"] == []
