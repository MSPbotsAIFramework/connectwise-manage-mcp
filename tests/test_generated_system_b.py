"""System module, second half, through the real dispatcher and the real generated rows (fake upstream only)."""

import asyncio
import base64
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
pytestmark = pytest.mark.skipif(not GO.OPS, reason="no generated rows")
UNCLEAR = "may already have been carried out"


class Up:
    """A fake ConnectWise that records requests and answers with `reply`."""

    def __init__(self, reply=None):
        self.seen: list[httpx.Request] = []
        self.reply = reply or (lambda r: httpx.Response(200, json={"id": 1}))

    def __call__(self, request):
        self.seen.append(request)
        r = self.reply(request)
        if isinstance(r, Exception):
            raise r
        return r


_MCP = {}  # building the server dominates the cost of a test: one per (served, grant), pointed at the current fake
_CUR = {}


def build(up, served=ALL, grant=True):
    key = (served, grant)
    if key not in _MCP:
        mcp = FastMCP("t")
        D.register(mcp, Settings(max_retries=1, call_budget_seconds=10), check_grant=lambda _n: grant, served=served,
                   transport=httpx.MockTransport(lambda r: _CUR[key](r)))
        _MCP[key] = mcp
    _CUR[key] = up
    return _MCP[key]


def call(mcp, name, **args):
    async def go():
        out = await mcp.call_tool(name, args)
        blocks = out[0] if isinstance(out, tuple) else out
        return json.loads(blocks[0].text)

    return asyncio.run(go())


def is_refused(res):
    return "error" in res and res["error"]["code"] == "invalid_argument"


@pytest.fixture
def up():
    return Up()


@pytest.fixture
def mcp(up, creds):
    return build(up)


# ---- (a) kind / entity resolution ----------------------------------------------------------------------------------

RESOLVE = [
    ("cw_system_list", dict(entity="membertemplates"), "GET", "/system/membertemplates/"),
    ("cw_system_get", dict(entity="membertemplates", id=5), "GET", "/system/membertemplates/5"),
    ("cw_system_count", dict(entity="membertemplates"), "GET", "/system/membertemplates/count"),
    ("cw_system_create", dict(entity="membertemplates", body={"identifier": "x"}), "POST", "/system/membertemplates/"),
    ("cw_system_update", dict(entity="membertemplates", id=5, body=[{"op": "replace", "path": "/title", "value": "t"}]), "PATCH", "/system/membertemplates/5"),
    ("cw_system_get", dict(entity="myAccount", id=3), "GET", "/system/myAccount/3"),
    ("cw_system_list", dict(entity="myAccount/skills", parent_id=3), "GET", "/system/myAccount/3/skills"),
    ("cw_system_get", dict(entity="myAccount/skills", parent_id=3, id=4), "GET", "/system/myAccount/3/skills/4"),
    ("cw_system_get", dict(entity="myMembers"), "GET", "/system/myMembers"),
    ("cw_system_get", dict(entity="myMembers/info"), "GET", "/system/myMembers/info"),
    ("cw_system_list", dict(entity="myMembers/recentItems"), "GET", "/system/myMembers/recentItems"),
    ("cw_system_list", dict(entity="reports"), "GET", "/system/reports"),
    ("cw_system_list", dict(entity="reports/columns", path_args={"reportName": "Foo"}), "GET", "/system/reports/Foo/columns"),
    ("cw_system_list", dict(entity="workflows"), "GET", "/system/workflows"),
    ("cw_system_get", dict(entity="workflows", id=9), "GET", "/system/workflows/9"),
    ("cw_system_list", dict(entity="workflows/events", parent_id=9), "GET", "/system/workflows/9/events"),
    ("cw_system_get", dict(entity="workflows/events/actions", grandparent_id=9, parent_id=2, id=1), "GET",
     "/system/workflows/9/events/2/actions/1"),
    ("cw_system_action", dict(entity="workflows/copy", id=9), "POST", "/system/workflows/9/copy"),
    ("cw_system_list", dict(entity="securityroles"), "GET", "/system/securityroles"),
    ("cw_system_get", dict(entity="securityRoles", id=2), "GET", "/system/securityroles/2"),
    ("cw_system_list", dict(entity="securityRoles/settings", parent_id=2), "GET", "/system/securityRoles/2/settings"),
    ("cw_system_create", dict(entity="securityroles", body={"name": "r"}), "POST", "/system/securityroles"),
    ("cw_system_list", dict(entity="settings"), "GET", "/system/settings"),
    ("cw_system_get", dict(entity="settings", id=8), "GET", "/system/settings/8"),
    ("cw_system_count", dict(entity="ssoConfigurations"), "GET", "/system/ssoConfigurations/count"),
    ("cw_system_list_restricted", dict(entity="ssoConfigurations"), "GET", "/system/ssoConfigurations"),
    ("cw_system_get_restricted", dict(entity="ssoConfigurations", id=1), "GET", "/system/ssoConfigurations/1"),
    ("cw_system_list_restricted", dict(entity="office365/emailSetups"), "GET", "/system/office365/emailSetups"),
    ("cw_system_get_restricted", dict(entity="office365/emailSetups", id=1), "GET", "/system/office365/emailSetups/1"),
    ("cw_system_action", dict(entity="office365/emailSetups/testConnection", id=1), "POST",
     "/system/office365/emailSetups/1/testConnection"),
    ("cw_system_list_restricted", dict(entity="mycompany/reportingServices"), "GET", "/system/mycompany/reportingServices"),
    ("cw_system_get_restricted", dict(entity="mycompany/reportingServices", id=1), "GET", "/system/mycompany/reportingServices/1"),
    ("cw_system_list", dict(entity="menuentries"), "GET", "/system/menuentries"),
    ("cw_system_download", dict(entity="menuentries/image", id=4), "GET", "/system/menuentries/4/image"),
    ("cw_system_list", dict(entity="  /Settings/ "), "GET", "/system/settings"),
]


@pytest.mark.parametrize("tool,args,method,path", RESOLVE)
def test_kind_and_entity_resolve_to_the_right_operation(mcp, up, tool, args, method, path):
    res = call(mcp, tool, **args)
    assert not is_refused(res), res
    assert len(up.seen) == 1
    assert up.seen[0].method == method and up.seen[0].url.path.endswith(path)


@pytest.mark.parametrize("tool,args", [
    ("cw_system_list", dict(entity="nosuchthing")),
    ("cw_system_list", dict(entity="../settings")),
    ("cw_system_list", dict(entity="settings?x=1")),
    ("cw_system_get", dict(entity="myAccount")),  # id missing
    ("cw_system_get", dict(entity="settings", id="abc")),
    ("cw_system_get", dict(entity="settings", id=0)),
    ("cw_system_get", dict(entity="settings", id=1, parent_id=2)),
    ("cw_system_list", dict(entity="myAccount/skills")),  # parent missing
    ("cw_system_get", dict(entity="menuentries", id="1/../2")),
])
def test_bad_entity_or_ids_refused_without_sending(mcp, up, tool, args):
    assert is_refused(call(mcp, tool, **args))
    assert up.seen == []


def test_unknown_entity_lists_known_ones(mcp):
    res = call(mcp, "cw_system_list", entity="nosuch")
    assert "settings" in res["error"]["message"] and "ssoConfigurations" not in res["error"]["message"]


def test_describe_sends_nothing_and_names_entities(mcp, up):
    out = call(mcp, "cw_system_list", describe=True)
    assert "membertemplates" in out["entities"] and "workflows" in out["entities"]
    one = call(mcp, "cw_system_list", describe=True, entity="membertemplates")
    assert one["method"] == "GET" and "fields" in one
    assert up.seen == []


def test_standardreport_search_picks_row_by_path_arg(mcp, up):
    by_id = call(mcp, "cw_system_search_restricted", entity="standardreport", id=5)
    by_link = call(mcp, "cw_system_search_restricted", entity="standardreport", path_args={"reportlink": "abc"})
    assert not is_refused(by_id) and not is_refused(by_link), (by_id, by_link)
    assert [r.url.path.rsplit("/", 1)[-1] for r in up.seen] == ["5", "abc"]
    assert all(r.method == "POST" for r in up.seen)


def test_path_arg_cannot_escape_its_segment(mcp, up):
    res = call(mcp, "cw_system_list", entity="reports/columns", path_args={"reportName": "a/../../members"})
    assert is_refused(res) and up.seen == []


def test_reports_name_is_percent_encoded(mcp, up):
    call(mcp, "cw_system_list", entity="reports/columns", path_args={"reportName": "a b"})
    assert "a%20b" in str(up.seen[0].url)


# ---- (b) withheld fields -------------------------------------------------------------------------------------------

WITHHELD = ["token", "clientId", "ssoClientId", "samlIdpCertificate", "samlCertificateName", "samlCertificateThumbprint",
            "homeEmail", "homePhone", "homeExtension", "hourlyCost", "hourlyRate", "password", "licenseClass",
            "clientSecret", "reportingPassword", "customFields"]

# (tool, entity, ids, a record field known to exist and be allowed)
READ_TARGETS = [
    ("cw_system_list", "membertemplates", {}, "identifier"),
    ("cw_system_get", "membertemplates", {"id": 1}, "identifier"),
    ("cw_system_get", "myAccount", {"id": 1}, "identifier"),
    ("cw_system_get", "myMembers", {}, "identifier"),
    ("cw_system_get", "myMembers/info", {}, "identifier"),
    ("cw_system_list", "settings", {}, "description"),
    ("cw_system_get", "settings", {"id": 1}, "description"),
    ("cw_system_list", "menuentries", {}, "caption"),
    ("cw_system_list", "securityroles", {}, "name"),
    ("cw_system_list_restricted", "ssoConfigurations", {}, "name"),
    ("cw_system_get_restricted", "ssoConfigurations", {"id": 1}, "name"),
    ("cw_system_list_restricted", "office365/emailSetups", {}, "name"),
    ("cw_system_get_restricted", "office365/emailSetups", {"id": 1}, "name"),
    ("cw_system_list_restricted", "mycompany/reportingServices", {}, "reportingUrl"),
    ("cw_system_list", "workflows", {}, "name"),
]


def allowed_of(tool, entity, ids):
    t = D.Table(GO.OPS, GO.FIELDS, ALL)
    row = D.select_row(t, tool, entity, ids)
    return t.allowed_for(row)[0]


@pytest.mark.parametrize("tool,entity,ids,ok", READ_TARGETS)
def test_withheld_names_are_not_queryable(mcp, up, tool, entity, ids, ok):
    leaked = [k for k in WITHHELD if k.lower() in {a.lower() for a in allowed_of(tool, entity, ids).values()}]
    assert not leaked, f"{entity} allows {leaked}"
    for bad in WITHHELD:
        args = (dict(conditions=f"{bad} = 1"), dict(conditions=f'{bad} like "a*"'), dict(orderBy=f"{bad} desc"),
                dict(fields=f"id,{bad}"), dict(conditions=f"id > 0 and {bad} = 1"), dict(conditions=f"obj/{bad} = 1"))
        if tool.startswith("cw_system_get"):
            args = (dict(fields=f"id,{bad}"), dict(fields=bad))  # a get has no conditions or orderBy
        for arg in args:
            res = call(mcp, tool, entity=entity, **ids, **arg)
            assert is_refused(res), (entity, bad, arg, res)
    assert up.seen == []
    res = call(mcp, tool, entity=entity, **ids, fields=ok)
    assert not is_refused(res), res


@pytest.mark.parametrize("entity,ids", [("membertemplates", {}), ("settings", {}), ("ssoConfigurations", {}),
                                        ("office365/emailSetups", {}), ("securityroles", {}), ("workflows", {})])
def test_count_refuses_withheld_conditions(mcp, up, entity, ids):
    for bad in ("token", "clientId", "ssoClientId", "samlIdpCertificate", "homeEmail", "hourlyRate"):
        assert is_refused(call(mcp, "cw_system_count", entity=entity, conditions=f"{bad} = 1")), (entity, bad)
    assert up.seen == []


def test_count_with_allowed_condition_is_sent(mcp, up):
    up.reply = lambda r: httpx.Response(200, json={"count": 3})
    res = call(mcp, "cw_system_count", entity="membertemplates", conditions="id > 0")
    assert res == {"count": 3} or "3" in json.dumps(res)
    assert dict(up.seen[0].url.params)["conditions"] == "id > 0"


def test_search_body_refuses_withheld_and_unknown_keys(mcp, up):
    for bad in ("homeEmail", "token", "hourlyRate", "clientId"):
        for body in ({"conditions": f"{bad} = 1"}, {"orderBy": f"{bad} asc"}):
            assert is_refused(call(mcp, "cw_system_search_restricted", entity="standardreport", id=1, body=body)), body
    assert is_refused(call(mcp, "cw_system_search_restricted", entity="standardreport", id=1, body={"fields": "x"}))
    assert is_refused(call(mcp, "cw_system_search_restricted", entity="standardreport", id=1, body=[1]))
    assert up.seen == []


RECORD = {
    "id": 1, "identifier": "jsmith", "name": "n", "description": "d", "caption": "c", "reportingUrl": "u",
    "token": "TOK-SECRET", "clientId": "CID-SECRET", "ssoClientId": "SSOCID-SECRET", "clientSecret": "CS-SECRET",
    "samlIdpCertificate": "CERT-SECRET", "samlCertificateName": "CN-SECRET", "samlCertificateThumbprint": "TP-SECRET",
    "samlSignInUrl": "https://sso.example.com/in", "password": "PW-SECRET", "reportingPassword": "RP-SECRET",
    "homeEmail": "h@home.example", "homePhone": "555-HOME", "homeExtension": "9", "licenseClass": "FULL",
    "hourlyCost": 12, "hourlyRate": 99, "customFields": [{"id": 1, "value": "CF-SECRET"}],
    "nested": {"token": "TOK-SECRET", "homeEmail": "h@home.example", "clientId": "CID-SECRET"},
    "officeEmail": "work@example.com",
}
SECRETS = ("TOK-SECRET", "CID-SECRET", "SSOCID-SECRET", "CS-SECRET", "CERT-SECRET", "CN-SECRET", "TP-SECRET", "PW-SECRET",
           "RP-SECRET", "h@home.example", "555-HOME", "CF-SECRET")


@pytest.mark.parametrize("tool,entity,ids,_", READ_TARGETS)
def test_withheld_values_never_in_answers(mcp, up, tool, entity, ids, _):
    up.reply = lambda r: httpx.Response(200, json=[RECORD] if tool.startswith("cw_system_list") else RECORD)
    text = json.dumps(call(mcp, tool, entity=entity, **ids))
    assert "jsmith" in text or "work@example.com" in text or '"n"' in text
    leaks = [s for s in SECRETS if s in text] + [k for k in ("hourlyCost", "hourlyRate", "licenseClass", "homePhone", "homeExtension") if k in text]
    assert not leaks, (entity, leaks)


@pytest.mark.parametrize("tool,args", [
    ("cw_system_create", dict(entity="membertemplates", body={"identifier": "x"})),
    ("cw_system_create", dict(entity="ssoConfigurations", body={"name": "x"})),
    ("cw_system_replace", dict(entity="myAccount", id=1, body={"identifier": "x"})),
    ("cw_system_update", dict(entity="menuentries", id=1, body=[{"op": "replace", "path": "/caption", "value": "x"}])),
])
def test_write_answers_are_slimmed(mcp, up, tool, args):
    up.reply = lambda r: httpx.Response(200, json=RECORD)
    text = json.dumps(call(mcp, tool, **args))
    leaks = [s for s in SECRETS if s in text]
    assert not leaks, (args["entity"], leaks)


BAD_KEYS = ["homeEmail", "homePhone", "homeExtension", "password", "token", "hourlyCost", "hourlyRate", "licenseClass",
            "clientSecret", "clientId", "ssoClientId", "samlIdpCertificate", "customFields"]

WRITE_TARGETS = [
    ("cw_system_replace", "myAccount", {"id": 1}, "object"),
    ("cw_system_update", "myAccount", {"id": 1}, "patch"),
    ("cw_system_create", "membertemplates", {}, "object"),
    ("cw_system_update", "membertemplates", {"id": 1}, "patch"),
    ("cw_system_create", "office365/emailSetups", {}, "object"),
    ("cw_system_replace", "office365/emailSetups", {"id": 1}, "object"),
    ("cw_system_update", "office365/emailSetups", {"id": 1}, "patch"),
    ("cw_system_create", "ssoConfigurations", {}, "object"),
    ("cw_system_replace", "ssoConfigurations", {"id": 1}, "object"),
    ("cw_system_update", "ssoConfigurations", {"id": 1}, "patch"),
    ("cw_system_action_high_risk", "ssoConfigurations/registertoken", {"id": 1}, "object"),
    ("cw_system_action_high_risk", "ssoConfigurations/submitmembers", {"id": 1}, "object"),
]


def body_naming(shape, key):
    if shape == "patch":
        return [{"op": "replace", "path": f"/{key}", "value": "v"}]
    return {"name": "ok", key: "v"}


@pytest.mark.parametrize("tool,entity,ids,shape", WRITE_TARGETS)
def test_write_bodies_naming_withheld_keys_are_refused_before_sending(mcp, up, tool, entity, ids, shape):
    sent = []
    for key in BAD_KEYS:
        res = call(mcp, tool, entity=entity, **ids, body=body_naming(shape, key))
        if not is_refused(res):
            sent.append(key)
    assert not sent, f"{entity}: sent bodies naming {sent}"
    assert up.seen == []


@pytest.mark.parametrize("tool,entity,ids,shape", [t for t in WRITE_TARGETS if t[3] == "object"])
def test_write_bodies_refuse_withheld_keys_when_nested(mcp, up, tool, entity, ids, shape):
    res = call(mcp, tool, entity=entity, **ids, body={"name": "ok", "sub": {"homeEmail": "x"}})
    assert is_refused(res) and up.seen == []


@pytest.mark.parametrize("tool,entity,ids,shape", [t for t in WRITE_TARGETS if t[3] == "patch"])
def test_patch_refuses_withheld_key_inside_value(mcp, up, tool, entity, ids, shape):
    res = call(mcp, tool, entity=entity, **ids, body=[{"op": "add", "path": "/x", "value": {"password": "p"}}])
    assert is_refused(res) and up.seen == []


def test_plain_write_with_allowed_keys_is_sent(mcp, up):
    res = call(mcp, "cw_system_update", entity="membertemplates", id=1,
               body=[{"op": "replace", "path": "/title", "value": "Tech"}])
    assert not is_refused(res) and len(up.seen) == 1
    assert json.loads(up.seen[0].content) == [{"op": "replace", "path": "/title", "value": "Tech"}]


def test_setting_value_is_not_returned_when_the_setting_is_secret_like(mcp, up):
    up.reply = lambda r: httpx.Response(200, json={"id": 1, "description": "SMTP Password", "value": "SETTING-SECRET", "valueType": "String"})
    assert "SETTING-SECRET" not in json.dumps(call(mcp, "cw_system_get", entity="settings", id=1))


# ---- (c) write-once matrix and classes ------------------------------------------------------------------------------

WRITES = [
    ("cw_system_create", dict(entity="securityroles", body={"name": "r"})),
    ("cw_system_update", dict(entity="settings", id=1, body=[{"op": "replace", "path": "/value", "value": "v"}])),
    ("cw_system_replace", dict(entity="settings", id=1, body={"id": 1, "value": "v"})),
    ("cw_system_action", dict(entity="workflows/copy", id=1)),
    ("cw_system_action_high_risk", dict(entity="ssoConfigurations/registertoken", id=1, body={"name": "n"})),
    ("cw_system_action_high_risk", dict(entity="ssoConfigurations/submitmembers", id=1, body={"name": "n"})),
    ("cw_system_delete", dict(entity="securityroles", id=1)),
]

UNCLEAR_REPLIES = {
    "500": lambda r: httpx.Response(500, text="boom"),
    "502": lambda r: httpx.Response(502),
    "503": lambda r: httpx.Response(503),
    "504": lambda r: httpx.Response(504),
    "408": lambda r: httpx.Response(408),
    "302": lambda r: httpx.Response(302, headers={"location": "https://cw.example.com/other"}),
    "301": lambda r: httpx.Response(301, headers={"location": "https://cw.example.com/other"}),
    "200-empty": lambda r: httpx.Response(200, content=b""),
    "200-null": lambda r: httpx.Response(200, content=b"null"),
    "200-notjson": lambda r: httpx.Response(200, content=b"<html>"),
    "timeout": lambda r: httpx.ReadTimeout("slow"),
    "reset": lambda r: httpx.RemoteProtocolError("closed"),
    "readerror": lambda r: httpx.ReadError("broken"),
}


@pytest.fixture
def mcp_for(up, creds):
    def make(served=ALL):
        return build(up, served)

    return make


@pytest.mark.parametrize("tool,args", WRITES, ids=[f"{t}:{a['entity']}" for t, a in WRITES])
@pytest.mark.parametrize("why", sorted(UNCLEAR_REPLIES))
def test_unclear_outcome_is_sent_once_and_not_retryable(mcp, up, tool, args, why):
    up.reply = UNCLEAR_REPLIES[why]
    res = call(mcp, tool, **args)
    assert len(up.seen) == 1, why
    err = res["error"]
    assert UNCLEAR in err["message"] and err["retryable"] is False, res


@pytest.mark.parametrize("tool,args", WRITES, ids=[f"{t}:{a['entity']}" for t, a in WRITES])
def test_429_is_not_done_and_retryable(mcp, up, tool, args):
    up.reply = lambda r: httpx.Response(429, headers={"retry-after": "1"}, json={"message": "slow down"})
    res = call(mcp, tool, **args)
    assert len(up.seen) == 1
    assert res["error"]["retryable"] is True and "not carried out" in res["error"]["message"].lower()
    assert UNCLEAR not in res["error"]["message"]


@pytest.mark.parametrize("status", [400, 403, 404, 409, 422])
@pytest.mark.parametrize("tool,args", WRITES[:4], ids=[f"{t}:{a['entity']}" for t, a in WRITES[:4]])
def test_4xx_gives_the_vendor_reason_once(mcp, up, tool, args, status):
    up.reply = lambda r: httpx.Response(status, json={"code": "InvalidObject", "message": "Name VENDOR-REASON is taken"})
    res = call(mcp, tool, **args)
    assert len(up.seen) == 1
    assert "VENDOR-REASON" in res["error"]["message"] and res["error"]["retryable"] is False
    assert UNCLEAR not in res["error"]["message"]


def test_a_write_never_follows_a_redirect(mcp, up):
    up.reply = lambda r: httpx.Response(307, headers={"location": "https://cw.example.com/elsewhere"})
    call(mcp, "cw_system_create", entity="securityroles", body={"name": "r"})
    assert len(up.seen) == 1


def test_a_write_succeeds_with_one_request(mcp, up):
    res = call(mcp, "cw_system_create", entity="securityroles", body={"name": "r"})
    assert res["id"] == 1 and len(up.seen) == 1
    assert json.loads(up.seen[0].content) == {"name": "r"}


def test_delete_204_is_ok_and_single(mcp, up):
    up.reply = lambda r: httpx.Response(204)
    res = call(mcp, "cw_system_delete", entity="securityroles", id=3)
    assert res.get("ok") is True and len(up.seen) == 1 and up.seen[0].method == "DELETE"


def test_bad_write_body_shapes_are_refused_unsent(mcp, up):
    for tool, args in [
        ("cw_system_create", dict(entity="securityroles", body=[{"a": 1}])),
        ("cw_system_create", dict(entity="securityroles")),
        ("cw_system_update", dict(entity="settings", id=1, body={"value": "v"})),
        ("cw_system_update", dict(entity="settings", id=1, body=[{"op": "move", "path": "/value"}])),
        ("cw_system_update", dict(entity="settings", id=1, body=[{"op": "replace", "path": "/value"}])),
        ("cw_system_delete", dict(entity="securityroles", id=1, body={"a": 1})),
    ]:
        assert is_refused(call(mcp, tool, **args)), (tool, args)
    assert up.seen == []


def classes_of(entity_prefix):
    return {(r["kind"], r["method"], r["cls"], D.tool_name(r)) for r in GO.OPS
            if r["module"] == "System" and r["entity"].lower().startswith(entity_prefix.lower())}


def test_sso_registertoken_and_submitmembers_are_high_risk():
    for sub in ("registertoken", "submitmembers"):
        rows = [r for r in GO.OPS if r["module"] == "System" and r["entity"] == f"ssoConfigurations/{sub}"]
        assert len(rows) == 1
        assert rows[0]["cls"] == "high_risk" and D.tool_name(rows[0]) == "cw_system_action_high_risk"


def test_write_class_matrix():
    by = {}
    for r in GO.OPS:
        if r["module"] != "System":
            continue
        by[(r["method"], r["path"])] = r
    expect = {
        ("GET", "/system/membertemplates"): "read",
        ("GET", "/system/membertemplates/{id}"): "read",
        ("GET", "/system/myAccount/{id}"): "read",
        ("GET", "/system/myMembers"): "read",
        ("GET", "/system/myMembers/info"): "read",
        ("PATCH", "/system/myAccount/{id}"): "write",
        ("PUT", "/system/myAccount/{id}"): "write",
        ("POST", "/system/membertemplates"): "write",
        ("PATCH", "/system/membertemplates/{id}"): "write",
        ("POST", "/system/securityroles"): "write",
        ("DELETE", "/system/securityroles/{id}"): "high_risk",
        ("DELETE", "/system/ssoConfigurations/{id}"): "high_risk",
        ("DELETE", "/system/office365/emailSetups/{id}"): "high_risk",
        ("DELETE", "/system/workflows/{id}"): "high_risk",
        ("PUT", "/system/settings/{id}"): "write",
        ("PATCH", "/system/settings/{id}"): "write",
        ("GET", "/system/settings"): "read",
        ("POST", "/system/ssoConfigurations/{id}/registertoken"): "high_risk",
        ("POST", "/system/ssoConfigurations/{id}/submitmembers"): "high_risk",
        ("GET", "/system/ssoConfigurations"): "restricted_read",
        ("GET", "/system/ssoConfigurations/{id}"): "restricted_read",
        ("GET", "/system/office365/emailSetups"): "restricted_read",
        ("GET", "/system/office365/emailSetups/{id}"): "restricted_read",
        ("GET", "/system/mycompany/reportingServices"): "restricted_read",
    }
    wrong = {k: (v, by[k]["cls"] if k in by else None) for k, v in expect.items() if k not in by or by[k]["cls"] != v}
    assert not wrong, wrong


def test_no_delete_in_system_b_is_below_high_risk():
    for r in GO.OPS:
        if r["module"] == "System" and r["method"] == "DELETE":
            assert r["cls"] == "high_risk", r["path"]


def test_write_and_high_risk_do_not_share_a_tool():
    t = D.Table(GO.OPS, GO.FIELDS, ALL)
    for name, rows in t.tools.items():
        assert len({r["cls"] for r in rows}) == 1, name


def test_high_risk_tool_description_and_annotation():
    tools = {n: (d, a) for n, _f, d, a, _m in D.build_tools(Settings(), served=ALL, check_grant=lambda _n: True)}
    desc, ann = tools["cw_system_action_high_risk"]
    assert "High risk" in desc and ann.destructiveHint is True and ann.readOnlyHint is False


def test_ungranted_calls_are_refused_and_send_nothing(up, creds):
    m = build(up, grant=False)
    for tool, args in [("cw_system_list", dict(entity="settings")), ("cw_system_delete", dict(entity="securityroles", id=1)),
                       ("cw_system_action_high_risk", dict(entity="ssoConfigurations/registertoken", id=1, body={"name": "n"}))]:
        assert call(m, tool, **args)["error"]["code"] == "unauthorized"
    assert up.seen == []


# ---- (d) restricted tools are not registered by default -------------------------------------------------------------


def listed(served):
    m = FastMCP("t")
    D.register(m, Settings(), check_grant=lambda _n: True, served=served)
    return {t.name for t in m._tool_manager.list_tools()}


def test_default_serves_every_class_and_gates_them():
    assert D.SERVED == ALL
    names = listed(D.SERVED)
    assert names == listed(ALL) and "cw_system_list" in names and "cw_system_get" in names
    for suffix in ("_restricted", "_high_risk", "_create", "_update", "_replace", "_delete", "_action", "_upload"):
        assert [n for n in names if n.endswith(suffix)], suffix
    m = FastMCP("t")
    D.register(m, Settings(), check_grant=lambda _n: True)
    assert all(t.meta["requiresExplicitGrant"] is True for t in m._tool_manager.list_tools())


async def test_default_tools_are_hidden_and_unknown_without_the_header(gate):
    m = FastMCP("t")
    D.register(m, Settings(), check_grant=lambda _n: True)
    names = {t.name for t in m._tool_manager.list_tools()}
    assert await gate.listed(m) == {}
    assert set(await gate.listed(m, opened=True)) == names
    missing = await gate.called(m, "cw_system_nothing", {"entity": "reports"})
    for name in sorted(names):
        got = await gate.called(m, name, {"entity": "reports"})
        assert got.isError and got.content[0].text == missing.content[0].text.replace("cw_system_nothing", name), name


def test_restricted_entities_are_absent_from_every_non_restricted_tool():
    t = D.Table(GO.OPS, GO.FIELDS, D.SERVED)
    for name in t.tools:
        if name.endswith("_restricted"):
            continue
        ents = {e.lower() for e in t.entities(name)}
        hidden = ["reports/count", "standardreport", "workflows/testdraft", "office365/emailsetups/getemails"]
        if name != "cw_system_action_high_risk":  # registerToken is a high-risk action, not a restricted read
            hidden.append("ssoconfigurations/registertoken")
        for h in hidden:
            assert h not in ents, (name, h)
        assert not [e for e in ents if e.endswith("/test") and e.startswith("workflows")], name
    assert "ssoconfigurations/registertoken" in {e.lower() for e in t.entities("cw_system_action_high_risk")}
    assert not any(r["module"] == "System" and r["entity"].lower() == "reports" and r["kind"] == "get"
                   for name, rows in t.tools.items() if not name.endswith("_restricted") for r in rows)
    assert "reports" in [e.lower() for e in t.entities("cw_system_get_restricted")]


def test_default_tools_refuse_restricted_entities(up, creds):
    m = build(up, D.SERVED)
    for tool, args in [
        ("cw_system_get", dict(entity="reports", path_args={"reportName": "x"})),
        ("cw_system_count", dict(entity="reports", path_args={"reportName": "x"})),
        ("cw_system_list", dict(entity="workflows/events/test", grandparent_id=0 + 1, parent_id=2)),
        ("cw_system_list", dict(entity="workflows/events/test", parent_id=1, id=2)),
        ("cw_system_search", dict(entity="standardreport", id=1)),
        ("cw_system_search", dict(entity="workflows/testDraft")),
        ("cw_system_get", dict(entity="ssoConfigurations", id=1)),
        ("cw_system_list", dict(entity="ssoConfigurations")),
        ("cw_system_list", dict(entity="office365/emailSetups")),
        ("cw_system_list", dict(entity="mycompany/reportingServices")),
    ]:
        try:
            res = call(m, tool, **args)
        except Exception as exc:  # unknown tool name is also a refusal
            res = {"error": str(exc)}
        assert "error" in res, (tool, args, res)
    assert up.seen == []


@pytest.mark.parametrize("tool,args", [
    ("cw_system_get_restricted", dict(entity="reports", path_args={"reportName": "x"})),
    ("cw_system_count_restricted", dict(entity="reports", path_args={"reportName": "x"})),
    ("cw_system_list_restricted", dict(entity="workflows/events/test", parent_id=1, id=2)),
    ("cw_system_search_restricted", dict(entity="workflows/testDraft", body={})),
    ("cw_system_search_restricted", dict(entity="standardreport", id=1)),
])
def test_restricted_tools_exist_only_when_restricted_class_is_served(up, creds, tool, args):
    assert tool in listed(D.SERVED)
    assert tool not in listed(("read", "write", "high_risk"))
    assert tool not in listed(("read",))
    assert tool in listed(ALL)


def test_restricted_class_rows_for_reports_workflow_test_standardreport():
    want = {"reports": "get", "reports/count": "count", "workflows/events/test": "list", "workflows/testDraft": "search",
            "standardreport": "search"}
    for ent, kind in want.items():
        rows = [r for r in GO.OPS if r["module"] == "System" and r["entity"] == ent and r["kind"] == kind]
        assert rows and all(r["cls"] == "restricted_read" for r in rows), ent


# ---- (e) menuentries image download ---------------------------------------------------------------------------------


def test_menuentries_image_download_returns_base64(mcp, up):
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
    up.reply = lambda r: httpx.Response(200, content=png, headers={"content-type": "image/png; charset=binary"})
    res = call(mcp, "cw_system_download", entity="menuentries/image", id=4, query={"largeFlag": True})
    assert base64.b64decode(res["content_base64"]) == png
    assert res["content_type"] == "image/png" and res["size_bytes"] == len(png) and "truncated" not in res
    assert up.seen[0].url.path.endswith("/system/menuentries/4/image")
    assert dict(up.seen[0].url.params) == {"largeFlag": "true"}


def test_menuentries_image_download_alias_without_suffix(mcp, up):
    up.reply = lambda r: httpx.Response(200, content=b"x", headers={"content-type": "image/gif"})
    res = call(mcp, "cw_system_download", entity="menuentries", id=4)
    assert not is_refused(res) and up.seen[0].url.path.endswith("/menuentries/4/image")


def test_menuentries_image_download_is_cut_at_the_limit(mcp, up):
    big = b"a" * (D.DOWNLOAD_MAX_BYTES + 5000)
    up.reply = lambda r: httpx.Response(200, content=big, headers={"content-type": "image/png"})
    res = call(mcp, "cw_system_download", entity="menuentries/image", id=4)
    assert res["truncated"] is True and len(base64.b64decode(res["content_base64"])) == D.DOWNLOAD_MAX_BYTES
    assert res["size_bytes"] == len(big) and str(D.DOWNLOAD_MAX_BYTES) in res["note"]


@pytest.mark.parametrize("status,retryable", [(404, False), (403, False), (500, True), (302, False)])
def test_menuentries_image_download_errors(mcp, up, status, retryable):
    up.reply = lambda r: httpx.Response(status, json={"message": "nope"}, headers={"location": "https://cw.example.com/x"} if status == 302 else {})
    res = call(mcp, "cw_system_download", entity="menuentries/image", id=4)
    assert res["error"]["retryable"] is retryable and len(up.seen) == 1


def test_menuentries_image_download_refuses_bad_input(mcp, up):
    assert is_refused(call(mcp, "cw_system_download", entity="menuentries/image"))
    assert is_refused(call(mcp, "cw_system_download", entity="menuentries/image", id=4, query={"conditions": "x=1"}))
    assert up.seen == []


def test_menuentries_image_is_not_a_json_read(mcp):
    assert "menuentries/image" not in [e.lower() for e in D.Table(GO.OPS, GO.FIELDS, ALL).entities("cw_system_get")]


# ---- (f) paging text ------------------------------------------------------------------------------------------------


def rows(n, pad=""):
    return [{"id": i + 1, "name": f"n{i}{pad}"} for i in range(n)]


def test_full_page_without_link_says_how_to_get_next(mcp, up):
    up.reply = lambda r: httpx.Response(200, json=rows(10))
    res = call(mcp, "cw_system_list", entity="securityroles", pageSize=10)
    assert res["has_more"] is True and res["page"] == 1 and res["page_size"] == 10
    assert "page=2" in res["next"] and "pageSize=10" in res["next"]
    p = dict(up.seen[0].url.params)
    assert p["page"] == "1" and p["pageSize"] == "10"


def test_short_page_has_no_more(mcp, up):
    up.reply = lambda r: httpx.Response(200, json=rows(3))
    res = call(mcp, "cw_system_list", entity="securityroles", pageSize=10)
    assert res["has_more"] is False and "next" not in res and res["count"] == 3


def test_link_header_decides_more(mcp, up):
    up.reply = lambda r: httpx.Response(200, json=rows(10), headers={"link": '<https://x/y?page=2>; rel="next"'})
    assert call(mcp, "cw_system_list", entity="settings", pageSize=10, page=1)["has_more"] is True
    up.reply = lambda r: httpx.Response(200, json=rows(10), headers={"link": '<https://x/y?page=1>; rel="prev"'})
    assert call(mcp, "cw_system_list", entity="settings", pageSize=10, page=2)["has_more"] is False


def test_page_n_points_to_n_plus_1(mcp, up):
    up.reply = lambda r: httpx.Response(200, json=rows(5))
    res = call(mcp, "cw_system_list", entity="settings", pageSize=5, page=7)
    assert "page=8" in res["next"]


def test_cursor_paging_names_the_last_id(mcp, up):
    up.reply = lambda r: httpx.Response(200, json=rows(5))
    res = call(mcp, "cw_system_list", entity="securityroles", pageSize=5, pageId=40)
    assert "pageId=5" in res["next"] and res["page_id"] == 40
    p = dict(up.seen[0].url.params)
    assert p["pageId"] == "40" and "page" not in p


def test_page_size_is_capped_and_defaults(mcp, up):
    up.reply = lambda r: httpx.Response(200, json=[])
    call(mcp, "cw_system_list", entity="settings", pageSize=5000)
    call(mcp, "cw_system_list", entity="settings")
    assert [dict(r.url.params)["pageSize"] for r in up.seen] == [str(D.MAX_PAGE_SIZE), str(D.DEFAULT_PAGE_SIZE)]


@pytest.mark.parametrize("bad", [0, -1, "x", 1.5, True, 2**70])
def test_bad_paging_args_refused(mcp, up, bad):
    assert is_refused(call(mcp, "cw_system_list", entity="settings", page=bad))
    assert is_refused(call(mcp, "cw_system_list", entity="settings", pageSize=bad))
    assert up.seen == []


def test_oversized_page_is_cut_and_next_page_is_consistent(mcp, up):
    up.reply = lambda r: httpx.Response(200, json=rows(50, "x" * 900))
    res = call(mcp, "cw_system_list", entity="settings", pageSize=50)
    assert res["truncated"] is True and res["has_more"] is True and res["count"] < 50
    assert "Cut to" in res["note"] and f"pageSize={res['count']}" in res["next"]
    n = res["count"]
    assert f"page={n // n + 1}" in res["next"] and 50 % n == 0  # the next page starts where this one stopped


def test_empty_answer_is_an_empty_list(mcp, up):
    up.reply = lambda r: httpx.Response(204)
    res = call(mcp, "cw_system_list", entity="settings")
    assert res == {"items": [], "count": 0, "has_more": False}


def test_unpaged_list_says_to_narrow(mcp, up):
    r = next((r for r in GO.OPS if r["module"] == "System" and r["kind"] == "list" and r["cls"] == "read"
              and "pageSize" not in {p["wire"] for p in r["params"] if p["loc"] == "query"}), None)
    if r is None:
        pytest.skip("every System list is paged")
    ids, _ = D._row_ids(r)
    args = {i: 3 for i in D.IDS if i in ids}
    up.reply = lambda x: httpx.Response(200, json=rows(2))
    res = call(mcp, D.tool_name(r), entity=r["entity"], **args)
    assert res["has_more"] is False and "page" not in res
    assert is_refused(call(mcp, D.tool_name(r), entity=r["entity"], pageSize=5, **args))


def test_single_record_that_is_too_big_is_flagged(mcp, up):
    up.reply = lambda r: httpx.Response(200, json={"id": 1, "name": "x", "notes": ["y" * 400] * 200})
    text = json.dumps(call(mcp, "cw_system_get", entity="securityroles", id=1))
    assert len(text) < D.MAX_CHARS + 2000
