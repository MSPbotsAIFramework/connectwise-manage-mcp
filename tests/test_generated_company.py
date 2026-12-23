"""Company module of the merged generated tools, through the real dispatcher and the real rows, against a fake upstream."""

import base64
import inspect
import json
import re
from types import SimpleNamespace

import httpx
import pytest
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import request_ctx

from connectwise_manage_mcp import credentials
from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.server import create_mcp
from connectwise_manage_mcp.tools import explicit
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
MARK = "[not yet tested with a live account]"
API = "/v4_6_release/apis/3.0"
ROWS = [r for r in GO.OPS if r["module"].lower() == "company"]
pytestmark = pytest.mark.skipif(not ROWS, reason="no company rows")


# ---- harness -------------------------------------------------------------------------------------------------------


class Net:
    """Fake upstream: records every request and answers with `respond`."""

    def __init__(self):
        self.seen: list[httpx.Request] = []
        self.respond = lambda req: httpx.Response(200, json={})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        out = self.respond(request)
        if isinstance(out, Exception):
            raise out
        return out


NET = Net()
TOOLS = {
    name: fn
    for name, fn, *_ in D.build_tools(
        Settings(max_retries=2, call_budget_seconds=10), ops=ROWS, fields=GO.FIELDS, served=ALL,
        check_grant=lambda _n: True, transport=httpx.MockTransport(NET),
    )
}


@pytest.fixture
def net(creds):
    NET.seen.clear()
    NET.respond = lambda req: httpx.Response(200, json={})
    return NET


async def run(name, **kw):
    return json.loads(await TOOLS[name](**kw))


def rows_of(kind, entity):
    return [r for r in ROWS if r["kind"] == kind and r["entity"] == entity]


def ids_of(row):
    ids, others = D._row_ids(row)
    args = {i: 7 for i in D.IDS if i in ids}
    if others:
        args["path_args"] = {k: (7 if p["type"] == "integer" else "x") for k, p in others.items()}
    return args


def expected_path(row):
    path = row["path"]
    for p in row["params"]:
        if p["loc"] == "path":
            path = path.replace("{" + p["wire"] + "}", "7" if p["type"] == "integer" or p["wire"] in D._ID_WIRE else "x")
    return API + path


def body_for(row):
    b = row["body"]
    if b is None:
        return None
    desc = b.get("desc") or ""
    if row["kind"] == "update" or "JSON Patch" in desc:
        return [{"op": "replace", "path": "/name", "value": "x"}]
    if desc.startswith("JSON array"):
        return [{"id": 1}]
    return {"name": "x"}


def is_err(res):
    return isinstance(res, dict) and "error" in res


# ---- (a) every (kind, entity) resolves to the row it names ---------------------------------------------------------

DISTINCT = sorted({(r["kind"], r["entity"]) for r in ROWS})


def test_module_shape():
    assert len(ROWS) > 400 and len(DISTINCT) > 400
    assert not [r for r in ROWS if r["kind"] == "upload"], "the company module has no multipart operation"


@pytest.mark.parametrize("row", ROWS, ids=lambda r: f"{r['method']} {r['path']}")
def test_row_is_selected_by_its_entity_and_ids(row):
    t = D.Table(ROWS, GO.FIELDS, ALL)
    name = D.tool_name(row)
    a = ids_of(row)
    assert D.select_row(t, name, row["entity"], a) is row
    # entity matching is case-insensitive and tolerates slashes, never another row
    assert D.select_row(t, name, "/" + row["entity"].upper() + "/", a) is row
    assert D.fill_path(row, a) == expected_path(row)[len(API):]


@pytest.mark.parametrize("kind,entity", DISTINCT, ids=[f"{k}:{e}" for k, e in DISTINCT])
async def test_request_goes_to_the_row_method_and_path(net, kind, entity):
    row = rows_of(kind, entity)[0]
    a = ids_of(row)
    if kind == "download":
        net.respond = lambda req: httpx.Response(200, content=b"abc", headers={"content-type": "image/png"})
    elif kind == "list":
        net.respond = lambda req: httpx.Response(200, json=[])
    else:
        net.respond = lambda req: httpx.Response(200, json={"id": 7, "count": 1})
    body = body_for(row)
    if body is not None:
        a["body"] = body
    if (kind, entity) == ("delete", "configurations/bulk"):
        a["query"] = {"conditions": "id < 100"}
    res = await run(D.tool_name(row), entity=entity, **a)
    assert not is_err(res), res
    assert len(net.seen) == 1
    req = net.seen[0]
    assert (req.method, req.url.path) == (row["method"], expected_path(row))
    # the answer to the other rows of the same key must not be chosen: every row with that key differs by id set
    assert sum(1 for r in rows_of(kind, entity) if D._row_ids(r) == D._row_ids(row)) == 1


@pytest.mark.parametrize("bad", ["nope", "", None, "../system/members", "companies?x=1", "companies#", "a b", 5, "companies%2F..", "companies\x00"])
async def test_unknown_entity_is_refused_without_a_request(net, bad):
    res = await run("cw_company_list", entity=bad)
    assert res["error"]["code"] == "invalid_argument" and net.seen == []


@pytest.mark.parametrize("ids", [{}, {"id": 7}, {"parent_id": 7, "id": 7}, {"grandparent_id": 7}])
async def test_wrong_id_set_is_refused(net, ids):
    # contacts/notes needs parent_id only for list
    res = await run("cw_company_list", entity="contacts/notes", **ids)
    assert res["error"]["code"] == "invalid_argument" and net.seen == []


@pytest.mark.parametrize("bad", [0, -1, "7/../8", "7?x=1", True, 1.5, "abc", 2**70, [7], {"a": 1}, "٧"])
async def test_ids_must_be_whole_numbers(net, bad):
    res = await run("cw_company_get", entity="communicationTypes", id=bad)
    assert res["error"]["code"] == "invalid_argument" and net.seen == []


@pytest.mark.parametrize("bad", ["../x", "a/b", "a?b", "a#b", "%2e%2e", "", "..", 7.5, True, {"k": 1}])
async def test_path_args_cannot_escape_the_path(net, bad):
    rows = [r for r in ROWS if D._row_ids(r)[1] and r["kind"] in ("get", "list") and r["cls"] == "read"]
    if not rows:
        pytest.skip("no row with a named path argument")
    row = rows[0]
    a = ids_of(row)
    a["path_args"] = {k: bad for k in a["path_args"]}
    res = await run(D.tool_name(row), entity=row["entity"], **a)
    assert res["error"]["code"] == "invalid_argument" and net.seen == []


# ---- (b) withheld fields -------------------------------------------------------------------------------------------

WITHHELD = ["taxIdentifier", "birthDay", "portalPassword", "userDefinedField1", "userDefinedField10", "remoteLink",
            "managementLink", "lastLoginName", "questions", "customFields", "userDefinedFields", "hourlyRate",
            "gender", "mobileGuid", "nAbleUsername", "globalLoginUsername", "securityIdentifier", "children"]


def test_allow_lists_of_the_module_name_no_withheld_field():
    schemas = {r["rs"] for r in ROWS if r.get("rs")}
    bad = []
    for s in schemas:
        for n in GO.FIELDS.get(s, "").split():
            if GO.withheld(n, "company"):
                bad.append((s, n))
            if "PasswordEmail" not in n and re.search(r"(?i)(tax[-_]?identifier|birth|password|userdefinedfield|remotelink|managementlink|lastlogin)", n):
                bad.append((s, n))
    assert not bad, bad[:20]


def first_list(field="name"):
    for r in ROWS:
        if r["kind"] == "list" and r["cls"] == "read" and not D._row_ids(r)[0] and field in GO.FIELDS.get(r.get("rs") or "", "").split():
            return r
    pytest.skip("no list row")


LIST_ROW = first_list()
LIST_TOOL, LIST_ENTITY = D.tool_name(LIST_ROW), LIST_ROW["entity"]
COUNT_ROWS = [r for r in ROWS if r["kind"] == "count" and not D._row_ids(r)[0]]
COUNT_ENTITY = {"entity": "contacts"}  # contacts/count (module has no list row for it: only `id` may be named)


@pytest.mark.parametrize("name", WITHHELD)
@pytest.mark.parametrize("arg", ["conditions", "orderBy", "fields"])
async def test_withheld_name_refused_in_list_arguments(net, name, arg):
    value = {"conditions": f'{name} = "x"', "orderBy": f"{name} desc", "fields": f"id,{name}"}[arg]
    res = await run(LIST_TOOL, entity=LIST_ENTITY, **{arg: value})
    assert res["error"]["code"] == "invalid_argument" and net.seen == [], res


@pytest.mark.parametrize("name", WITHHELD)
@pytest.mark.parametrize("entity", ["companies", "contacts", "configurations", "contacts/notes"])
async def test_withheld_name_refused_in_count_conditions(net, name, entity):
    a = {"parent_id": 7} if entity == "contacts/notes" else {}
    for cond in (f'{name} = "x"', f"{name} > 1", f"company/{name} = 1", f'id = 1 and {name} like "a%"'):
        res = await run("cw_company_count", entity=entity, conditions=cond, **a)
        assert res["error"]["code"] == "invalid_argument", (cond, res)
    assert net.seen == []


@pytest.mark.parametrize("cond", [
    'TAXIDENTIFIER = "1"', "taxidentifier>1", "  taxIdentifier  =1", 'id = 1 AND birthDay = [2000-01-01T00:00:00Z]',
    "( taxIdentifier = 1 )", 'name = "a" or taxIdentifier = "b"', 'name = "a\\" or taxIdentifier = \\"b"',
    'name = "a" and (portalPassword = 1)', "name in (taxIdentifier)", "ｔａｘＩｄｅｎｔｉｆｉｅｒ = 1", "tax​Identifier = 1",
    "taxIdentifier/id = 1", "custom/taxIdentifier = 1", 'name = "%22 or taxIdentifier = %22x"', "userDefinedField1 = 'x'",
    'userDefinedFields/id = 1', "name = 1 -- taxIdentifier", "name = 1; taxIdentifier = 1", "lower(taxIdentifier) = 1",
])
async def test_obfuscated_withheld_condition_never_reaches_upstream(net, cond):
    res = await run(LIST_TOOL, entity=LIST_ENTITY, conditions=cond)
    sent = [str(r.url) for r in net.seen]
    if is_err(res):
        assert net.seen == []
    else:  # a rebuilt query is acceptable only if it does not name the withheld field
        assert not any(re.search(r"(?i)tax|birth|password|userdefined", s) for s in sent), sent


async def test_a_withheld_name_inside_a_value_is_just_a_value(net):
    net.respond = lambda req: httpx.Response(200, json=[])
    res = await run(LIST_TOOL, entity=LIST_ENTITY, conditions='name = "taxIdentifier"')
    assert not is_err(res), res
    assert len(net.seen) == 1


async def test_list_fields_always_carry_id_and_are_rebuilt(net):
    net.respond = lambda req: httpx.Response(200, json=[])
    await run(LIST_TOOL, entity=LIST_ENTITY, fields="name", conditions="id>1", orderBy="name desc")
    p = dict(net.seen[0].url.params)
    assert "id" in p["fields"].split(",") and "name" in p["fields"].split(",")
    assert p["orderBy"] == "name desc" and "id" in p["conditions"]


@pytest.mark.parametrize("key", ["conditions", "orderBy", "fields", "childConditions", "customFieldConditions", "page", "pageSize", "evil", "Conditions"])
async def test_query_argument_cannot_smuggle_standard_parameters(net, key):
    res = await run(LIST_TOOL, entity=LIST_ENTITY, query={key: "taxIdentifier = 1"})
    assert res["error"]["code"] == "invalid_argument" and net.seen == []


@pytest.mark.parametrize("arg", ["childConditions", "customFieldConditions"])
async def test_child_and_custom_field_conditions_are_not_arguments(net, arg):
    assert arg not in inspect.signature(TOOLS[LIST_TOOL]).parameters and arg not in inspect.signature(TOOLS["cw_company_count"]).parameters


def test_reads_have_no_body_argument():
    for name in ("cw_company_count", "cw_company_list", "cw_company_get", "cw_company_download"):
        assert "body" not in inspect.signature(TOOLS[name]).parameters, name


@pytest.mark.parametrize("kind", ["create", "replace"])
async def test_withheld_fields_cannot_be_written(net, kind):
    a = {"id": 7} if kind == "replace" else {}
    for key in ("portalPassword", "taxIdentifier", "birthDay", "userDefinedField1", "remoteLink"):
        res = await run(f"cw_company_{kind}", entity="communicationTypes", body={"name": "x", key: "Sup3rSecretPw"}, **a)
        assert res["error"]["code"] == "invalid_argument" and "Sup3rSecretPw" not in json.dumps(res), key
    for key in ("portalPassword", "/userDefinedField2", "/taxIdentifier"):
        res = await run("cw_company_update", entity="communicationTypes", id=7,
                        body=[{"op": "replace", "path": "/" + key.lstrip("/"), "value": "Sup3rSecretPw"}])
        assert res["error"]["code"] == "invalid_argument", key
    assert net.seen == []


SECRET_RECORD = {
    "id": 7, "name": "Acme", "taxIdentifier": "12-3456789", "birthDay": "[1980-01-01]", "portalPassword": "pw1",
    "userDefinedField1": "u1", "userDefinedField10": "u10", "remoteLink": "https://rc/x", "managementLink": "https://m/x",
    "lastLoginName": "bob", "questions": [{"answer": "pw"}], "customFields": [{"id": 1, "value": "v"}],
    "userDefinedFields": [1], "hourlyRate": 90, "gender": "m", "mobileGuid": "g", "nAbleUsername": "u", "globalLoginUsername": "u",
    "securityIdentifier": "s", "children": "c", "anniversary": "a", "school": "s", "significantOther": "s",
    "login": "l", "username": "u", "estimatedTimeCost": 1, "billingRate": 5,
    "company": {"id": 1, "taxIdentifier": "1", "remoteLink": "x", "name": "n"},
    "nested": [{"deep": {"userDefinedField3": "z", "portalPassword": "q", "ok": 1}}],
    "_info": {"lastUpdated": "t", "customFields_href": "h", "self_href": "h"},
}
SECRET_KEYS = [k for k in SECRET_RECORD if k not in ("id", "name", "company", "nested", "_info")]


def assert_no_secret(text):
    for k in SECRET_KEYS + ["taxIdentifier", "remoteLink", "portalPassword", "userDefinedField3"]:
        assert f'"{k}"' not in text, k
    for v in ("12-3456789", "https://rc/x", "pw1", "u10", "https://m/x"):
        assert v not in text, v


@pytest.mark.parametrize("tool,entity,ids", [
    ("cw_company_get", "communicationTypes", {"id": 7}),
    ("cw_company_get", "contacts/notes", {"parent_id": 7, "id": 7}),
    ("cw_company_get", "managedDevicesIntegrations", {"id": 7}),
    ("cw_company_get_restricted", "managementItSolutions", {"id": 7}),
    ("cw_company_get_restricted", "portalConfigurations/invoiceSetups", {"parent_id": 7, "id": 7}),
])
async def test_withheld_keys_are_dropped_from_a_record(net, tool, entity, ids):
    net.respond = lambda req: httpx.Response(200, json=SECRET_RECORD)
    out = await TOOLS[tool](entity=entity, **ids)
    assert_no_secret(out)
    assert json.loads(out)["name"] == "Acme"


@pytest.mark.parametrize("tool,entity,ids", [
    ("cw_company_list", "communicationTypes", {}),
    ("cw_company_list", "contacts/notes", {"parent_id": 7}),
    ("cw_company_list", "managedDevicesIntegrations", {}),
    ("cw_company_list_restricted", "managementItSolutions", {}),
    ("cw_company_list_restricted", "managedDevicesIntegrations/logins", {"parent_id": 7}),
])
async def test_withheld_keys_are_dropped_from_list_items(net, tool, entity, ids):
    net.respond = lambda req: httpx.Response(200, json=[SECRET_RECORD, SECRET_RECORD])
    out = await TOOLS[tool](entity=entity, **ids)
    assert_no_secret(out)
    assert json.loads(out)["count"] == 2


async def test_withheld_keys_are_dropped_from_write_answers(net):
    net.respond = lambda req: httpx.Response(200, json=SECRET_RECORD)
    out = await TOOLS["cw_company_create"](entity="communicationTypes", body={"name": "x"})
    assert_no_secret(out)
    out = await TOOLS["cw_company_replace"](entity="communicationTypes", id=7, body={"name": "x"})
    assert_no_secret(out)


async def test_password_email_templates_keep_their_fields(net):
    rec = {"id": 1, "validPasswordEmailSubject": "Welcome", "invalidPasswordEmailBody": "Try again", "portalPassword": "x"}
    net.respond = lambda req: httpx.Response(200, json=rec)
    out = json.loads(await TOOLS["cw_company_get"](entity="portalConfigurations/passwordEmailSetups", parent_id=7, id=7))
    assert out.get("validPasswordEmailSubject") == "Welcome" and out.get("invalidPasswordEmailBody") == "Try again"
    assert "portalPassword" not in out


async def test_error_text_never_echoes_credentials_or_body_secrets(net):
    msg = "bad key YOUR_PRIVATE_KEY and YOUR_PUBLIC_KEY, clientId YOUR_CLIENT_ID, pw Sup3rSecretPw"
    net.respond = lambda req: httpx.Response(400, json={"code": "InvalidObject", "message": msg})
    res = await TOOLS["cw_company_create"](entity="managedDevicesIntegrations", body={"name": "x", "password": "Sup3rSecretPw"})
    for s in ("YOUR_PRIVATE_KEY", "YOUR_PUBLIC_KEY", "YOUR_CLIENT_ID"):
        assert s not in res, s


# ---- (c) writes are sent once --------------------------------------------------------------------------------------

WRITES = [
    ("cw_company_create", {"entity": "communicationTypes", "body": {"name": "x"}}),
    ("cw_company_update", {"entity": "communicationTypes", "id": 7, "body": [{"op": "replace", "path": "/name", "value": "x"}]}),
    ("cw_company_replace", {"entity": "communicationTypes", "id": 7, "body": {"name": "x"}}),
    ("cw_company_action", {"entity": "companyPickerItems/clear", "query": {"clearPickerRequest": "x"}}),
    ("cw_company_delete", {"entity": "communicationTypes", "id": 7}),
]
WRITE_IDS = [w[0].removeprefix("cw_company_") for w in WRITES]


def test_write_cases_are_real_rows():
    for name, a in WRITES:
        t = D.Table(ROWS, GO.FIELDS, ALL)
        row = D.select_row(t, name, a["entity"], a)
        assert row["cls"] in ("write", "high_risk") and name in TOOLS


@pytest.mark.parametrize("name,args", WRITES, ids=WRITE_IDS)
async def test_429_is_not_carried_out_and_retryable(net, name, args):
    net.respond = lambda req: httpx.Response(429, headers={"retry-after": "1"}, json={"message": "slow down"})
    res = await run(name, **args)
    assert len(net.seen) == 1, "a refused write must not be retried inside the tool"
    e = res["error"]
    assert e["code"] == "rate_limited" and e["retryable"] is True
    assert "not carried out" in e["message"].lower() and "may already" not in e["message"]


@pytest.mark.parametrize("name,args", WRITES, ids=WRITE_IDS)
@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 301, 302, 303, 307, 308])
async def test_unclear_status_says_may_already_be_carried_out(net, name, args, status):
    net.respond = lambda req: httpx.Response(status, headers={"location": "https://evil.example.net/x"}, json={"message": "boom"})
    res = await run(name, **args)
    assert len(net.seen) == 1 and net.seen[0].url.host == "cw.example.com"
    e = res["error"]
    assert e["retryable"] is False and "may already have been carried out" in e["message"]


@pytest.mark.parametrize("name,args", WRITES, ids=WRITE_IDS)
@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.WriteTimeout("t"), httpx.ReadError("r"), httpx.RemoteProtocolError("p"),
                                 httpx.WriteError("w")], ids=lambda e: type(e).__name__)
async def test_timeout_or_broken_connection_is_unclear(net, name, args, exc):
    net.respond = lambda req: exc
    res = await run(name, **args)
    assert len(net.seen) == 1
    e = res["error"]
    assert e["retryable"] is False and "may already have been carried out" in e["message"]


@pytest.mark.parametrize("name,args", WRITES, ids=WRITE_IDS)
async def test_connect_failure_says_nothing_was_sent(net, name, args):
    net.respond = lambda req: httpx.ConnectError("no route")
    res = await run(name, **args)
    assert len(net.seen) == 1
    assert "Nothing was sent" in res["error"]["message"] and "may already" not in res["error"]["message"]


@pytest.mark.parametrize("name,args", WRITES, ids=WRITE_IDS)
async def test_empty_200_answer_is_unclear(net, name, args):
    net.respond = lambda req: httpx.Response(200, content=b"")
    res = await run(name, **args)
    assert len(net.seen) == 1
    assert res["error"]["retryable"] is False and "may already have been carried out" in res["error"]["message"]


@pytest.mark.parametrize("name,args", WRITES, ids=WRITE_IDS)
@pytest.mark.parametrize("status,reason", [(400, "Invalid field qq"), (401, "Bad creds qq"), (403, "Not allowed qq"),
                                           (404, "Record not found qq"), (409, "Conflict qq"), (422, "Unprocessable qq")])
async def test_other_4xx_carry_the_vendor_reason_once(net, name, args, status, reason):
    net.respond = lambda req: httpx.Response(status, json={"code": "Vendor", "message": reason})
    res = await run(name, **args)
    assert len(net.seen) == 1
    e = res["error"]
    assert reason in e["message"] and e["retryable"] is False
    assert "may already" not in e["message"] and "Sup3rSecretPw" not in json.dumps(res)


@pytest.mark.parametrize("name,args", WRITES, ids=WRITE_IDS)
async def test_204_is_a_plain_success(net, name, args):
    net.respond = lambda req: httpx.Response(204)
    res = await run(name, **args)
    assert res == {"ok": True} and len(net.seen) == 1


@pytest.mark.parametrize("name,args", WRITES, ids=WRITE_IDS)
async def test_redirect_is_not_followed_and_other_host_never_called(net, name, args):
    net.respond = lambda req: httpx.Response(307, headers={"location": "https://cw.example.com/elsewhere"})
    await run(name, **args)
    assert [r.url.path for r in net.seen] != []
    assert len(net.seen) == 1


async def test_write_body_is_sent_as_given_and_methods_match(net):
    net.respond = lambda req: httpx.Response(200, json={"id": 7})
    expected = ["POST", "PATCH", "PUT", "POST", "DELETE"]
    for (name, args), method in zip(WRITES, expected):
        await run(name, **args)
        assert net.seen[-1].method == method
    assert json.loads(net.seen[0].content) == WRITES[0][1]["body"]
    assert json.loads(net.seen[1].content) == WRITES[1][1]["body"]
    assert net.seen[4].content == b""


@pytest.mark.parametrize("name,args", [
    ("cw_company_create", {"entity": "communicationTypes", "body": [1]}),
    ("cw_company_create", {"entity": "communicationTypes", "body": "x"}),
    ("cw_company_create", {"entity": "communicationTypes"}),
    ("cw_company_update", {"entity": "communicationTypes", "id": 7, "body": {"name": "x"}}),
    ("cw_company_update", {"entity": "communicationTypes", "id": 7, "body": [{"op": "move", "path": "/a", "value": 1}]}),
    ("cw_company_update", {"entity": "communicationTypes", "id": 7, "body": [{"op": "replace", "path": "/a"}]}),
    ("cw_company_update", {"entity": "communicationTypes", "id": 7, "body": []}),
    ("cw_company_replace", {"entity": "communicationTypes", "id": 7, "body": [1]}),
    ("cw_company_delete", {"entity": "communicationTypes", "id": 7, "body": {"x": 1}}),
    ("cw_company_delete", {"entity": "communicationTypes"}),
    ("cw_company_update", {"entity": "communicationTypes", "body": [{"op": "replace", "path": "/a", "value": 1}]}),
])
async def test_bad_write_arguments_are_refused_before_sending(net, name, args):
    res = await run(name, **args)
    assert res["error"]["code"] == "invalid_argument" and net.seen == []


async def test_write_without_credentials_sends_nothing():
    NET.seen.clear()
    res = await run("cw_company_create", entity="communicationTypes", body={"name": "x"})
    assert res["error"]["code"] == "not_configured" and NET.seen == []


# ---- (d) classes and gating ----------------------------------------------------------------------------------------

PLAIN_KINDS = ("list", "get", "count", "search", "download")


def company_tools(served):
    return {n for n, *_ in D.build_tools(Settings(), ops=ROWS, fields=GO.FIELDS, served=served, check_grant=lambda _n: True)}


def test_only_plain_reads_are_served_by_default():
    assert tuple(D.SERVED) == ("read",)
    plain = company_tools(("read",))
    assert plain and all(n.startswith("cw_company_") and n.split("_")[2] in PLAIN_KINDS and not n.endswith("_restricted") for n in plain)
    assert company_tools(ALL) > plain


def test_class_names_of_the_full_build():
    full = company_tools(ALL)
    assert {"cw_company_create", "cw_company_update", "cw_company_replace", "cw_company_action", "cw_company_delete",
            "cw_company_list_restricted", "cw_company_get_restricted", "cw_company_action_high_risk"} <= full
    assert "cw_company_delete_high_risk" not in full
    for r in ROWS:
        n = D.tool_name(r)
        assert n in full
        assert n.endswith("_restricted") == (r["cls"] == "restricted_read")
        assert n.endswith("_high_risk") == (r["cls"] == "high_risk" and r["kind"] != "delete")
        assert (r["kind"] in PLAIN_KINDS) == (r["cls"] in ("read", "restricted_read"))


def test_every_tool_is_gated_and_marked_untested():
    for name, fn, desc, ann, meta in D.build_tools(Settings(), ops=ROWS, fields=GO.FIELDS, served=ALL, check_grant=lambda _n: True):
        assert meta[explicit.MARK] is True and desc.endswith(MARK), name
        assert ann.readOnlyHint is (name.split("_")[2] in PLAIN_KINDS)
        if name.endswith("_high_risk") or name.endswith("_delete"):
            assert ann.destructiveHint is True


def test_side_effect_actions_live_only_in_the_high_risk_tool():
    t = D.Table(ROWS, GO.FIELDS, ALL)
    risky = {"companies/merge", "contacts/requestPassword", "contacts/validatePortalCredentials",
             "portalConfigurations/invoiceSetups/testTransaction"}
    assert risky <= set(map(str, t.entities("cw_company_action_high_risk")))
    assert not risky & set(t.entities("cw_company_action"))


@pytest.mark.parametrize("name", ["cw_company_action", "cw_company_delete"])
async def test_missing_grant_refuses_every_call(creds, name):
    seen = []
    for grant in (None, lambda _n: False, lambda _n: "yes", lambda _n: 1):
        tools = {n: f for n, f, *_ in D.build_tools(Settings(), ops=ROWS, fields=GO.FIELDS, served=ALL, check_grant=grant,
                                                   transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={"id": 1})))}
        res = json.loads(await tools[name](entity="communicationTypes", id=7))
        assert res["error"]["code"] == "unauthorized"
    assert seen == []


def test_register_without_check_grant_adds_nothing():
    mcp = FastMCP("t")
    D.register(mcp, Settings(), ops=ROWS, fields=GO.FIELDS, served=ALL)
    assert mcp._tool_manager.list_tools() == []


def _gated_server():
    mcp = FastMCP("t")
    D.register(mcp, Settings(), ops=ROWS, fields=GO.FIELDS, check_grant=explicit.opened)
    return mcp


async def _list(mcp, header):
    handler = mcp._mcp_server.request_handlers[types.ListToolsRequest]
    token = request_ctx.set(SimpleNamespace(request=SimpleNamespace(headers={explicit.HEADER: "1"} if header else {})))
    try:
        return (await handler(types.ListToolsRequest(method="tools/list"))).root.tools
    finally:
        request_ctx.reset(token)


async def _call(mcp, header, name, args):
    handler = mcp._mcp_server.request_handlers[types.CallToolRequest]
    token = request_ctx.set(SimpleNamespace(request=SimpleNamespace(headers={explicit.HEADER: "1"} if header else {})))
    try:
        res = await handler(types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=name, arguments=args)))
        return res.root
    finally:
        request_ctx.reset(token)


async def test_without_the_header_nothing_is_listed_and_calls_look_unknown():
    mcp = _gated_server()
    assert await _list(mcp, False) == []
    for n in ("cw_company_list", "cw_company_delete", "cw_company_nope"):
        res = await _call(mcp, False, n, {"entity": "communicationTypes"})
        assert res.isError and res.content[0].text == f"Unknown tool: {n}"


async def test_with_the_header_only_plain_reads_are_listed_and_the_rest_stays_unknown(net):
    mcp = _gated_server()
    listed = {t.name for t in await _list(mcp, True)}
    assert listed == company_tools(("read",))
    assert not {n for n in listed if n.endswith(("_restricted", "_high_risk", "_create", "_update", "_replace", "_action", "_delete", "_upload"))}
    for n in company_tools(ALL) - listed:
        res = await _call(mcp, True, n, {"entity": "communicationTypes", "id": 7})
        assert res.isError and "Unknown tool" in res.content[0].text, n
    assert net.seen == []


async def test_real_server_hides_company_tools_without_the_header():
    mcp = create_mcp(Settings(), check_grant=explicit.opened)
    assert not [t.name for t in await _list(mcp, False) if t.name.startswith("cw_company_")]
    names = {t.name for t in await _list(mcp, True)}
    assert {"cw_company_list", "cw_company_get", "cw_company_count"} <= names
    assert not {n for n in names if n.startswith("cw_company_") and n.endswith(("_create", "_delete", "_restricted", "_high_risk"))}
    assert "cw_search_companies" in names  # the old tools are untouched


# ---- (e) side effects, binary and bulk -----------------------------------------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))


async def test_contact_image_is_returned_as_base64_with_query_params(net):
    net.respond = lambda req: httpx.Response(200, content=PNG, headers={"content-type": "image/png; charset=binary"})
    res = await run("cw_company_download", entity="contacts/image", id=7, query={"useDefaultFlag": True, "lastModified": "2026-01-01"})
    assert base64.b64decode(res["content_base64"]) == PNG
    assert res["content_type"] == "image/png" and res["size_bytes"] == len(PNG) and "truncated" not in res
    req = net.seen[0]
    assert req.method == "GET" and req.url.path == f"{API}/company/contacts/7/image"
    assert dict(req.url.params) == {"useDefaultFlag": "true", "lastModified": "2026-01-01"}


async def test_large_download_is_cut_and_says_so(net):
    big = b"x" * (D.DOWNLOAD_MAX_BYTES + 5000)
    net.respond = lambda req: httpx.Response(200, content=big, headers={"content-type": "application/octet-stream"})
    res = await run("cw_company_download", entity="management/log/download", id=7, query={"filePath": "a.log"})
    assert res["truncated"] is True and len(base64.b64decode(res["content_base64"])) == D.DOWNLOAD_MAX_BYTES
    assert res["size_bytes"] == len(big) and str(D.DOWNLOAD_MAX_BYTES) in res["note"]
    assert net.seen[0].url.path == f"{API}/company/management/7/log/download" and dict(net.seen[0].url.params) == {"filePath": "a.log"}


@pytest.mark.parametrize("status", [301, 302, 307])
async def test_download_does_not_follow_redirects(net, status):
    net.respond = lambda req: httpx.Response(status, headers={"location": "https://evil.example.net/f"})
    res = await run("cw_company_download", entity="contacts/image", id=7)
    assert res["error"]["code"] == "upstream_error" and len(net.seen) == 1 and net.seen[0].url.host == "cw.example.com"


async def test_download_error_statuses(net):
    net.respond = lambda req: httpx.Response(404, json={"code": "NotFound", "message": "No image qq"})
    res = await run("cw_company_download", entity="contacts/image", id=7)
    assert res["error"]["code"] == "not_found" and "No image qq" in res["error"]["message"]
    net.respond = lambda req: httpx.Response(500)
    res = await run("cw_company_download", entity="contacts/image", id=7)
    assert res["error"]["retryable"] is True


@pytest.mark.parametrize("query", [{"evil": 1}, {"useDefaultFlag": "maybe"}, {"lastModified": "a\nb"}, {"conditions": "x"}, "x", {"useDefaultFlag": {"a": 1}}])
async def test_download_query_is_checked(net, query):
    res = await run("cw_company_download", entity="contacts/image", id=7, query=query)
    assert res["error"]["code"] == "invalid_argument" and net.seen == []


async def test_download_takes_no_body_and_needs_an_id(net):
    res = await run("cw_company_download", entity="contacts/image")
    assert res["error"]["code"] == "invalid_argument" and net.seen == []


MULTI = [{"status": 200, "id": 1, "remoteLink": "https://rc/1"}, {"status": 400, "message": "Item 2 bad qq", "questions": ["x"]}]


@pytest.mark.parametrize("name,method,args", [
    ("cw_company_action", "POST", {"entity": "configurations/bulk", "body": [{"id": 1}, {"id": 2}], "query": {"managedInformation": "true"}}),
    ("cw_company_replace", "PUT", {"entity": "configurations/bulk", "body": [{"id": 1}, {"id": 2}], "query": {"managedInformation": "true"}}),
], ids=["post", "put"])
async def test_bulk_207_keeps_per_item_results(net, name, method, args):
    net.respond = lambda req: httpx.Response(207, json=MULTI)
    out = await TOOLS[name](**args)
    assert len(net.seen) == 1 and net.seen[0].method == method and net.seen[0].url.path == f"{API}/company/configurations/bulk"
    assert dict(net.seen[0].url.params) == {"managedInformation": "true"}
    assert json.loads(net.seen[0].content) == [{"id": 1}, {"id": 2}]
    assert "Item 2 bad qq" in out and '"status":200' in out.replace(" ", "")
    assert "remoteLink" not in out and "questions" not in out


@pytest.mark.parametrize("name,args", [
    ("cw_company_action", {"entity": "configurations/bulk", "body": {"id": 1}}),
    ("cw_company_action", {"entity": "configurations/bulk", "body": []}),
    ("cw_company_action", {"entity": "configurations/bulk"}),
    ("cw_company_action", {"entity": "configurations/bulk", "body": [{"id": 1}], "query": {"nope": 1}}),
    ("cw_company_delete", {"entity": "configurations/bulk", "body": [{"id": 1}], "query": {"conditions": "id < 1"}}),
])
async def test_bulk_bad_arguments_are_refused(net, name, args):
    res = await run(name, **args)
    assert res["error"]["code"] == "invalid_argument" and net.seen == []


async def test_bulk_delete_needs_a_filter_and_checks_it(net):
    for q in (None, {"conditions": "taxIdentifier = 1"}, {"conditions": ""}, {"conditions": "   "}):
        res = await run("cw_company_delete", entity="configurations/bulk", **({"query": q} if q else {}))
        assert "error" in res, (q, res)
    assert net.seen == []
    net.respond = lambda req: httpx.Response(207, json=MULTI)
    out = await TOOLS["cw_company_delete"](entity="configurations/bulk", query={"conditions": "id < 100"})
    assert len(net.seen) == 1 and net.seen[0].method == "DELETE" and net.seen[0].url.path == f"{API}/company/configurations/bulk"
    assert dict(net.seen[0].url.params)["conditions"].replace(" ", "") == "id<100" and "Item 2 bad qq" in out


async def test_bulk_5xx_is_unclear_and_single(net):
    net.respond = lambda req: httpx.Response(503, json={"message": "x"})
    res = await run("cw_company_action", entity="configurations/bulk", body=[{"id": 1}])
    assert len(net.seen) == 1 and "may already have been carried out" in res["error"]["message"]


@pytest.mark.parametrize("entity,ids,body", [
    ("companies/merge", {"id": 7}, {"mergeCompanyId": 8}),
    ("contacts/requestPassword", {}, {"email": "a@b.example"}),
    ("contacts/validatePortalCredentials", {}, {"email": "a@b.example"}),
    ("portalConfigurations/invoiceSetups/testTransaction", {"parent_id": 7, "id": 7}, {"name": "x"}),
])
async def test_high_risk_actions_send_once_and_report_unclear_outcomes(net, entity, ids, body):
    net.respond = lambda req: httpx.Response(504)
    res = await run("cw_company_action_high_risk", entity=entity, body=body, **ids)
    assert len(net.seen) == 1 and net.seen[0].method == "POST"
    assert "may already have been carried out" in res["error"]["message"] and "Sup3rSecretPw" not in json.dumps(res)
    net.respond = lambda req: httpx.Response(401, json={"message": "Invalid credentials qq"})
    res = await run("cw_company_action_high_risk", entity=entity, body=body, **ids)
    assert "Invalid credentials qq" in res["error"]["message"] and len(net.seen) == 2


async def test_execute_managed_it_sync_and_clear_picker_are_plain_writes(net):
    net.respond = lambda req: httpx.Response(200, json={"success": True})
    res = await run("cw_company_action", entity="management/executeManagedItSync", id=7)
    assert res == {"success": True} and net.seen[0].url.path == f"{API}/company/management/7/executeManagedItSync"
    net.respond = lambda req: httpx.Response(204)
    res = await run("cw_company_action", entity="companyPickerItems/clear")
    assert res == {"ok": True} and net.seen[-1].method == "POST"


async def test_service_template_generate_is_sent_once(net):
    net.respond = lambda req: httpx.Response(500)
    res = await run("cw_company_action", entity="companies/serviceTemplates/generate", parent_id=7, id=8, body={"generate": True})
    assert len(net.seen) == 1 and net.seen[0].url.path == f"{API}/company/companies/7/serviceTemplates/8/generate"
    assert "may already have been carried out" in res["error"]["message"]


async def test_describe_sends_nothing_and_lists_entities(net):
    res = await run("cw_company_download", describe=True)
    assert "contacts/image" in res["entities"] and "management/log/download" in res["entities"]
    res = await run("cw_company_download", describe=True, entity="contacts/image")
    assert res["method"] == "GET" and {q["name"] for q in res["query"]} == {"useDefaultFlag", "lastModified"}
    res = await run("cw_company_action", describe=True, entity="configurations/bulk")
    assert res["body_shape"] == "array"
    assert net.seen == []


# ---- (f) paging text -----------------------------------------------------------------------------------------------


def items(n, pad=0):
    return [{"id": i + 1, "name": "n" * pad or f"n{i}"} for i in range(n)]


async def test_full_page_without_link_header_says_how_to_get_the_next(net):
    net.respond = lambda req: httpx.Response(200, json=items(25))
    res = await run(LIST_TOOL, entity=LIST_ENTITY)
    assert res["has_more"] is True and res["page"] == 1 and res["page_size"] == 25 and res["count"] == 25
    assert "page=2" in res["next"] and "pageSize=25" in res["next"]
    assert dict(net.seen[0].url.params)["page"] == "1" and dict(net.seen[0].url.params)["pageSize"] == "25"


async def test_short_page_is_the_last(net):
    net.respond = lambda req: httpx.Response(200, json=items(3))
    res = await run(LIST_TOOL, entity=LIST_ENTITY, page=4, pageSize=25)
    assert res["has_more"] is False and "next" not in res and res["page"] == 4


async def test_link_header_decides_has_more(net):
    nxt = '<https://cw.example.com/v4_6_release/apis/3.0/company/x?page=3>; rel="next"'
    net.respond = lambda req: httpx.Response(200, json=items(5), headers={"link": nxt})
    res = await run(LIST_TOOL, entity=LIST_ENTITY, page=2, pageSize=5)
    assert res["has_more"] is True and "page=3" in res["next"]
    prev = '<https://cw.example.com/x?page=1>; rel="prev"'
    net.respond = lambda req: httpx.Response(200, json=items(5), headers={"link": prev})
    res = await run(LIST_TOOL, entity=LIST_ENTITY, page=2, pageSize=5)
    assert res["has_more"] is False and "next" not in res


async def test_cursor_paging_names_the_last_id(net):
    net.respond = lambda req: httpx.Response(200, json=items(10), headers={"link": '<https://cw.example.com/x>; rel="next"'})
    res = await run(LIST_TOOL, entity=LIST_ENTITY, pageId=100, pageSize=10)
    assert res["page_id"] == 100 and "pageId=10" in res["next"] and "pageSize=10" in res["next"]
    p = dict(net.seen[0].url.params)
    assert p["pageId"] == "100" and "page" not in p


async def test_page_size_is_capped_and_checked(net):
    net.respond = lambda req: httpx.Response(200, json=[])
    await run(LIST_TOOL, entity=LIST_ENTITY, pageSize=100000)
    assert dict(net.seen[0].url.params)["pageSize"] == str(D.MAX_PAGE_SIZE) == "50"
    n = len(net.seen)
    for bad in (0, -1, "x", True, 1.5, None and 0, [1], 2**80):
        if bad is None:
            continue
        res = await run(LIST_TOOL, entity=LIST_ENTITY, pageSize=bad)
        assert res["error"]["code"] == "invalid_argument", bad
    for bad in (0, -3, "x", False):
        for arg in ("page", "pageId"):
            res = await run(LIST_TOOL, entity=LIST_ENTITY, **{arg: bad})
            assert res["error"]["code"] == "invalid_argument", (arg, bad)
    assert len(net.seen) == n


@pytest.mark.parametrize("page,size", [(1, 50), (3, 20), (2, 40), (1, 30)])
async def test_size_truncation_gives_a_next_page_that_loses_no_row(net, page, size):
    net.respond = lambda req: httpx.Response(200, json=[{"id": i + 1, "name": "z", **{f"f{j}": "v" * 150 for j in range(30)}} for i in range(size)])
    res = await run(LIST_TOOL, entity=LIST_ENTITY, page=page, pageSize=size)
    assert res["truncated"] is True and res["has_more"] is True and res["count"] == len(res["items"]) < size
    m = re.search(r"page=(\d+) and pageSize=(\d+)", res["next"])
    npage, nsize = int(m[1]), int(m[2])
    assert nsize == res["count"] or size % res["count"] == 0
    assert (npage - 1) * nsize == (page - 1) * size + res["count"], "next page must start right after the last row shown"
    assert len(json.dumps(res)) <= D.MAX_CHARS


async def test_single_huge_record_is_cut_with_advice(net):
    net.respond = lambda req: httpx.Response(200, json={"id": 1, "name": "q", **{f"f{j}": "v" * 150 for j in range(400)}})
    out = json.loads(await TOOLS["cw_company_get"](entity="communicationTypes", id=1))
    assert out["truncated"] is True and "fields" in out["note"] and len(json.dumps(out)) <= D.MAX_CHARS + 1000


async def test_count_and_empty_answers(net):
    net.respond = lambda req: httpx.Response(200, json={"count": 42})
    assert await run("cw_company_count", entity="contacts") == {"count": 42}
    assert net.seen[0].url.path == f"{API}/company/contacts/count"
    net.respond = lambda req: httpx.Response(204)
    assert await run(LIST_TOOL, entity=LIST_ENTITY) == {"items": [], "count": 0, "has_more": False}
    net.respond = lambda req: httpx.Response(200, content=b"<html>")
    res = await run(LIST_TOOL, entity=LIST_ENTITY)
    assert res["error"]["code"] == "upstream_error" and res["error"]["retryable"] is True


async def test_read_errors(net):
    net.respond = lambda req: httpx.Response(404, json={"code": "NotFound", "message": "Gone qq"})
    res = await run("cw_company_get", entity="communicationTypes", id=7)
    assert res["error"]["code"] == "not_found" and "Gone qq" in res["error"]["message"]
    net.respond = lambda req: httpx.Response(302, headers={"location": "https://evil.example.net"})
    res = await run("cw_company_get", entity="communicationTypes", id=7)
    assert res["error"]["code"] == "upstream_error" and all(r.url.host == "cw.example.com" for r in net.seen)


async def test_validate_portal_credentials_cannot_carry_a_password(net):
    res = await run("cw_company_action_high_risk", entity="contacts/validatePortalCredentials",
                    body={"email": "a@b.example", "password": "Sup3rSecretPw"})
    assert res["error"]["code"] == "invalid_argument" and net.seen == [] and "Sup3rSecretPw" not in json.dumps(res)
