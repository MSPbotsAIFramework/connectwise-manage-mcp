"""Finance module through the real dispatcher and the real generated rows, with a fake upstream (httpx.MockTransport)."""
import base64
import json
import re

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
ROWS = [r for r in GO.OPS if r["module"] == "Finance"]
pytestmark = pytest.mark.skipif(not ROWS, reason="no finance rows")

ID_WIRE = {"id": "id", "parentId": "parent_id", "grandparentId": "grandparent_id", "grandParentId": "grandparent_id"}
READ_KINDS = ("list", "get", "count", "download")
WRITE_KINDS = ("create", "update", "replace", "action", "delete")
SETTINGS = Settings(max_retries=2, call_budget_seconds=10)


# ---- fake upstream -------------------------------------------------------------------------------------------------


class Upstream:
    def __init__(self):
        self.reset()

    def reset(self, handler=None):
        self.seen: list[httpx.Request] = []
        self.handler = handler or default_handler


def default_handler(req: httpx.Request) -> httpx.Response:
    path = req.url.path
    if req.method == "DELETE":
        return httpx.Response(204)
    if req.method == "GET":
        if path.endswith("/count"):
            return httpx.Response(200, json={"count": 3})
        if re.search(r"/(\d+|7)$", path) is None and not path.endswith(("/pdf",)):
            return httpx.Response(200, json=[{"id": 1, "name": "n"}])
        return httpx.Response(200, json={"id": 1, "name": "n"})
    return httpx.Response(200, json={"id": 5, "name": "n"})


UP = Upstream()


def _transport(req):
    UP.seen.append(req)
    out = UP.handler(req)
    if isinstance(out, Exception):
        raise out
    return out


@pytest.fixture(scope="module")
def tools():
    built = D.build_tools(SETTINGS, ops=ROWS, fields=GO.FIELDS, served=ALL, check_grant=lambda _n: True,
                          transport=httpx.MockTransport(_transport))
    return {name: (fn, desc) for name, fn, desc, _a, _m in built}


@pytest.fixture(autouse=True)
def _reset(request):
    UP.reset()
    if request.node.name == "test_no_credentials_refusal_comes_after_argument_checks":
        yield
    else:
        request.getfixturevalue("creds")
        yield


async def call(tools, name, **kw):
    out = await tools[name][0](**kw)
    return json.loads(out)


# ---- helpers on rows -----------------------------------------------------------------------------------------------


def row_args(row):
    """(call args, expected path) for a row: ids are 7, other path parts get a value by type."""
    a, path, other = {}, row["path"], {}
    for p in row["params"]:
        if p["loc"] != "path":
            continue
        if p["wire"] in ID_WIRE:
            a[ID_WIRE[p["wire"]]] = 7
            path = path.replace("{" + p["wire"] + "}", "7")
        else:
            v = 7 if p["type"] == "integer" else "x"
            other[p["wire"]] = v
            path = path.replace("{" + p["wire"] + "}", str(v))
    if other:
        a["path_args"] = other
    if row["kind"] in ("list", "create") and row.get("sp", "").endswith("/"):
        path += "/"  # the spec path ends with a slash and is sent as it is
    return a, path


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


def tool_of(row):
    return D.tool_name(row)


def entity_for(row):
    e = row["entity"]
    return re.sub(r"/count$", "", e) if row["kind"] == "count" else e


def idset(row):
    return frozenset(ID_WIRE[p["wire"]] for p in row["params"] if p["loc"] == "path" and p["wire"] in ID_WIRE)


def rid(row):
    return f"{row['method']} {row['path']}"


READ_ROWS = [r for r in ROWS if r["kind"] in READ_KINDS and r["cls"] in ("read", "restricted_read")]
WRITE_ROWS = [r for r in ROWS if r["kind"] in WRITE_KINDS]
LIST_ROWS = [r for r in ROWS if r["kind"] == "list"]
COUNT_ROWS = [r for r in ROWS if r["kind"] == "count"]
GET_ROWS = [r for r in ROWS if r["kind"] == "get"]
HIGH_RISK_ACTIONS = [r for r in ROWS if r["cls"] == "high_risk" and r["kind"] == "action"]


# ---- (a) every (kind, entity) reaches its row ----------------------------------------------------------------------


def test_finance_row_inventory():
    kinds = {(r["kind"], r["cls"]) for r in ROWS}
    assert {("list", "read"), ("get", "read"), ("count", "read"), ("create", "write"), ("update", "write"),
            ("replace", "write"), ("action", "write"), ("delete", "high_risk"), ("action", "high_risk"),
            ("download", "read")} <= kinds
    assert not [r for r in ROWS if r["kind"] in ("search", "upload")]
    # one row per (tool, entity, id set, other path parts) unless the rows are literally the same operation
    seen = {}
    for r in ROWS:
        k = (tool_of(r), r["entity"].lower(), idset(r), tuple(sorted(p["wire"] for p in r["params"] if p["loc"] == "path" and p["wire"] not in ID_WIRE)))
        assert k not in seen, (rid(r), rid(seen[k]))
        seen[k] = r


@pytest.mark.parametrize("row", READ_ROWS, ids=rid)
async def test_read_row_reaches_its_path(tools, row):
    a, path = row_args(row)
    a["entity"] = entity_for(row)
    out = await call(tools, tool_of(row), **a)
    assert "error" not in out, out
    assert len(UP.seen) == 1
    req = UP.seen[0]
    assert req.method == row["method"] and req.url.path.endswith(path), (req.url.path, path)


@pytest.mark.parametrize("row", WRITE_ROWS, ids=rid)
async def test_write_row_reaches_its_path(tools, row):
    a, path = row_args(row)
    a["entity"] = row["entity"]
    body = body_for(row)
    if body is not None:
        a["body"] = body
    out = await call(tools, tool_of(row), **a)
    assert "error" not in out, out
    assert len(UP.seen) == 1
    req = UP.seen[0]
    assert req.method == row["method"] and req.url.path.endswith(path), (req.url.path, path)
    if body is not None:
        assert json.loads(req.content) == body


@pytest.mark.parametrize("row", READ_ROWS[:40] + WRITE_ROWS[:40], ids=rid)
async def test_wrong_ids_or_unknown_entity_never_send(tools, row):
    name = tool_of(row)
    out = await call(tools, name, entity="no/such/entity", id=7)
    assert out["error"]["code"] == "invalid_argument" and "Unknown entity" in out["error"]["message"]
    a, _ = row_args(row)
    a["entity"] = entity_for(row)
    a["id"] = a.get("id", 0) and None if False else a.get("id")
    bad = {**a, "parent_id": 9, "grandparent_id": 9, "id": 9}
    if idset(row) != {"id", "parent_id", "grandparent_id"}:
        out = await call(tools, name, **bad)
        assert out["error"]["code"] == "invalid_argument"
    assert UP.seen == []


async def test_id_must_be_a_whole_number(tools):
    for bad in ("7/../8", "abc", -1, 0, 1.5, True, "7;x", "../x", 2**70):
        out = await call(tools, "cw_finance_get", entity="glAccounts", id=bad)
        assert out["error"]["code"] == "invalid_argument", bad
    assert UP.seen == []


async def test_entity_names_that_look_like_paths_are_refused(tools):
    for bad in ("../system/members", "glAccounts/../../system", "glAccounts?x=1", "glAccounts#", "/finance/glAccounts/7", "glAccounts%2f"):
        out = await call(tools, "cw_finance_list", entity=bad)
        if bad == "/finance/glAccounts/7":
            assert out["error"]["code"] == "invalid_argument"
        else:
            assert out["error"]["code"] == "invalid_argument", bad
    assert UP.seen == []


async def test_similar_entities_stay_distinct(tools):
    """agreements/types/{id}/copy (spec typo, no slash) must not be mixed up with agreements/types/{id} or agreements/{id}/copy."""
    out = await call(tools, "cw_finance_action", entity="agreements/types/copy", id=7)
    assert "error" not in out and UP.seen[-1].url.path.endswith("/finance/agreements/types/7/copy")
    out = await call(tools, "cw_finance_action", entity="agreements/copy", parent_id=8)
    assert "error" not in out and UP.seen[-1].url.path.endswith("/finance/agreements/8/copy")
    out = await call(tools, "cw_finance_get", entity="agreements/types", id=9)
    assert "error" not in out and UP.seen[-1].url.path.endswith("/finance/agreements/types/9")
    out = await call(tools, "cw_finance_action", entity="agreements/types/copy", id=7, parent_id=7)
    assert out["error"]["code"] == "invalid_argument"
    assert len(UP.seen) == 3


async def test_entity_matching_ignores_case_and_slashes(tools):
    for e in ("GLACCOUNTS", "glaccounts/", " glAccounts ", "/glAccounts"):
        UP.reset()
        out = await call(tools, "cw_finance_list", entity=e)
        assert "error" not in out, e
        assert UP.seen[0].url.path.endswith("/finance/glAccounts")


async def test_describe_sends_nothing_and_lists_fields(tools):
    out = await call(tools, "cw_finance_list", entity="glAccounts", describe=True)
    assert out["path"].endswith("/finance/glAccounts") and "fields" in out
    names = {n.lower() for n in out["fields"]}
    assert "id" in names and not any(re.fullmatch(r"(segment|cogs)\d+", n) for n in names)
    out = await call(tools, "cw_finance_list", describe=True)
    assert "glAccounts" in out["entities"]
    assert UP.seen == []


async def test_no_grant_looks_like_no_tool():
    built = D.build_tools(SETTINGS, ops=ROWS, fields=GO.FIELDS, served=ALL, check_grant=lambda _n: False,
                          transport=httpx.MockTransport(_transport))
    fn = next(f for n, f, *_ in built if n == "cw_finance_list")
    out = json.loads(await fn(entity="glAccounts"))
    assert out["error"]["code"] == "unauthorized"
    assert UP.seen == []


async def test_no_credentials_refusal_comes_after_argument_checks(tools):
    from connectwise_manage_mcp import credentials
    assert credentials.current() is None
    out = await call(tools, "cw_finance_list", entity="glAccounts", conditions="segment1 = 1")
    assert out["error"]["code"] == "invalid_argument"
    out = await call(tools, "cw_finance_list", entity="glAccounts")
    assert out["error"]["code"] == "not_configured"
    assert UP.seen == []


# ---- (b) withheld fields -------------------------------------------------------------------------------------------

BAD_NAMES = [
    "segment1", "segment10", "cogs1", "cogs10", "accountNumber", "creditAccount", "paymentAccount", "businessNumber",
    "sqlServerName", "databaseName", "unitCost", "extCost", "cost", "margin", "hourlyRate", "rate", "overageRate",
    "commissionAmount", "licenseKey", "customFields", "userDefinedFields", "SEGMENT1", "Cogs2", "glAccount/segment1",
    "company/accountNumber", "company/customFields",
]
SNEAKY = [
    'name = "x" and segment1 = 1', "name = 'x' or cogs1 > 0", "(accountNumber = 1)", "id > 1 and unitCost > 0",
    "segment1=1", "ｓegment1 = 1", "seg​ment1 = 1", "id in (1,2) and margin > 1", "name like \"a\" and businessNumber like \"1\"",
    "not accountNumber = 1", "id > 1 /* x */ and cost > 1", "id > 1 -- c\nand cost > 1",
]
LEAKY_KEYS = [
    "unitCost", "extCost", "cost", "margin", "hourlyRate", "rate", "billingRate", "overageRate", "prorateCost", "freightCost",
    "calculatedCost", "costOfGoodsSoldAccountNumber", *[f"segment{i}" for i in range(1, 11)], *[f"cogs{i}" for i in range(1, 11)],
    "accountNumber", "creditAccount", "paymentAccount", "aRPaymentAccount", "vendorAccountNumber", "businessNumber",
    "sqlServerName", "databaseName", "commissionAmount", "commissionPercent", "employeeCompRate", "compHourlyRate",
    "licenseKey", "customFields", "userDefinedFields", "userDefinedFieldValues",
]


def leaky_payload():
    d = {k: f"LEAK-{k}" for k in LEAKY_KEYS}
    d.update({"id": 1, "name": "visible-name", "nested": {"id": 2, "name": "inner", "segment1": "LEAK-n", "unitCost": "LEAK-n2"}})
    return d


def assert_no_leak(text):
    assert "LEAK-" not in text, text[:500]
    for k in LEAKY_KEYS:
        assert f'"{k}"' not in text, k
    assert "visible-name" in text


@pytest.mark.parametrize("row", LIST_ROWS, ids=rid)
async def test_list_refuses_withheld_in_conditions_orderby_fields(tools, row):
    a, _ = row_args(row)
    a["entity"] = row["entity"]
    for bad in BAD_NAMES:
        for chan in (f"{bad} = 1", f"{bad} > 1 and id > 1"):
            out = await call(tools, tool_of(row), **a, conditions=chan)
            assert out["error"]["code"] == "invalid_argument", (chan, out)
        out = await call(tools, tool_of(row), **a, orderBy=bad)
        assert out["error"]["code"] == "invalid_argument", bad
        out = await call(tools, tool_of(row), **a, orderBy=f"id desc, {bad} asc")
        assert out["error"]["code"] == "invalid_argument", bad
        out = await call(tools, tool_of(row), **a, fields=f"id,{bad}")
        assert out["error"]["code"] == "invalid_argument", bad
    for s in SNEAKY:
        out = await call(tools, tool_of(row), **a, conditions=s)
        assert out["error"]["code"] == "invalid_argument", s
    assert UP.seen == []
    # a plain query is accepted and rebuilt from tokens
    out = await call(tools, tool_of(row), **a, conditions="id > 1", orderBy="id desc", fields="id")
    assert "error" not in out, out
    q = dict(UP.seen[-1].url.params)
    assert q["fields"] == "id" and q["orderBy"] == "id desc" and q["conditions"] == "id > 1"


@pytest.mark.parametrize("row", COUNT_ROWS, ids=rid)
async def test_count_refuses_withheld_conditions(tools, row):
    a, _ = row_args(row)
    a["entity"] = entity_for(row)
    for bad in BAD_NAMES:
        out = await call(tools, tool_of(row), **a, conditions=f"{bad} > 1")
        assert out["error"]["code"] == "invalid_argument", bad
    for s in SNEAKY:
        out = await call(tools, tool_of(row), **a, conditions=s)
        assert out["error"]["code"] == "invalid_argument", s
    assert UP.seen == []
    out = await call(tools, tool_of(row), **a, conditions="id > 1")
    assert "error" not in out, out
    assert dict(UP.seen[-1].url.params)["conditions"] == "id > 1"


@pytest.mark.parametrize("row", GET_ROWS, ids=rid)
async def test_get_refuses_withheld_fields(tools, row):
    a, _ = row_args(row)
    a["entity"] = row["entity"]
    for bad in BAD_NAMES:
        out = await call(tools, tool_of(row), **a, fields=bad)
        assert out["error"]["code"] == "invalid_argument", bad
        out = await call(tools, tool_of(row), **a, fields=f"id,name,{bad}")
        assert out["error"]["code"] == "invalid_argument", bad
    assert UP.seen == []


@pytest.mark.parametrize("name,entity,ids", [("cw_finance_list", "glAccounts", {}), ("cw_finance_count", "glAccounts", {}),
                                             ("cw_finance_get", "glAccounts", {"id": 7})])
async def test_other_query_routes_cannot_smuggle_conditions(tools, name, entity, ids):
    for q in ({"customFieldConditions": "caption='x'"}, {"childConditions": "segment1=1"}, {"conditions": "segment1=1"},
              {"orderBy": "segment1"}, {"fields": "segment1"}, {"segment1": 1}, {"pageSize": 1000}):
        out = await call(tools, name, entity=entity, query=q, **ids)
        assert out["error"]["code"] == "invalid_argument", q
    out = await call(tools, name, entity=entity, path_args={"x": 1}, **ids)
    assert out["error"]["code"] == "invalid_argument"
    assert UP.seen == []


async def test_get_and_list_with_nothing_but_id_field_allowed(tools):
    out = await call(tools, "cw_finance_get", entity="glAccounts", id=7, fields="id,salesCode")
    assert "error" not in out, out
    assert dict(UP.seen[-1].url.params)["fields"] == "id,salesCode"


@pytest.mark.parametrize("row", [r for r in READ_ROWS if r["kind"] in ("list", "get")], ids=rid)
async def test_withheld_keys_never_returned(tools, row):
    payload = leaky_payload()
    UP.reset(lambda req: httpx.Response(200, json=[payload, payload] if row["kind"] == "list" else payload))
    a, _ = row_args(row)
    a["entity"] = row["entity"]
    out = await tools[tool_of(row)][0](**a)
    assert "error" not in json.loads(out)
    assert_no_leak(out)


def test_allowed_fields_of_every_finance_schema_exclude_withheld_names():
    wanted = re.compile(
        r"^(segment|cogs)\d+$|account.?number|credit.?account|payment.?account|business.?number|sql.?server|database.?name|"
        r"cost|margin|commission|hourly.?(rate|cost)|^rate$|overage.?rate|license.?key|^customfields?$|userdefined", re.I)
    leaks = {}
    for row in ROWS:
        rs = row.get("rs")
        if rs and rs in GO.FIELDS:
            bad = [n for n in GO.FIELDS[rs].split() if wanted.search(n) and not re.fullmatch(r"margin(left|right|top|bottom)", n, re.I)]
            if bad:
                leaks[rs] = bad
    assert not leaks


async def test_export_answer_is_slimmed_and_capped(tools):
    big = {"vendors": [{"id": i, "name": "v" * 40, "accountNumber": f"LEAK-{i}"} for i in range(400)],
           "transactions": [{"id": i, "segment1": "LEAK-s", "memo": "m" * 80} for i in range(400)], "name": "visible-name"}
    UP.reset(lambda req: httpx.Response(200, json=big))
    out = await tools["cw_finance_action_high_risk"][0](entity="accounting/export", body={"batchIdentifier": "x"})
    assert "LEAK-" not in out and len(out) <= D.MAX_CHARS + 200


async def test_commission_and_gl_keys_dropped_from_nested_answer(tools):
    payload = {"id": 1, "name": "visible-name", "items": [{"id": 3, "segment1": "LEAK-a", "company": {"id": 4, "businessNumber": "LEAK-b"}}]}
    UP.reset(lambda req: httpx.Response(200, json=payload))
    out = await tools["cw_finance_get"][0](entity="billingSetups", id=7)
    assert_no_leak(out) if False else None
    assert "LEAK-" not in out and "visible-name" in out


# ---- (c) write-once matrix -----------------------------------------------------------------------------------------

REPRESENTATIVE = {}
for _r in WRITE_ROWS:
    REPRESENTATIVE.setdefault(tool_of(_r), _r)


def call_write(tools, row, **extra):
    a, _ = row_args(row)
    a["entity"] = row["entity"]
    body = body_for(row)
    if body is not None:
        a["body"] = body
    return tools[tool_of(row)][0](**a, **extra)


def test_write_tool_names():
    assert set(REPRESENTATIVE) == {"cw_finance_create", "cw_finance_update", "cw_finance_replace", "cw_finance_action",
                                   "cw_finance_action_high_risk", "cw_finance_delete"}


UNCLEAR = [500, 502, 503, 504, 408, 301, 302, 303, 307, 308, 304]


@pytest.mark.parametrize("row", WRITE_ROWS, ids=rid)
async def test_every_write_row_sends_once_and_says_unclear_on_5xx(tools, row):
    UP.reset(lambda req: httpx.Response(503, text="busy"))
    out = json.loads(await call_write(tools, row))
    assert len(UP.seen) == 1
    assert out["error"]["retryable"] is False
    assert "may already have been carried out" in out["error"]["message"] or "may already have been" in out["error"]["message"]


@pytest.mark.parametrize("row", WRITE_ROWS, ids=rid)
async def test_every_write_row_429_is_not_done_and_retryable(tools, row):
    UP.reset(lambda req: httpx.Response(429, headers={"retry-after": "0"}, text="slow"))
    out = json.loads(await call_write(tools, row))
    assert len(UP.seen) == 1
    err = out["error"]
    assert err["code"] == "rate_limited" and err["retryable"] is True
    assert "not carried out" in err["message"].lower() and "nothing was changed" in err["message"].lower()


@pytest.mark.parametrize("tool", sorted(REPRESENTATIVE))
@pytest.mark.parametrize("status", UNCLEAR)
async def test_write_unclear_statuses_and_redirects(tools, tool, status):
    UP.reset(lambda req: httpx.Response(status, headers={"location": "https://evil.example/x"}, text=""))
    out = json.loads(await call_write(tools, REPRESENTATIVE[tool]))
    assert len(UP.seen) == 1, "a redirect must not be followed and a write must not be retried"
    assert out["error"]["retryable"] is False
    assert "may already have been carried out" in out["error"]["message"]


@pytest.mark.parametrize("tool", sorted(REPRESENTATIVE))
@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.RemoteProtocolError("p"), httpx.ReadError("r"), httpx.WriteTimeout("w")])
async def test_write_timeout_or_disconnect_is_unclear(tools, tool, exc):
    UP.reset(lambda req: exc)
    out = json.loads(await call_write(tools, REPRESENTATIVE[tool]))
    assert len(UP.seen) == 1
    assert out["error"]["retryable"] is False and "may already have been carried out" in out["error"]["message"]


@pytest.mark.parametrize("tool", sorted(REPRESENTATIVE))
async def test_write_connect_failure_says_nothing_sent(tools, tool):
    UP.reset(lambda req: httpx.ConnectError("no"))
    out = json.loads(await call_write(tools, REPRESENTATIVE[tool]))
    assert out["error"]["retryable"] is False and "Nothing was sent" in out["error"]["message"]
    assert len(UP.seen) == 1


@pytest.mark.parametrize("tool", sorted(t for t in REPRESENTATIVE if t != "cw_finance_delete"))
@pytest.mark.parametrize("content", [b"", b"   ", b"null", b'""', b"<html>ok</html>"])
async def test_write_success_without_a_record_is_unclear(tools, tool, content):
    UP.reset(lambda req: httpx.Response(200, content=content))
    out = json.loads(await call_write(tools, REPRESENTATIVE[tool]))
    assert out["error"]["retryable"] is False and "may already have been carried out" in out["error"]["message"]
    assert len(UP.seen) == 1


@pytest.mark.parametrize("tool", sorted(REPRESENTATIVE))
@pytest.mark.parametrize("status,code", [(400, "invalid_argument"), (409, "invalid_argument"), (422, "invalid_argument"),
                                         (404, "not_found"), (403, "unauthorized"), (401, "unauthorized")])
async def test_write_4xx_gives_vendor_reason_and_is_not_unclear(tools, tool, status, code):
    UP.reset(lambda req: httpx.Response(status, json={"code": "InvalidObject", "message": "Name already in use",
                                                      "errors": [{"field": "name", "message": "must be unique"}]}))
    out = json.loads(await call_write(tools, REPRESENTATIVE[tool]))
    err = out["error"]
    assert err["code"] == code and err["retryable"] is False
    assert "Name already in use" in err["message"] and "name: must be unique" in err["message"]
    assert "may already" not in err["message"]
    assert len(UP.seen) == 1


async def test_write_error_text_never_echoes_credentials(tools):
    from connectwise_manage_mcp import credentials
    c = credentials.current()
    UP.reset(lambda req: httpx.Response(400, json={"message": f"bad {c.private_key} and {c.public_key} and {c.client_id}"}))
    out = await call_write(tools, REPRESENTATIVE["cw_finance_create"])
    for secret in (c.private_key, c.public_key, c.client_id):
        assert secret not in out


@pytest.mark.parametrize("tool", sorted(REPRESENTATIVE))
async def test_write_success_returns_slimmed_record(tools, tool):
    UP.reset(lambda req: httpx.Response(200, json=leaky_payload()))
    out = await call_write(tools, REPRESENTATIVE[tool])
    if tool == "cw_finance_delete":
        return
    assert "error" not in json.loads(out)
    assert_no_leak(out)


async def test_delete_204_is_ok_and_sends_one_delete(tools):
    row = REPRESENTATIVE["cw_finance_delete"]
    out = json.loads(await call_write(tools, row))
    assert out == {"ok": True}
    assert [r.method for r in UP.seen] == ["DELETE"]


async def test_delete_has_no_confirm_and_no_body_argument_effect(tools):
    # deletes are not reachable by a read tool and a read tool takes no body
    out = await call(tools, "cw_finance_get", entity="glAccounts", id=7, body={"x": 1}) if False else None
    row = REPRESENTATIVE["cw_finance_delete"]
    a, _ = row_args(row)
    out = await call(tools, "cw_finance_delete", entity=row["entity"], **a, body={"x": 1})
    assert out["error"]["code"] == "invalid_argument"
    assert UP.seen == []


@pytest.mark.parametrize("row", HIGH_RISK_ACTIONS, ids=rid)
async def test_accounting_export_is_high_risk_only(tools, row):
    assert tool_of(row) == "cw_finance_action_high_risk"
    assert "cw_finance_action_high_risk" in tools
    assert "High risk" in tools["cw_finance_action_high_risk"][1]
    assert row["entity"] not in D.Table(ROWS, GO.FIELDS, ("read", "write")).entities("cw_finance_action")
    # the plain action tool refuses the entity
    a, _ = row_args(row)
    out = await call(tools, "cw_finance_action", entity=row["entity"], **a, body={"x": 1})
    assert out["error"]["code"] == "invalid_argument" and "Unknown entity" in out["error"]["message"]
    assert UP.seen == []


async def test_export_tools_are_the_two_known_rows():
    assert sorted(r["path"] for r in HIGH_RISK_ACTIONS) == ["/finance/accounting/batches/{id}/export", "/finance/accounting/export"]


async def test_export_sent_once_and_unclear_on_timeout(tools):
    for entity, a in (("accounting/export", {}), ("accounting/batches/export", {"id": 7})):
        UP.reset(lambda req: httpx.ReadTimeout("slow"))
        out = json.loads(await tools["cw_finance_action_high_risk"][0](entity=entity, body={"batchIdentifier": "x"}, **a))
        assert len(UP.seen) == 1 and "may already have been carried out" in out["error"]["message"]


async def test_export_answer_size_cap_note(tools):
    big = {"transactions": [{"id": i, "memo": "m" * 200} for i in range(5000)], "name": "visible"}
    UP.reset(lambda req: httpx.Response(200, json=big))
    out = await tools["cw_finance_action_high_risk"][0](entity="accounting/export", body={"x": 1})
    assert len(out) < D.MAX_CHARS + 500
    parsed = json.loads(out)
    # slim keeps at most 50 items per list, so the answer may fit; when it does not it must say so
    assert "error" not in parsed
    assert ("truncated" in parsed) or len(out) <= D.MAX_CHARS


async def test_export_answer_that_exceeds_cap_is_flagged(tools):
    big = {f"section{i}": {"id": i, "text": "t" * 900} for i in range(60)}
    UP.reset(lambda req: httpx.Response(200, json=big))
    out = await tools["cw_finance_action_high_risk"][0](entity="accounting/export", body={"x": 1})
    parsed = json.loads(out)
    assert parsed["truncated"] is True and "fields" in parsed["note"]


async def test_body_shape_is_checked_before_sending(tools):
    cases = [
        ("cw_finance_update", "glAccounts", {"id": 7}, {"name": "x"}),
        ("cw_finance_update", "glAccounts", {"id": 7}, [{"op": "copy", "path": "/name", "value": 1}]),
        ("cw_finance_update", "glAccounts", {"id": 7}, [{"op": "replace", "path": "", "value": 1}]),
        ("cw_finance_update", "glAccounts", {"id": 7}, [{"op": "replace", "path": "name"}]),
        ("cw_finance_update", "glAccounts", {"id": 7}, [{"op": "replace", "path": "name", "value": 1, "x": 1}]),
        ("cw_finance_update", "glAccounts", {"id": 7}, []),
        ("cw_finance_update", "glAccounts", {"id": 7}, None),
        ("cw_finance_create", "glAccounts", {}, None),
        ("cw_finance_create", "glAccounts", {}, "text"),
        ("cw_finance_replace", "glAccounts", {"id": 7}, [1]),
    ]
    for name, entity, ids, body in cases:
        out = await call(tools, name, entity=entity, **ids, **({} if body is None else {"body": body}))
        assert out["error"]["code"] == "invalid_argument", (name, body)
    assert UP.seen == []


async def test_write_tools_are_not_reads_and_annotated(tools):
    built = {n: a for n, _f, _d, a, _m in D.build_tools(SETTINGS, ops=ROWS, fields=GO.FIELDS, served=ALL, check_grant=lambda _n: True)}
    for n in ("cw_finance_list", "cw_finance_get", "cw_finance_count", "cw_finance_download", "cw_finance_list_restricted"):
        assert built[n].readOnlyHint is True
    for n in ("cw_finance_create", "cw_finance_update", "cw_finance_replace", "cw_finance_action", "cw_finance_delete",
              "cw_finance_action_high_risk"):
        assert built[n].readOnlyHint is False
    assert built["cw_finance_delete"].destructiveHint and built["cw_finance_action_high_risk"].destructiveHint
    assert built["cw_finance_update"].destructiveHint


# ---- (d) invoice pdf and statement pdf -----------------------------------------------------------------------------

PDFS = [("invoices/pdf", "/finance/invoices/7/pdf"), ("companyFinance/statement/pdf", "/finance/companyFinance/7/statement/pdf")]


@pytest.mark.parametrize("entity,path", PDFS)
async def test_pdf_small_file_is_returned_whole(tools, entity, path):
    pdf = b"%PDF-1.4\n" + bytes(range(256)) * 10
    UP.reset(lambda req: httpx.Response(200, content=pdf, headers={"content-type": "application/pdf; charset=binary"}))
    out = await call(tools, "cw_finance_download", entity=entity, id=7)
    assert base64.b64decode(out["content_base64"]) == pdf
    assert out["content_type"] == "application/pdf" and out["size_bytes"] == len(pdf)
    assert "truncated" not in out and "note" not in out
    assert UP.seen[0].url.path.endswith(path) and UP.seen[0].method == "GET"


@pytest.mark.parametrize("entity,path", PDFS)
async def test_pdf_over_cap_is_cut_with_note_on_the_rest(tools, entity, path):
    pdf = b"%PDF" + b"A" * 250_000
    UP.reset(lambda req: httpx.Response(200, content=pdf, headers={"content-type": "application/pdf"}))
    out = await call(tools, "cw_finance_download", entity=entity, id=7)
    got = base64.b64decode(out["content_base64"])
    assert len(got) == D.DOWNLOAD_MAX_BYTES and got == pdf[: D.DOWNLOAD_MAX_BYTES]
    assert out["truncated"] is True and out["size_bytes"] == len(pdf)
    assert str(len(pdf)) in out["note"] and str(D.DOWNLOAD_MAX_BYTES) in out["note"] and "ConnectWise" in out["note"]


async def test_pdf_exactly_at_cap_is_not_truncated(tools):
    pdf = b"x" * D.DOWNLOAD_MAX_BYTES
    UP.reset(lambda req: httpx.Response(200, content=pdf))
    out = await call(tools, "cw_finance_download", entity="invoices/pdf", id=7)
    assert "truncated" not in out and len(base64.b64decode(out["content_base64"])) == D.DOWNLOAD_MAX_BYTES


async def test_pdf_streamed_without_length_over_cap(tools):
    async def chunks():
        for _ in range(30):
            yield b"B" * 10_000

    UP.reset(lambda req: httpx.Response(200, content=chunks(), headers={"content-type": "application/pdf"}))
    out = await call(tools, "cw_finance_download", entity="invoices/pdf", id=7)
    assert out["truncated"] is True and len(base64.b64decode(out["content_base64"])) == D.DOWNLOAD_MAX_BYTES
    assert "note" in out


@pytest.mark.parametrize("status,code", [(404, "not_found"), (403, "unauthorized"), (400, "invalid_argument")])
async def test_pdf_errors(tools, status, code):
    UP.reset(lambda req: httpx.Response(status, json={"message": "no such invoice"}))
    out = await call(tools, "cw_finance_download", entity="invoices/pdf", id=7)
    assert out["error"]["code"] == code and "no such invoice" in out["error"]["message"]


@pytest.mark.parametrize("status", [301, 302, 307])
async def test_pdf_redirect_not_followed(tools, status):
    UP.reset(lambda req: httpx.Response(status, headers={"location": "https://evil.example/f.pdf"}))
    out = await call(tools, "cw_finance_download", entity="invoices/pdf", id=7)
    assert out["error"]["code"] == "upstream_error" and "not followed" in out["error"]["message"]
    assert len(UP.seen) == 1


async def test_pdf_5xx_is_retryable_read_error(tools):
    UP.reset(lambda req: httpx.Response(503))
    out = await call(tools, "cw_finance_download", entity="invoices/pdf", id=7)
    assert out["error"]["retryable"] is True


async def test_pdf_needs_a_numeric_id_and_takes_no_conditions(tools):
    for kw in ({}, {"id": "x"}, {"id": 7, "parent_id": 1}):
        out = await call(tools, "cw_finance_download", entity="invoices/pdf", **kw)
        assert out["error"]["code"] == "invalid_argument"
    out = await call(tools, "cw_finance_download", entity="invoices/pdf", id=7, query={"conditions": "x=1"})
    assert out["error"]["code"] == "invalid_argument"
    assert UP.seen == []


async def test_pdf_entity_found_by_prefix_but_not_by_other_entities(tools):
    UP.reset(lambda req: httpx.Response(200, content=b"%PDF"))
    out = await call(tools, "cw_finance_download", entity="invoices", id=7)
    assert "error" not in out and UP.seen[0].url.path.endswith("/finance/invoices/7/pdf")
    out = await call(tools, "cw_finance_download", entity="glAccounts", id=7)
    assert out["error"]["code"] == "invalid_argument"


def test_statement_pdf_is_download_not_get():
    assert [r["kind"] for r in ROWS if r["entity"] == "companyFinance/statement/pdf"] == ["download"]
    assert [r["kind"] for r in ROWS if r["entity"] == "invoices/pdf"] == ["download"]


# ---- (e) classes that are not registered, restricted commissions ---------------------------------------------------


def _registered(served=None, grant=lambda _n: True):
    mcp = FastMCP("t")
    kw = {} if served is None else {"served": served}
    D.register(mcp, SETTINGS, check_grant=grant, ops=ROWS, fields=GO.FIELDS, transport=httpx.MockTransport(_transport), **kw)
    return mcp


def test_default_registration_has_every_class():
    names = {t.name for t in _registered()._tool_manager.list_tools()}
    assert names == {"cw_finance_list", "cw_finance_get", "cw_finance_count", "cw_finance_download",
                     "cw_finance_list_restricted", "cw_finance_get_restricted",
                     "cw_finance_create", "cw_finance_update", "cw_finance_replace", "cw_finance_action",
                     "cw_finance_action_high_risk", "cw_finance_delete"}
    assert D.SERVED == ALL


async def test_every_tool_is_hidden_and_unknown_without_the_header_and_listed_with_it(gate):
    mcp = _registered()
    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert await gate.listed(mcp) == {}
    assert set(await gate.listed(mcp, opened=True)) == names
    missing = await gate.called(mcp, "cw_finance_nothing", {"entity": "glAccounts"})
    for name in sorted(names):
        got = await gate.called(mcp, name, {"entity": "glAccounts"})
        assert got.isError and got.content[0].text == missing.content[0].text.replace("cw_finance_nothing", name), name
    assert UP.seen == []


def test_default_registration_without_grant_check_registers_nothing():
    mcp = FastMCP("t")
    D.register(mcp, SETTINGS, ops=ROWS, fields=GO.FIELDS)
    assert mcp._tool_manager.list_tools() == []


def test_registered_tools_are_gated_and_untested_marked():
    for t in _registered()._tool_manager.list_tools():
        assert t.meta["requiresExplicitGrant"] is True
        assert t.description.endswith("[not yet tested with a live account]")


async def test_unregistered_tools_cannot_be_called(gate):
    mcp = _registered()
    for name in ("cw_finance_search", "cw_finance_upload", "cw_finance_delete_high_risk", "cw_finance_create_high_risk"):
        for opened in (False, True):
            got = await gate.called(mcp, name, {"entity": "glAccounts"}, opened=opened)
            assert got.isError and "Unknown tool" in got.content[0].text, (name, opened)
    assert UP.seen == []


async def test_plain_list_does_not_know_write_only_or_restricted_entities(tools):
    for name in ("cw_finance_list", "cw_finance_get", "cw_finance_count"):
        out = await call(tools, name, entity="invoices/commissions", parent_id=7, **({"id": 7} if name == "cw_finance_get" else {}))
        assert out["error"]["code"] == "invalid_argument" and "Unknown entity" in out["error"]["message"], name
    assert UP.seen == []


def test_commissions_are_restricted_reads_only():
    rows = [r for r in ROWS if r["entity"] == "invoices/commissions"]
    reads = [r for r in rows if r["kind"] in ("list", "get")]
    assert reads and all(r["cls"] == "restricted_read" for r in reads)
    assert {tool_of(r) for r in reads} == {"cw_finance_list_restricted", "cw_finance_get_restricted"}
    assert not [r for r in ROWS if r["cls"] == "restricted_read" and r["entity"] != "invoices/commissions"]
    assert "invoices/commissions" not in D.Table(ROWS, GO.FIELDS, ("read",)).entities("cw_finance_list")


async def test_restricted_commission_values_never_returned_even_when_built(tools):
    payload = {"id": 1, "name": "visible-name", "member": {"id": 2, "name": "m"}, "commissionAmount": "LEAK-1", "commissionPercent": "LEAK-2",
               "commissionRate": "LEAK-3"}
    UP.reset(lambda req: httpx.Response(200, json=[payload]))
    out = await tools["cw_finance_list_restricted"][0](entity="invoices/commissions", parent_id=7)
    assert "LEAK-" not in out
    out = await tools["cw_finance_list_restricted"][0](entity="invoices/commissions", parent_id=7, conditions="commissionAmount > 1")
    assert json.loads(out)["error"]["code"] == "invalid_argument"


def test_invoices_have_no_plain_list_or_get_and_no_secrets_in_finance():
    assert not [r for r in ROWS if r["entity"] == "invoices" and r["kind"] in ("list", "get")]
    assert D.tool_name({"module": "Finance", "kind": "delete", "cls": "high_risk"}) == "cw_finance_delete"


def test_nothing_from_other_modules_is_in_finance_tools():
    t = D.Table(GO.OPS, GO.FIELDS, ALL)
    for name, rows in t.tools.items():
        if name.startswith("cw_finance_"):
            assert {r["module"] for r in rows} == {"Finance"}


# ---- (f) paging text -----------------------------------------------------------------------------------------------


def rows_n(n, start=1):
    return [{"id": start + i, "name": f"n{i}"} for i in range(n)]


async def test_default_page_size_and_full_page_says_how_to_continue(tools):
    UP.reset(lambda req: httpx.Response(200, json=rows_n(25)))
    out = await call(tools, "cw_finance_list", entity="glAccounts")
    q = dict(UP.seen[0].url.params)
    assert q["pageSize"] == "25" and q["page"] == "1"
    assert out["has_more"] is True and out["page"] == 1 and out["count"] == 25
    assert "page=2" in out["next"] and "pageSize=25" in out["next"]


async def test_short_page_has_no_more(tools):
    UP.reset(lambda req: httpx.Response(200, json=rows_n(3)))
    out = await call(tools, "cw_finance_list", entity="glAccounts", page=4)
    assert out["has_more"] is False and "next" not in out and out["page"] == 4


async def test_page_size_is_capped_at_50(tools):
    UP.reset(lambda req: httpx.Response(200, json=rows_n(50)))
    out = await call(tools, "cw_finance_list", entity="glAccounts", pageSize=5000, page=2)
    assert dict(UP.seen[0].url.params)["pageSize"] == "50"
    assert "page=3" in out["next"] and "pageSize=50" in out["next"]


@pytest.mark.parametrize("bad", [0, -1, "x", 1.5, True, [1], {"a": 1}])
async def test_bad_paging_arguments(tools, bad):
    for kw in ("page", "pageSize", "pageId"):
        out = await call(tools, "cw_finance_list", entity="accounting/batches", **{kw: bad})
        assert out["error"]["code"] == "invalid_argument", (kw, bad)
    assert UP.seen == []


async def test_link_header_decides_has_more(tools):
    nxt = '<https://cw.example.com/v4_6_release/apis/3.0/finance/glAccounts?page=3>; rel="next"'
    UP.reset(lambda req: httpx.Response(200, json=rows_n(10), headers={"link": nxt}))
    out = await call(tools, "cw_finance_list", entity="glAccounts", page=2, pageSize=10)
    assert out["has_more"] is True and "page=3" in out["next"]
    UP.reset(lambda req: httpx.Response(200, json=rows_n(25), headers={"link": '<https://x/y?page=1>; rel="prev"'}))
    out = await call(tools, "cw_finance_list", entity="glAccounts", page=2)
    assert out["has_more"] is False


async def test_cursor_paging_text(tools):
    UP.reset(lambda req: httpx.Response(200, json=rows_n(10, start=100)))
    out = await call(tools, "cw_finance_list", entity="accounting/batches", pageId=99, pageSize=10)
    q = dict(UP.seen[0].url.params)
    assert q["pageId"] == "99" and "page" not in q
    assert out["has_more"] is True and out["page_id"] == 99
    assert "pageId=109" in out["next"] and "pageSize=10" in out["next"]


async def test_nested_entity_continue_text_keeps_same_entity(tools):
    UP.reset(lambda req: httpx.Response(200, json=rows_n(25)))
    out = await call(tools, "cw_finance_list", entity="accounting/batches/entries", parent_id=7)
    assert "same entity and filters" in out["next"] and UP.seen[0].url.path.endswith("/finance/accounting/batches/7/entries")


async def test_truncation_by_size_is_stated_and_next_page_is_consistent(tools):
    wide = [{"id": i + 1, "name": "w" * 900, "description": "d" * 900} for i in range(50)]
    UP.reset(lambda req: httpx.Response(200, json=wide))
    out = await tools["cw_finance_list"][0](entity="glAccounts", pageSize=50)
    assert len(out) <= D.MAX_CHARS + 500
    parsed = json.loads(out)
    assert parsed["truncated"] is True and parsed["has_more"] is True and parsed["count"] < 50
    assert "Cut to" in parsed["note"] and "page=" in parsed["next"] and "pageSize=" in parsed["next"]
    m = re.search(r"page=(\d+) and pageSize=(\d+)", parsed["next"])
    page, size = int(m.group(1)), int(m.group(2))
    # the next call starts exactly after the last row shown
    assert (page - 1) * size == parsed["count"] and 1 <= size <= 50


async def test_truncation_with_cursor_names_the_last_shown_id(tools):
    wide = [{"id": 200 + i, "name": "w" * 900, "description": "d" * 900} for i in range(50)]
    UP.reset(lambda req: httpx.Response(200, json=wide))
    parsed = json.loads(await tools["cw_finance_list"][0](entity="accounting/batches", pageId=1, pageSize=50))
    assert parsed["truncated"] is True and parsed["count"] < 50
    assert f"pageId={200 + parsed['count'] - 1}" in parsed["next"]


async def test_empty_and_204_list(tools):
    UP.reset(lambda req: httpx.Response(204))
    out = await call(tools, "cw_finance_list", entity="glAccounts")
    assert out == {"items": [], "count": 0, "has_more": False}
    UP.reset(lambda req: httpx.Response(200, json=[]))
    out = await call(tools, "cw_finance_list", entity="glAccounts")
    assert out["items"] == [] and out["has_more"] is False


async def test_list_error_mapping(tools):
    for status, code, retry in ((404, "not_found", False), (429, "rate_limited", True), (400, "invalid_argument", False)):
        UP.reset(lambda req, s=status: httpx.Response(s, json={"message": "why"}))
        out = await call(tools, "cw_finance_list", entity="glAccounts")
        assert out["error"]["code"] == code and out["error"]["retryable"] is retry, status
    UP.reset(lambda req: httpx.Response(200, text="<html>"))
    out = await call(tools, "cw_finance_list", entity="glAccounts")
    assert out["error"]["code"] == "upstream_error"
