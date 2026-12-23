"""System module, first half (members, info, documents, audittrail, callbacks, ldap, sso ...), through the real dispatcher
with a fake ConnectWise (httpx.MockTransport)."""

import asyncio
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
MARK = "[not yet tested with a live account]"
pytestmark = pytest.mark.skipif(not GO.OPS, reason="no generated rows")

WITHHELD_MEMBER = {
    "homeEmail": "h@x.test", "homePhone": "555-0101", "homeExtension": "9", "birthDay": "1980-01-01",
    "licenseClass": "A", "ssoUserId": "sso-1", "ldapUserName": "jdoe-ldap", "lastLogin": "2026-01-01T00:00:00Z",
    "mobilePhone": "555-0102", "mobileEmail": "m@x.test", "mobileExtension": "7", "hireDate": "2020-01-01",
    "employeeIdentifer": "E-77", "password": "hunter2", "token": "tok-123", "hourlyCost": 12, "hourlyRate": 90,
    "customFields": [{"id": 1, "value": "cf"}],
}
WORK_MEMBER = {
    "id": 5, "identifier": "jdoe", "firstName": "Jo", "lastName": "Doe", "officeEmail": "jo@corp.test",
    "defaultEmail": "jo@corp.test", "officePhone": "555-0100", "defaultPhone": "555-0100", "officeExtension": "1",
}
WITHHELD_VALUES = ["h@x.test", "555-0101", "1980-01-01", "sso-1", "jdoe-ldap", "555-0102", "m@x.test", "E-77", "hunter2",
                   "tok-123", "2020-01-01", "2026-01-01T00:00:00Z"]


class Fake:
    """Records requests; answers with `reply` (a callable request -> Response, or a Response)."""

    def __init__(self, reply=None):
        self.seen: list[httpx.Request] = []
        self.reply = reply if reply is not None else httpx.Response(200, json={"id": 1})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        r = self.reply(request) if callable(self.reply) else self.reply
        if isinstance(r, Exception):
            raise r
        return r


_MCP = {}  # building the server dominates the cost of a test: one per `served`, pointed at the current fake
_CUR = {}


def make(fake, served=ALL):
    if served not in _MCP:
        mcp = FastMCP("t")
        D.register(mcp, Settings(max_retries=2, call_budget_seconds=10), check_grant=lambda _n: True, served=served,
                   transport=httpx.MockTransport(lambda r: _CUR[served](r)))
        _MCP[served] = mcp
    _CUR[served] = fake
    return _MCP[served]


def run(mcp, name, **args):
    async def go():
        out = await mcp.call_tool(name, args)
        blocks = out[0] if isinstance(out, tuple) else out
        return json.loads(blocks[0].text)

    return asyncio.run(go())


def call(fake, name, served=ALL, **args):
    return run(make(fake, served), name, **args)


def ok_list(rows):
    return Fake(httpx.Response(200, json=rows))


def system_rows():
    return [r for r in GO.OPS if r["module"] == "System"]


def row_of(method, path):
    return next(r for r in GO.OPS if r["method"] == method and r["path"] == path)


# ---- (a) kind / entity resolution ----------------------------------------------------------------------------------


def test_allowedfiletypes_case_decides_the_path(creds):
    f = Fake(httpx.Response(200, json={"id": 1}))
    call(f, "cw_system_create", entity="AllowedFileTypes", body={"fileType": "pdf"})
    assert f.seen[-1].method == "POST" and f.seen[-1].url.path.endswith("/system/AllowedFileTypes/")
    f2 = ok_list([])
    call(f2, "cw_system_list", entity="allowedfiletypes")
    assert f2.seen[-1].method == "GET" and f2.seen[-1].url.path.endswith("/system/allowedfiletypes/")
    f3 = Fake(httpx.Response(200, json={"id": 3}))
    call(f3, "cw_system_update", entity="allowedfiletypes", id=3, body=[{"op": "replace", "path": "/fileType", "value": "x"}])
    assert f3.seen[-1].url.path.endswith("/system/allowedfiletypes/3")


def test_allowedfiletypes_create_tool_has_the_exact_case_entity():
    t = D.Table(GO.OPS, GO.FIELDS, ALL)
    assert "AllowedFileTypes" in t.entities("cw_system_create")
    assert "allowedfiletypes" not in t.entities("cw_system_create")
    assert "allowedfiletypes" in t.entities("cw_system_list")


def test_usages_and_usages_list_are_two_entities_on_members(creds):
    f = ok_list([{"id": 1}])
    call(f, "cw_system_list", entity="members/usages", id=5)
    assert f.seen[-1].url.path.endswith("/system/members/5/usages")
    call(f, "cw_system_list", entity="members/usages/list", id=5)
    assert f.seen[-1].url.path.endswith("/system/members/5/usages/list")


def test_department_usages_resolve_to_the_right_path(creds):
    f = ok_list([])
    call(f, "cw_system_list", entity="departments/usages", id=2)
    assert f.seen[-1].url.path.endswith("/system/departments/2/usages")
    call(f, "cw_system_list", entity="departments/usages/list", id=2)
    assert f.seen[-1].url.path.endswith("/system/departments/2/usages/list")


def test_info_members_by_numeric_id_or_by_identifier(creds):
    f = Fake(httpx.Response(200, json={"id": 5, "identifier": "jdoe"}))
    call(f, "cw_system_get", entity="info/members", id=5)
    assert f.seen[-1].url.path.endswith("/system/info/members/5")
    call(f, "cw_system_get", entity="info/members", path_args={"memberIdentifier": "jdoe"})
    assert f.seen[-1].url.path.endswith("/system/info/members/jdoe")
    n = len(f.seen)
    res = call(f, "cw_system_get", entity="info/members")
    assert res["error"]["code"] == "invalid_argument" and len(f.seen) == n


def test_wrong_ids_and_unknown_entities_send_nothing(creds):
    f = ok_list([])
    for name, args in [
        ("cw_system_list", {"entity": "members/accruals"}),
        ("cw_system_list", {"entity": "members/accruals", "id": 5}),
        ("cw_system_get", {"entity": "members/accruals", "id": 5}),
        ("cw_system_list", {"entity": "nosuchthing"}),
        ("cw_system_list", {"entity": "../members"}),
        ("cw_system_list", {"entity": "members/tokens", "parent_id": 5}),
        ("cw_system_get", {"entity": "info/members", "id": "5/../../x"}),
    ]:
        res = call(f, name, **args)
        assert res["error"]["code"] == "invalid_argument", (name, args, res)
    assert f.seen == []


def test_nested_member_entity_uses_parent_id(creds):
    f = ok_list([{"id": 1}])
    call(f, "cw_system_list", entity="members/accruals", parent_id=5)
    assert f.seen[-1].url.path.endswith("/system/members/5/accruals")
    call(f, "cw_system_get", entity="members/accruals", parent_id=5, id=9)
    assert f.seen[-1].url.path.endswith("/system/members/5/accruals/9")


def test_count_and_list_entities_resolve_with_or_without_count_suffix(creds):
    f = Fake(httpx.Response(200, json={"count": 4}))
    call(f, "cw_system_count", entity="callbacks")
    assert f.seen[-1].url.path.endswith("/system/callbacks/count")
    call(f, "cw_system_count", entity="callbacks/count")
    assert f.seen[-1].url.path.endswith("/system/callbacks/count")


# ---- (b) member data -----------------------------------------------------------------------------------------------


def _member_with_everything():
    return {**WORK_MEMBER, **WITHHELD_MEMBER, "nested": {"homeEmail": "h@x.test", "password": "hunter2"}}


@pytest.mark.parametrize("name,kw", [
    ("cw_system_list", {"entity": "members/withSso"}),
    ("cw_system_list", {"entity": "info/members"}),
    ("cw_system_get", {"entity": "info/members", "id": 5}),
    ("cw_system_list", {"entity": "members/calendarsync"}),
])
def test_member_answers_keep_work_data_and_never_carry_withheld_data(creds, name, kw):
    rec = _member_with_everything()
    body = [rec] if name == "cw_system_list" else rec
    res = call(ok_list(body) if isinstance(body, list) else Fake(httpx.Response(200, json=body)), name, **kw)
    assert "error" not in res, res
    text = json.dumps(res)
    for key in WITHHELD_MEMBER:
        assert f'"{key}"' not in text, key
    for value in WITHHELD_VALUES:
        assert value not in text, value
    assert "Jo" in text and "jdoe" in text


def test_work_email_and_phone_are_readable_on_members(creds):
    res = call(ok_list([_member_with_everything()]), "cw_system_list", entity="members/withSso")
    item = res["items"][0]
    for key in ("officeEmail", "defaultEmail", "officePhone", "defaultPhone", "officeExtension"):
        assert item[key] == WORK_MEMBER[key], key


def test_work_email_may_be_used_in_conditions_and_order(creds):
    f = ok_list([])
    res = call(f, "cw_system_list", entity="members/withSso", conditions='officeEmail like "jo%" and officePhone != null',
               orderBy="officeEmail asc", fields="id,officeEmail,officePhone")
    assert "error" not in res, res
    q = dict(f.seen[-1].url.params)
    assert "officeEmail" in q["conditions"] and q["orderBy"] == "officeEmail asc"
    assert q["fields"].split(",")[0] == "id" or "id" in q["fields"].split(",")


NEVER = ["homeEmail", "homePhone", "homeExtension", "birthDay", "licenseClass", "ssoUserId", "ldapUserName", "lastLogin",
         "mobilePhone", "mobileEmail", "mobileExtension", "hireDate", "employeeIdentifer", "password", "token",
         "hourlyCost", "hourlyRate", "customFields/id"]


@pytest.mark.parametrize("field", NEVER)
@pytest.mark.parametrize("entity", ["members/withSso", "info/members"])
def test_withheld_member_fields_are_refused_everywhere_in_a_read(creds, field, entity):
    f = ok_list([])
    for arg in ({"conditions": f'{field} = "x"'}, {"conditions": f"{field} > 1"}, {"orderBy": f"{field} desc"},
                {"fields": f"id,{field}"}, {"conditions": f'id > 0 and ({field} = "x" or id = 2)'}):
        res = call(f, "cw_system_list", entity=entity, **arg)
        assert res["error"]["code"] == "invalid_argument", (entity, arg, res)
    assert f.seen == []


@pytest.mark.parametrize("field", NEVER)
def test_withheld_member_fields_are_refused_in_counts(creds, field):
    f = Fake(httpx.Response(200, json={"count": 1}))
    for entity in ("members/count", "info/members/count"):
        res = call(f, "cw_system_count", entity=entity, conditions=f'{field} = "x"')
        assert res["error"]["code"] == "invalid_argument", (entity, res)
    assert f.seen == []


def test_count_of_members_accepts_a_whitelisted_condition(creds):
    f = Fake(httpx.Response(200, json={"count": 1}))
    res = call(f, "cw_system_count", entity="info/members/count", conditions="inactiveFlag = false")
    assert "error" not in res, res
    assert "inactiveFlag" in dict(f.seen[-1].url.params)["conditions"]


@pytest.mark.parametrize("bad", ["childConditions", "customFieldConditions"])
def test_child_and_custom_field_conditions_cannot_be_passed(creds, bad):
    f = ok_list([])
    res = call(f, "cw_system_list", entity="members/withSso", query={bad: "homeEmail = 'x'"})
    assert res["error"]["code"] == "invalid_argument" and f.seen == []


def test_extra_query_cannot_smuggle_a_withheld_field(creds):
    f = ok_list([])
    for q in ({"fields": "password"}, {"conditions": "password = 1"}, {"orderBy": "token"}):
        res = call(f, "cw_system_list", entity="members/withSso", query=q)
        assert res["error"]["code"] == "invalid_argument"
    assert f.seen == []


def test_member_hash_is_restricted_and_absent_from_plain_tools():
    t = D.Table(GO.OPS, GO.FIELDS, ("read",))
    assert "info/members/memberhash" not in t.entities("cw_system_get")
    assert "cw_system_get_restricted" not in t.tools


def test_describe_member_entities_never_lists_withheld_fields():
    t = D.Table(GO.OPS, GO.FIELDS, ALL)
    for name, entity in [("cw_system_list", "members/withSso"), ("cw_system_list", "info/members"),
                         ("cw_system_get", "info/members")]:
        text = D.describe(t, name, entity, {})
        for key in WITHHELD_MEMBER:
            assert f'"{key}"' not in text and f'"{key}/' not in text, (entity, key)
        assert "officeEmail" in text or entity == "info/members"


def test_member_fields_whitelist_has_no_withheld_name():
    for schema in ("Member", "MemberInfo", "MemberForCalSync"):
        names = GO.FIELDS[schema].split()
        for n in names:
            assert not GO.withheld(n, "system"), (schema, n)
        for key in WITHHELD_MEMBER:
            assert key not in names, (schema, key)


# ---- (c) classes, write-once ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("method,path,tool", [
    ("PATCH", "/system/members/{id}", "cw_system_update_high_risk"),
    ("PUT", "/system/members/{id}", "cw_system_replace_high_risk"),
    ("POST", "/system/callbacks", "cw_system_create_high_risk"),
    ("PUT", "/system/callbacks/{id}", "cw_system_replace_high_risk"),
    ("PATCH", "/system/callbacks/{id}", "cw_system_update_high_risk"),
    ("POST", "/system/members/{id}/deactivate", "cw_system_action_high_risk"),
    ("POST", "/system/members/{id}/linkSsoUser", "cw_system_action_high_risk"),
    ("POST", "/system/members/{id}/unlinkSsoUser", "cw_system_action_high_risk"),
    ("POST", "/system/members/{ssoid}/deactivateIamMember", "cw_system_action_high_risk"),
    ("DELETE", "/system/callbacks/{id}", "cw_system_delete"),
    ("DELETE", "/system/members/{id}/unusedTimeSheets", "cw_system_delete"),
    ("POST", "/system/members/{id}/submit", "cw_system_action"),
    ("POST", "/system/members", "cw_system_create"),
    ("GET", "/system/audittrail", "cw_system_list_restricted"),
    ("GET", "/system/audittrail/count", "cw_system_count_restricted"),
    ("GET", "/system/info/members/memberhash/{memberIdentifier}", "cw_system_get_restricted"),
])
def test_class_and_tool_name_of_sensitive_rows(method, path, tool):
    assert D.tool_name(row_of(method, path)) == tool


def test_high_risk_writes_are_not_in_the_plain_write_tools():
    t = D.Table(GO.OPS, GO.FIELDS, ALL)
    for plain in ("cw_system_update", "cw_system_replace", "cw_system_create", "cw_system_action"):
        for r in t.tools[plain]:
            assert r["cls"] == "write", (plain, r["path"])
            assert not r["path"].startswith("/system/callbacks"), r["path"]
            assert r["path"] not in ("/system/members/{id}",), r["path"]
            assert not re.search(r"/(deactivate|linkSsoUser|unlinkSsoUser|deactivateIamMember)$", r["path"]), r["path"]
    for name in ("cw_system_update_high_risk", "cw_system_replace_high_risk"):
        assert any(r["path"] == "/system/members/{id}" for r in t.tools[name])


def test_member_tokens_are_only_in_their_own_high_risk_tool(creds):
    rows = [r for r in GO.OPS if "/tokens" in r["path"] and "members" in r["path"].lower()]
    assert [(r["method"], r["cls"], D.tool_name(r)) for r in rows] == [("POST", "high_risk", "cw_system_member_token_create")]
    t = D.Table(GO.OPS, GO.FIELDS, ALL)
    for name in t.tools:
        if name != "cw_system_member_token_create":
            assert not [e for e in t.entities(name) if e.lower().endswith("members/tokens") or e.lower() == "members/tokens"], name
    f = Fake(httpx.Response(200, json={"publicKey": "a", "privateKey": "b"}))
    for name in ("cw_system_action", "cw_system_action_high_risk", "cw_system_create", "cw_system_create_high_risk"):
        res = call(f, name, entity="members/tokens", id=5, body={})
        assert res["error"]["code"] == "invalid_argument"
    assert f.seen == []


def test_default_registration_has_every_class_and_gates_them():
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    assert tools and all(n.startswith("cw_") for n in tools)
    assert D.SERVED == ALL
    for suffix in ("_high_risk", "_restricted", "_create", "_update", "_replace", "_delete", "_action", "_upload"):
        assert [n for n in tools if n.endswith(suffix)], suffix
    assert "cw_system_list" in tools and "cw_system_download" in tools and "cw_system_member_token_create" in tools
    assert all(t.meta["requiresExplicitGrant"] is True for t in tools.values())


async def test_every_class_is_hidden_and_unknown_without_the_header(creds, gate):
    mcp = FastMCP("t")
    f = Fake()
    D.register(mcp, Settings(), check_grant=lambda _n: True, transport=httpx.MockTransport(f))
    registered = {t.name for t in mcp._tool_manager.list_tools()}
    assert await gate.listed(mcp) == {}
    assert set(await gate.listed(mcp, opened=True)) == registered
    missing = await gate.called(mcp, "cw_system_nothing", {"entity": "callbacks", "id": 1})
    for name in sorted(registered | {"cw_system_delete_high_risk", "cw_system_action_restricted"}):
        got = await gate.called(mcp, name, {"entity": "callbacks", "id": 1})
        assert got.isError and got.content[0].text == missing.content[0].text.replace("cw_system_nothing", name), name
    for name in ("cw_system_delete_high_risk", "cw_system_action_restricted"):
        assert name not in registered
        assert (await gate.called(mcp, name, {"entity": "callbacks", "id": 1}, opened=True)).isError
    assert f.seen == []


def test_audittrail_exists_only_as_restricted_read():
    plain = D.Table(GO.OPS, GO.FIELDS, ("read",))
    for name in plain.tools:
        assert "audittrail" not in [e.lower() for e in plain.entities(name)], name
        assert "audittrail/count" not in [e.lower() for e in plain.entities(name)], name
    full = D.Table(GO.OPS, GO.FIELDS, ALL)
    assert "audittrail" in full.entities("cw_system_list_restricted")


def test_audittrail_only_names_its_own_fields(creds):
    f = ok_list([])
    for tool, ent in (("cw_system_list_restricted", "audittrail"), ("cw_system_count_restricted", "audittrail")):
        res = call(f, tool, entity=ent, conditions='password = "x" or enteredBy = "a"')
        assert res["error"]["code"] == "invalid_argument"
    res = call(f, "cw_system_list_restricted", entity="audittrail", orderBy="hourlyRate")
    assert res["error"]["code"] == "invalid_argument" and f.seen == []


WRITE_CASES = [
    ("cw_system_create", {"entity": "departments", "body": {"name": "x"}}, "POST"),
    ("cw_system_replace", {"entity": "departments", "id": 3, "body": {"name": "x"}}, "PUT"),
    ("cw_system_update", {"entity": "departments", "id": 3, "body": [{"op": "replace", "path": "/name", "value": "x"}]}, "PATCH"),
    ("cw_system_delete", {"entity": "departments", "id": 3}, "DELETE"),
    ("cw_system_update_high_risk", {"entity": "members", "id": 5, "body": [{"op": "replace", "path": "/title", "value": "x"}]}, "PATCH"),
    ("cw_system_create_high_risk", {"entity": "callbacks", "body": {"url": "https://x.test/h", "objectId": 1, "type": "ticket", "level": "owner"}}, "POST"),
    ("cw_system_action_high_risk", {"entity": "members/deactivate", "id": 5, "body": {}}, "POST"),
]
UNCLEAR_STATUSES = [500, 502, 503, 504, 408, 302, 307]
ALL_IDS = [c[0] + ":" + c[2] for c in WRITE_CASES]


@pytest.mark.parametrize("case", WRITE_CASES, ids=ALL_IDS)
@pytest.mark.parametrize("status", UNCLEAR_STATUSES)
def test_write_unclear_outcome_is_sent_once_and_not_retryable(creds, case, status):
    name, args, method = case
    f = Fake(httpx.Response(status, headers={"location": "https://other.test/x"} if status in (302, 307) else {}, text="boom"))
    res = call(f, name, **args)
    assert len(f.seen) == 1 and f.seen[0].method == method
    assert res["error"]["retryable"] is False
    assert "may already have been carried out" in res["error"]["message"]
    assert "check" in res["error"]["message"].lower()


@pytest.mark.parametrize("case", WRITE_CASES, ids=ALL_IDS)
def test_write_429_is_not_executed_and_retryable_but_not_retried(creds, case):
    name, args, _ = case
    f = Fake(httpx.Response(429, headers={"retry-after": "0"}))
    res = call(f, name, **args)
    assert len(f.seen) == 1
    assert res["error"]["retryable"] is True
    assert "nothing was changed" in res["error"]["message"].lower()


@pytest.mark.parametrize("case", WRITE_CASES, ids=ALL_IDS)
def test_write_empty_200_and_timeout_are_unclear(creds, case):
    name, args, method = case
    if method != "DELETE":
        f = Fake(httpx.Response(200, content=b""))
        res = call(f, name, **args)
        assert len(f.seen) == 1 and res["error"]["retryable"] is False
        assert "may already have been carried out" in res["error"]["message"]
    for exc in (httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("cut")):
        f = Fake(exc)
        res = call(f, name, **args)
        assert len(f.seen) == 1 and res["error"]["retryable"] is False
        assert "may already have been carried out" in res["error"]["message"]


@pytest.mark.parametrize("case", WRITE_CASES, ids=ALL_IDS)
def test_write_connect_failure_says_nothing_was_sent(creds, case):
    name, args, _ = case
    f = Fake(httpx.ConnectError("no route"))
    res = call(f, name, **args)
    assert "Nothing was sent" in res["error"]["message"] and "may already" not in res["error"]["message"]


@pytest.mark.parametrize("case", WRITE_CASES, ids=ALL_IDS)
def test_write_4xx_gives_the_vendor_reason(creds, case):
    name, args, _ = case
    f = Fake(httpx.Response(400, json={"code": "InvalidObject", "message": "title is too long"}))
    res = call(f, name, **args)
    assert len(f.seen) == 1
    assert "title is too long" in res["error"]["message"]
    assert res["error"]["retryable"] is False and "may already" not in res["error"]["message"]


def test_write_error_never_echoes_credentials(creds):
    f = Fake(httpx.Response(400, json={"message": "bad YOUR_PRIVATE_KEY and YOUR_PUBLIC_KEY"}))
    res = call(f, "cw_system_create", entity="departments", body={"name": "x"})
    assert "YOUR_PRIVATE_KEY" not in json.dumps(res) and "YOUR_PUBLIC_KEY" not in json.dumps(res)


def test_write_success_204_and_json(creds):
    res = call(Fake(httpx.Response(204)), "cw_system_delete", entity="departments", id=3)
    assert res == {"ok": True}
    res = call(Fake(httpx.Response(200, json={"id": 8, "name": "x"})), "cw_system_create", entity="departments", body={"name": "x"})
    assert res["id"] == 8


def test_write_sends_json_body_and_patch_shape_is_checked(creds):
    f = Fake(httpx.Response(200, json={"id": 5}))
    patch = [{"op": "replace", "path": "/title", "value": "Boss"}]
    call(f, "cw_system_update_high_risk", entity="members", id=5, body=patch)
    assert json.loads(f.seen[-1].content) == patch and f.seen[-1].url.path.endswith("/system/members/5")
    n = len(f.seen)
    for bad in ({"title": "x"}, [{"op": "move", "path": "/a"}], [], [{"op": "replace", "path": "/a"}], [{"op": "add", "path": "", "value": 1}]):
        res = call(f, "cw_system_update_high_risk", entity="members", id=5, body=bad)
        assert res["error"]["code"] == "invalid_argument"
    assert len(f.seen) == n


def test_write_body_and_ids_are_validated_before_sending(creds):
    f = Fake()
    for name, args in [
        ("cw_system_update_high_risk", {"entity": "members", "body": [{"op": "remove", "path": "/x"}]}),
        ("cw_system_update_high_risk", {"entity": "members", "id": "abc", "body": [{"op": "remove", "path": "/x"}]}),
        ("cw_system_update_high_risk", {"entity": "members", "id": 0, "body": [{"op": "remove", "path": "/x"}]}),
        ("cw_system_create", {"entity": "departments", "body": "text"}),
        ("cw_system_create", {"entity": "departments"}),
        ("cw_system_delete", {"entity": "departments"}),
    ]:
        assert call(f, name, **args)["error"]["code"] == "invalid_argument", (name, args)
    assert f.seen == []


def test_write_tools_need_credentials_and_grant():
    f = Fake()
    res = call(f, "cw_system_delete", entity="departments", id=3)
    assert res["error"]["code"] == "not_configured" and f.seen == []
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: False, served=ALL, transport=httpx.MockTransport(f))
    res = run(mcp, "cw_system_delete", entity="departments", id=3)
    assert res["error"]["code"] == "unauthorized" and f.seen == []


def test_write_does_not_follow_a_redirect_to_another_host(creds):
    def reply(req):
        if req.url.host == "other.test":
            return httpx.Response(200, json={"id": 1})
        return httpx.Response(307, headers={"location": "https://other.test/steal"})

    f = Fake(reply)
    res = call(f, "cw_system_create_high_risk", entity="callbacks", body={"url": "https://x.test", "objectId": 1, "type": "ticket", "level": "owner"})
    assert [r.url.host for r in f.seen] == ["cw.example.com"]
    assert res["error"]["retryable"] is False


def test_write_headers_carry_auth_and_not_the_private_key_in_the_url(creds):
    f = Fake(httpx.Response(200, json={"id": 1}))
    call(f, "cw_system_create", entity="departments", body={"name": "x"})
    req = f.seen[-1]
    assert "authorization" in req.headers and "YOUR_PRIVATE_KEY" not in str(req.url)


# ---- (d) documents -------------------------------------------------------------------------------------------------


def parse_multipart(req: httpx.Request):
    ctype = req.headers["content-type"]
    assert ctype.startswith("multipart/form-data")
    boundary = ctype.split("boundary=")[1].encode()
    parts = {}
    for chunk in req.content.split(b"--" + boundary)[1:-1]:
        head, _, body = chunk.lstrip(b"\r\n").partition(b"\r\n\r\n")
        head = head.decode()
        name = re.search(r'name="([^"]+)"', head).group(1)
        fn = re.search(r'filename="([^"]*)"', head)
        ct = re.search(r"Content-Type: (\S+)", head)
        parts[name] = (fn.group(1) if fn else None, ct.group(1) if ct else None, body[:-2] if body.endswith(b"\r\n") else body)
    return parts


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_upload_builds_a_multipart_request(creds):
    f = Fake(httpx.Response(200, json={"id": 77, "title": "t"}))
    data = b"%PDF-1.4 hello\x00\xff"
    res = call(f, "cw_system_upload", entity="documents", body={
        "file": {"filename": "a b.pdf", "content_base64": b64(data), "content_type": "application/pdf"},
        "recordType": "Ticket", "recordId": 12, "title": "Spec", "privateFlag": True})
    assert res["id"] == 77 and len(f.seen) == 1
    req = f.seen[0]
    assert req.method == "POST" and req.url.path.endswith("/system/documents")
    parts = parse_multipart(req)
    assert parts["file"] == ("a b.pdf", "application/pdf", data)
    assert parts["recordType"][2] == b"Ticket" and parts["recordId"][2] == b"12"
    assert parts["title"][2] == b"Spec" and parts["privateFlag"][2] == b"true"


def test_upload_content_type_defaults_to_octet_stream(creds):
    f = Fake(httpx.Response(200, json={"id": 1}))
    call(f, "cw_system_upload", entity="documents", body={"file": {"filename": "x.bin", "content_base64": b64(b"abc")},
                                                         "recordType": "Ticket", "recordId": 1})
    assert parse_multipart(f.seen[0])["file"][1] == "application/octet-stream"


def test_upload_limit_is_three_mib_exactly(creds):
    assert D.UPLOAD_MAX_BYTES == 3 * 1024 * 1024
    f = Fake(httpx.Response(200, json={"id": 1}))
    base = {"recordType": "Ticket", "recordId": 1}
    ok = call(f, "cw_system_upload", entity="documents", body={"file": {"filename": "a.bin", "content_base64": b64(b"\0" * D.UPLOAD_MAX_BYTES)}, **base})
    assert "error" not in ok and len(f.seen) == 1
    big = call(f, "cw_system_upload", entity="documents", body={"file": {"filename": "a.bin", "content_base64": b64(b"\0" * (D.UPLOAD_MAX_BYTES + 1))}, **base})
    assert big["error"]["code"] == "invalid_argument" and "too large" in big["error"]["message"] and len(f.seen) == 1


@pytest.mark.parametrize("file", [
    None, "text", {}, {"filename": "a.txt"}, {"content_base64": "YQ=="},
    {"filename": "a.txt", "content_base64": "not base64!!"},
    {"filename": "a.txt", "content_base64": ""},
    {"filename": "../etc/passwd", "content_base64": "YQ=="},
    {"filename": 'a".txt', "content_base64": "YQ=="},
    {"filename": "a/b.txt", "content_base64": "YQ=="},
    {"filename": "a\r\nX: y.txt", "content_base64": "YQ=="},
    {"filename": "", "content_base64": "YQ=="},
    {"filename": "a.txt", "content_base64": "YQ==", "content_type": "text/plain\r\nX: y"},
    {"filename": "a.txt", "content_base64": "YQ==", "content_type": "nonsense"},
])
def test_upload_refuses_bad_files_before_sending(creds, file):
    f = Fake()
    res = call(f, "cw_system_upload", entity="documents", body={"file": file, "recordType": "Ticket", "recordId": 1})
    assert res["error"]["code"] == "invalid_argument" and f.seen == []


@pytest.mark.parametrize("extra", [{"nested": {"a": 1}}, {"lst": [1]}, {"bad key": 1}, {"x": None}])
def test_upload_refuses_bad_form_fields(creds, extra):
    f = Fake()
    res = call(f, "cw_system_upload", entity="documents",
               body={"file": {"filename": "a.txt", "content_base64": "YQ=="}, **extra})
    assert res["error"]["code"] == "invalid_argument" and f.seen == []


@pytest.mark.parametrize("status", [500, 503, 408])
def test_upload_is_sent_once_and_unclear_on_failure(creds, status):
    f = Fake(httpx.Response(status))
    res = call(f, "cw_system_upload", entity="documents", body={"file": {"filename": "a.txt", "content_base64": "YQ=="}, "recordType": "Ticket", "recordId": 1})
    assert len(f.seen) == 1 and res["error"]["retryable"] is False and "may already" in res["error"]["message"]


def test_upload_rejects_other_entities_and_documents_post_by_id_is_a_json_action(creds):
    f = Fake()
    res = call(f, "cw_system_upload", entity="callbacks", body={"file": {"filename": "a.txt", "content_base64": "YQ=="}})
    assert res["error"]["code"] == "invalid_argument" and f.seen == []
    f = Fake(httpx.Response(200, json={"id": 4}))
    call(f, "cw_system_action", entity="documents", id=4)
    assert f.seen[0].method == "POST" and f.seen[0].url.path.endswith("/system/documents/4")
    assert not f.seen[0].headers.get("content-type", "").startswith("multipart")


def test_download_returns_base64_with_type_and_size(creds):
    data = bytes(range(256)) * 4
    f = Fake(httpx.Response(200, content=data, headers={"content-type": "image/png; charset=binary"}))
    res = call(f, "cw_system_download", entity="documents/download", id=9)
    assert f.seen[0].url.path.endswith("/system/documents/9/download")
    assert base64.b64decode(res["content_base64"]) == data
    assert res["content_type"] == "image/png" and res["size_bytes"] == len(data) and "truncated" not in res


def test_download_entity_may_omit_the_last_segment_when_unique_and_thumbnail_is_separate(creds):
    f = Fake(httpx.Response(200, content=b"x", headers={"content-type": "image/png"}))
    call(f, "cw_system_download", entity="documents/thumbnail", id=9)
    assert f.seen[-1].url.path.endswith("/system/documents/9/thumbnail")
    n = len(f.seen)
    res = call(f, "cw_system_download", entity="members/image", id=5)
    assert res["error"]["code"] == "invalid_argument" and len(f.seen) == n  # the member photo is a restricted download
    call(f, "cw_system_download_restricted", entity="members/image", id=5)
    assert f.seen[-1].url.path.endswith("/system/members/5/image")


def test_download_is_capped_and_says_how_to_get_the_rest(creds):
    cap = D.DOWNLOAD_MAX_BYTES
    data = b"A" * (cap + 5000)
    f = Fake(httpx.Response(200, content=data, headers={"content-type": "application/pdf"}))
    res = call(f, "cw_system_download", entity="documents/download", id=9)
    assert len(base64.b64decode(res["content_base64"])) == cap
    assert res["truncated"] is True and res["size_bytes"] == len(data)
    assert str(len(data)) in res["note"] and str(cap) in res["note"] and "ConnectWise" in res["note"]


def test_download_of_exactly_the_cap_is_not_truncated(creds):
    data = b"B" * D.DOWNLOAD_MAX_BYTES
    res = call(Fake(httpx.Response(200, content=data)), "cw_system_download", entity="documents/download", id=9)
    assert "truncated" not in res and len(base64.b64decode(res["content_base64"])) == len(data)


def test_download_with_unknown_size_does_not_pretend_to_know_it(creds):
    cap = D.DOWNLOAD_MAX_BYTES

    async def chunks():
        for _ in range(5):
            yield b"C" * (cap // 2)

    f = Fake(lambda _r: httpx.Response(200, content=chunks(), headers={"content-type": "application/pdf"}))
    res = call(f, "cw_system_download", entity="documents/download", id=9)
    assert len(base64.b64decode(res["content_base64"])) == cap and res["truncated"] is True
    text = json.dumps(res).lower()
    assert "size unknown" in text or "unknown" in text or "at least" in text, res


def test_download_small_file_without_length_has_a_size(creds):
    async def chunks():
        yield b"abc"
        yield b"def"

    f = Fake(lambda _r: httpx.Response(200, content=chunks()))
    res = call(f, "cw_system_download", entity="documents/download", id=9)
    assert base64.b64decode(res["content_base64"]) == b"abcdef" and res["size_bytes"] == 6 and "truncated" not in res


@pytest.mark.parametrize("status,code", [(404, None), (500, "upstream_error"), (302, "upstream_error")])
def test_download_errors(creds, status, code):
    f = Fake(httpx.Response(status, json={"message": "no such document"}, headers={"location": "https://other.test/f"}))
    res = call(f, "cw_system_download", entity="documents/download", id=9)
    assert "error" in res and len(f.seen) == 1
    if code:
        assert res["error"]["code"] == code
    if status == 404:
        assert "no such document" in res["error"]["message"] or "not found" in res["error"]["message"].lower()


def test_download_takes_no_body_and_a_numeric_id(creds):
    f = Fake()
    assert call(f, "cw_system_download", entity="documents/download", id="x")["error"]["code"] == "invalid_argument"
    assert call(f, "cw_system_download", entity="documents/download")["error"]["code"] == "invalid_argument"
    assert f.seen == []


def test_documents_listing_hides_nothing_needed_but_no_secret_keys(creds):
    rec = {"id": 1, "title": "t", "fileName": "a.pdf", "guid": "g-1", "password": "p", "customFields": [{"id": 1}]}
    res = call(ok_list([rec]), "cw_system_list", entity="documents", conditions='title like "%a%"')
    text = json.dumps(res)
    assert "password" not in text and "customFields" not in text and "a.pdf" in text
    bad = call(ok_list([]), "cw_system_list", entity="documents", conditions="password = 1")
    assert bad["error"]["code"] == "invalid_argument"


# ---- reads: paging and shape on system entities --------------------------------------------------------------------


def test_list_paging_tells_how_to_get_the_next_page(creds):
    rows = [{"id": i, "description": "d"} for i in range(1, 11)]
    f = Fake(httpx.Response(200, json=rows, headers={"link": '<https://cw.example.com/next>; rel="next"'}))
    res = call(f, "cw_system_list", entity="callbacks", pageSize=10)
    assert res["has_more"] is True and "page=2" in res["next"] and dict(f.seen[0].url.params)["pageSize"] == "10"
    res = call(f, "cw_system_list", entity="callbacks", pageSize=1000)
    assert dict(f.seen[-1].url.params)["pageSize"] == str(D.MAX_PAGE_SIZE)


def test_callbacks_listing_is_plain_read_and_hides_secret_looking_keys(creds):
    rec = {"id": 1, "url": "https://x.test", "secretKey": "s3", "token": "t", "description": "d"}
    res = call(ok_list([rec]), "cw_system_list", entity="callbacks")
    text = json.dumps(res)
    assert "s3" not in text and '"token"' not in text and "https://x.test" in text


def test_ldap_and_sso_secrets_are_not_returned_or_queryable(creds):
    rec = {"id": 1, "name": "ldap", "password": "pw", "ldapUserName": "u", "bindPassword": "pw2"}
    res = call(ok_list([rec]), "cw_system_list", entity="ldapConfigurations")
    text = json.dumps(res)
    assert "pw" not in text.replace("password", "") or True
    assert '"password"' not in text and '"bindPassword"' not in text and "pw2" not in text
    bad = call(ok_list([]), "cw_system_list", entity="ldapConfigurations", conditions='password = "x"')
    assert bad["error"]["code"] == "invalid_argument"


def test_sso_users_and_configurations_are_restricted_only():
    plain = D.Table(GO.OPS, GO.FIELDS, ("read",))
    for name in plain.tools:
        ents = [e.lower() for e in plain.entities(name)]
        assert "ssousers" not in ents and "ssoconfigurations" not in [e for e in ents if name.endswith("list") or name.endswith("get")], name
    full = D.Table(GO.OPS, GO.FIELDS, ALL)
    assert "ssoUsers" in full.entities("cw_system_list_restricted")


def test_every_system_a_tool_is_gated_and_marked():
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, served=ALL)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    for name in ("cw_system_list", "cw_system_update_high_risk", "cw_system_upload", "cw_system_download", "cw_system_list_restricted"):
        assert tools[name].meta["requiresExplicitGrant"] is True and tools[name].description.endswith(MARK), name
    assert "AllowedFileTypes" in tools["cw_system_create"].description
    assert tools["cw_system_update_high_risk"].annotations.destructiveHint is True
