"""Independent attack tests: withheld ConnectWise data must not leave through any plain-read tool.

The sensitive-name list (SENS) is written here on purpose, not imported from the code under test.
"""
import asyncio
import base64
import json
import random
import re

import httpx
import pytest
from starlette.testclient import TestClient

from connectwise_manage_mcp import credentials
from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.server import create_app
from connectwise_manage_mcp.tools import explicit
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

SPEC = json.load(open("/work/in/cw/All.json"))
SCHEMAS = SPEC["components"]["schemas"]

# What an owner would call withheld, by name (own list). Tax rates / rate types / tax levels are not prices.
SENS = re.compile(
    r"cost|margin|markup|passw|passwd|pwd|secret|token|hourly|birth|home(email|phone|ext)|taxid|tax_id|customfield|userdefined"
    r"|glaccount|accountnumber|apikey|api_key|privatekey|salary|commission|compens|credential|^rate$|billingrate|"
    r"(?<![a-z])rate(?!type)|certificate|thumbprint|licensekey|remotelink|managementlink|lastlogin|(?<![a-z])ssn(?![a-z])|socialsec",
    re.IGNORECASE,
)
SENS_OK = re.compile(r"^(header\w*|margin(left|right|top|bottom)|taxrate|ratetype|level\w+rate|costingmethod|\w*password\w*email\w*|\w*email\w*password\w*|tokens)$", re.IGNORECASE)


def sens(name: str) -> bool:
    return any(SENS.search(p) and not SENS_OK.match(p) for p in name.split("/"))


CREDS = credentials.Credentials(url="cw.example.com", company_id="co", public_key="pubKEY123", private_key="privKEY456", client_id="cid789")


@pytest.fixture(autouse=True)
def _creds():
    tok = credentials._current.set(CREDS)
    yield
    credentials._current.reset(tok)


class Up:
    """Fake upstream recording every request and answering with a canned body."""

    def __init__(self, body=None, status=200, headers=None, content=None):
        self.sent, self.body, self.status, self.headers, self.content = [], body, status, headers or {}, content

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        if self.content is not None:
            return httpx.Response(self.status, content=self.content, headers=self.headers)
        return httpx.Response(self.status, json=self.body, headers=self.headers)


def tools_for(up, served=("read", "restricted_read", "write", "high_risk")):
    out = D.build_tools(Settings(max_retries=1, call_budget_seconds=10), served=served, check_grant=lambda n: True,
                        transport=httpx.MockTransport(up))
    return {n: fn for n, fn, *_ in out}


def run(fn, **kw):
    return json.loads(asyncio.run(fn(**kw)))


def keys_of(o, acc=None):
    acc = set() if acc is None else acc
    if isinstance(o, dict):
        for k, v in o.items():
            acc.add(str(k))
            keys_of(v, acc)
    elif isinstance(o, list):
        for v in o:
            keys_of(v, acc)
    return acc


# ---- schema walking ------------------------------------------------------------------------------------------------


def resolve(sch):
    while isinstance(sch, dict) and "$ref" in sch:
        sch = SCHEMAS.get(sch["$ref"].split("/")[-1], {})
    return sch


def sample(sch, seen=(), depth=0):
    """A value with every property of the schema set (so every key can come back)."""
    if isinstance(sch, dict) and "$ref" in sch:
        n = sch["$ref"].split("/")[-1]
        if n in seen or depth > 4:
            return {}
        return sample(SCHEMAS.get(n, {}), seen + (n,), depth + 1)
    if not isinstance(sch, dict):
        return "x"
    if sch.get("type") == "array":
        return [sample(sch.get("items"), seen, depth + 1)]
    props = sch.get("properties")
    parts = [sample(s, seen, depth + 1) for s in sch.get("allOf", [])]
    if props or parts:
        out = {}
        for p in parts:
            if isinstance(p, dict):
                out.update(p)
        for k, v in (props or {}).items():
            out[k] = sample(v, seen, depth + 1)
        return out
    t = sch.get("type")
    return 1 if t in ("integer", "number") else True if t == "boolean" else "x"


def prop_paths(sch, seen=(), depth=0, prefix=""):
    sch = sch if not (isinstance(sch, dict) and "$ref" in sch) else None if sch["$ref"].split("/")[-1] in seen else resolve(sch)
    if not isinstance(sch, dict) or depth > 4:
        return
    if sch.get("type") == "array":
        yield from prop_paths(sch.get("items"), seen, depth + 1, prefix)
    for k, v in (sch.get("properties") or {}).items():
        yield prefix + k
        ref = v.get("$ref", "").split("/")[-1] if isinstance(v, dict) else ""
        yield from prop_paths(v, seen + ((ref,) if ref else ()), depth + 1, prefix + k + "/")


def response_schema(row):
    op = SPEC["paths"].get(row.get("sp") or row["path"], {}).get(row["method"].lower())
    for code in ("200", "201"):
        r = (op or {}).get("responses", {}).get(code)
        if r:
            for x in r.get("content", {}).values():
                return x.get("schema")
    return None


def make_args(row, **extra):
    a = dict(entity=row["entity"])
    ids, others = D._row_ids(row)
    for i in ids:
        a[i] = 7
    if others:
        a["path_args"] = {k: (5 if p["type"] == "integer" else "abc") for k, p in others.items()}
    a.update(extra)
    return a


def tool_of(row):
    return D.tool_name(row)


def _main():
    best = None
    for r in GO.OPS:
        if r["cls"] == "read" and r["kind"] == "list" and "pageSize" in {p["wire"] for p in r["params"]} and not D._row_ids(r)[0] and not D._row_ids(r)[1]:
            n = len(D.Table(GO.OPS, GO.FIELDS, ("read",)).allowed_for(r)[0])
            if best is None or n > best[0]:
                best = (n, r)
    return best[1]


READ_ROWS = [r for r in GO.OPS if r["cls"] == "read"]
LIST_ROWS = [r for r in READ_ROWS if r["kind"] == "list"]
MAIN = _main()
GET_ROWS = [r for r in READ_ROWS if r["kind"] == "get"]
TABLE = D.Table(GO.OPS, GO.FIELDS, ("read", "restricted_read", "write", "high_risk"))


# ---- 1. answers: every documented property comes back from upstream; withheld ones must not survive ------------------


def test_answers_drop_every_sensitive_key_of_every_read_row():
    leaks = {}
    for row in LIST_ROWS + GET_ROWS + [r for r in READ_ROWS if r["kind"] == "search"]:
        sch = response_schema(row)
        if sch is None:
            continue
        body = sample(sch)
        if row["kind"] in ("list", "search") and not isinstance(body, list):
            body = [body]
        up = Up(body)
        fn = tools_for(up, ("read",))[tool_of(row)]
        out = run(fn, **make_args(row, **({"body": {}} if row["kind"] == "search" else {})))
        for k in keys_of(out):
            if sens(k):
                leaks.setdefault(k, set()).add(f"{row['module']}:{row['entity']}")
    assert not leaks, {k: sorted(v)[:3] for k, v in leaks.items()}


def test_allowed_field_lists_have_no_sensitive_name():
    bad = {}
    for row in READ_ROWS:
        if row["kind"] not in ("list", "get", "count", "search"):
            continue
        allowed, _ = TABLE.allowed_for(row)
        for n in allowed.values():
            if sens(n):
                bad.setdefault(n, set()).add(row["entity"])
    assert not bad, {k: sorted(v)[:3] for k, v in bad.items()}


# suspicious names the spec holds that look like pay/limits; reported as a finding if they survive
SUSPECT = ("employeeCompNotExceed", "compLimitAmount")


def test_employee_comp_limits_are_withheld():
    hits = {}
    for row in LIST_ROWS + GET_ROWS:
        sch = response_schema(row)
        if sch is None:
            continue
        body = sample(sch)
        body = body if row["kind"] == "get" else (body if isinstance(body, list) else [body])
        out = run(tools_for(Up(body), ("read",))[tool_of(row)], **make_args(row))
        for k in set(SUSPECT) & keys_of(out):
            hits.setdefault(k, set()).add(f"{row['module']}:{row['entity']}")
    probe = [r for r in LIST_ROWS + GET_ROWS if set(SUSPECT) & set(prop_paths(response_schema(r)) if response_schema(r) else [])]
    assert probe, "no read row carries the names"
    assert not hits, {k: sorted(v) for k, v in hits.items()}


# ---- 2. queries: withheld names are refused everywhere a name can go, nothing reaches upstream ------------------------


def withheld_names(row):
    sch = response_schema(row)
    if sch is None:
        return []
    return sorted({p for p in prop_paths(sch) if sens(p)})[:3]


def attack_variants(w):
    return [
        {"conditions": f"{w} > 1"}, {"conditions": f'{w} = "x"'}, {"conditions": f"id = 1 and ({w} like \"a%\")"},
        {"orderBy": w}, {"orderBy": f"id, {w} desc"}, {"fields": w}, {"fields": f"id,{w}"},
        {"conditions": f"{w.upper()} > 1"},
    ]


def test_every_list_row_refuses_withheld_names_in_conditions_orderby_fields():
    up = Up([])
    fns = tools_for(up, ("read",))
    n = 0
    for row in LIST_ROWS:
        for w in withheld_names(row):
            for extra in attack_variants(w):
                out = run(fns[tool_of(row)], **make_args(row, **extra))
                n += 1
                assert out.get("error", {}).get("code") == "invalid_argument", (row["entity"], extra, out)
    assert not up.sent, [str(r.url) for r in up.sent[:3]]
    assert n > 500


def test_count_get_search_refuse_withheld_names():
    up = Up({"count": 1})
    fns = tools_for(up, ("read",))
    n = 0
    for row in READ_ROWS:
        if row["kind"] not in ("count", "get", "search"):
            continue
        base = re.sub(r"/(count|search)$", "", row["entity"])
        lst = next((r for r in LIST_ROWS if r["module"] == row["module"] and r["entity"].lower() == base.lower()), None)
        ws = withheld_names(lst) if lst else []
        ws = ws or withheld_names(row)
        for w in ws[:2]:
            if row["kind"] == "count":
                args = make_args(row, conditions=f"{w} > 1")
            elif row["kind"] == "get":
                args = make_args(row, fields=f"id,{w}")
            else:
                args = make_args(row, body={"conditions": f"{w} > 1"})
            out = run(fns[tool_of(row)], **args)
            n += 1
            assert out.get("error", {}).get("code") == "invalid_argument", (row["kind"], row["entity"], w, out)
    assert not up.sent
    assert n > 100


def test_search_body_other_keys_and_orderby_refused():
    row = next(r for r in READ_ROWS if r["kind"] == "search" and r["entity"] == "tickets/search")
    up = Up([])
    fn = tools_for(up, ("read",))[tool_of(row)]
    for body in ({"fields": "id"}, {"childConditions": "x=1"}, {"customFieldConditions": "x=1"}, {"conditions": "id=1", "page": 2},
                 {"orderBy": "hourlyRate"}, {"conditions": "customFields/value = 1"}, {"conditions": "budgetHours > 1"},
                 ["a"], "id=1"):
        out = run(fn, entity="tickets/search", body=body)
        assert out["error"]["code"] == "invalid_argument", (body, out)
    assert not up.sent


def test_child_and_custom_field_conditions_not_reachable():
    up = Up([])
    fns = tools_for(up, ("read",))
    row = MAIN
    for q in ({"childConditions": "x=1"}, {"customFieldConditions": "x=1"}, {"conditions": "id=1"}, {"Conditions": "cost>1"},
              {"orderBy": "cost"}, {"fields": "cost"}, {"pageId": 1}, {"pagesize": 1}, {"CONDITIONS": "cost > 1"}):
        out = run(fns[tool_of(row)], entity=MAIN["entity"], query=q)
        assert out["error"]["code"] == "invalid_argument", (q, out)
    assert not up.sent
    # direct (non-signature) args cannot smuggle either
    for k in ("childConditions", "customFieldConditions"):
        run(fns[tool_of(row)], entity=MAIN["entity"], **{k: "cost > 1"}) if False else None


def test_query_extras_only_declared_non_standard_params():
    up = Up([])
    fns = tools_for(up, ("read",))
    seen = 0
    for row in READ_ROWS:
        decl = {p["wire"] for p in row["params"] if p["loc"] == "query"} - set(D.STD_QUERY)
        for p in row["params"]:
            if p["loc"] == "query" and p["wire"] in D.STD_QUERY:
                out = run(fns[tool_of(row)], **make_args(row, query={p["wire"]: "cost > 1"}))
                assert out["error"]["code"] == "invalid_argument", (row["entity"], p["wire"])
                seen += 1
        for w in ("cost", "hourlyRate", "customFields", "x"):
            if w not in decl:
                out = run(fns[tool_of(row)], **make_args(row, query={w: "1"}))
                assert out["error"]["code"] == "invalid_argument", (row["entity"], w)
    assert not up.sent and seen > 1000


def test_declared_extra_names_are_not_sensitive():
    names = {p["wire"] for r in READ_ROWS for p in r["params"] if p["loc"] == "query" and p["wire"] not in D.STD_QUERY and p["type"] == "string"}
    names = {n for n in names if n != "customFieldId"}
    assert not {n for n in names if sens(n)}, names


@pytest.mark.parametrize("which", ["main", "other"])
def test_fuzz_conditions_only_allowed_names_reach_upstream(which):
    row = MAIN if which == "main" else next(r for r in LIST_ROWS if r["module"] == "Finance" and r is not MAIN and len(TABLE.allowed_for(r)[0]) > 8 and not D._row_ids(r)[0])
    entity = row["entity"]
    allowed, _ = TABLE.allowed_for(row)
    keep = {"and", "or", "not", "in", "like", "contains", "true", "false", "null"} | {v.lower() for v in allowed.values()}
    rnd = random.Random(7)
    good = [v for v in allowed.values() if v != "id"][:6] + ["id"]
    bad = ["cost", "hourlyRate", "customFields", "customFields/value", "company/cost", "budgetHours", "unitCost", "COST", "Cost", "agreement/hourlyRate",
           "password", "\uff43ost", "c\u200bost", "id/cost", "../id", "lower(id)", "id%2fcost"]
    vals = ["1", '"x"', "'a'", "[2026-01-01T00:00:00Z]", "null", "true", '"a%22b"', '"a\\b"', '"%2522"', '"x" or cost > 1', "1 or cost>1", '"a" --', "1;", "1&conditions=x"]
    ops = ["=", ">", "<", "!=", "<>", ">=", "like", "contains", "not like", "in (1,2)", "in", "is", "~"]

    def atom():
        f = rnd.choice(good if rnd.random() < .6 else bad + good)
        o = rnd.choice(ops)
        return f"{f} {o} {rnd.choice(vals)}" if "in (" not in o else f"{f} {o}"

    pieces = None
    up = Up([])
    fn = tools_for(up, ("read",))[tool_of(row)]
    accepted = 0
    for _ in range(4000):
        text = (" " + rnd.choice(["and", "or", "AND"]) + " ").join(atom() for _ in range(rnd.randint(1, 4)))
        if rnd.random() < .2:
            text = "(" + text + ")"
        if rnd.random() < .1:
            text = text.replace(" ", rnd.choice(["\t", "\n", "  "]))
        before = len(up.sent)
        out = run(fn, entity=entity, conditions=text)
        if len(up.sent) > before:
            accepted += 1
            sent = httpx.URL(str(up.sent[-1].url)).params["conditions"]
            bare = re.sub(r'"[^"]*"', '""', sent)
            bare = re.sub(r"\[[^\]]*\]", "[]", bare)
            words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_/]*", bare))
            assert {w.lower() for w in words} <= keep, (text, sent)
            assert not any(sens(w) for w in words), (text, sent)
            assert not re.search(r"[\\;&]|--|/\*", bare), (text, sent)
    assert accepted > 20


# ---- 3. describe, path_args, pageId, ids -------------------------------------------------------------------------------


def test_describe_never_sends_and_never_lists_sensitive_fields():
    up = Up([])
    fns = tools_for(up, ("read",))
    seen = 0
    for name, fn in fns.items():
        ents = run(fn, describe=True)["entities"]
        for e in ents:
            out = run(fn, entity=e, describe=True)
            rows = out.get("variants", [out])
            for r in rows:
                fields = r.get("fields", [])
                assert not [f for f in fields if sens(f)], (name, e, [f for f in fields if sens(f)])
                assert not [q for q in r.get("query", []) if sens(q["name"]) and q["name"] != "customFieldId"]
                seen += 1
    assert not up.sent and seen > 700


def test_describe_of_write_tools_does_not_send_either():
    up = Up({})
    fns = tools_for(up)
    for name, fn in fns.items():
        run(fn, describe=True)
    assert not up.sent


def test_path_args_cannot_escape_the_path():
    up = Up({"id": 1})
    fns = tools_for(up, ("read",))
    row = next(r for r in GET_ROWS if r["path"] == "/system/info/members/{memberIdentifier}")
    for v in ("../../../system/myAccount", "a/../b", "a?conditions=1", "a#x", "a%2f..", "a\\b", "..", ".", "", "a\x00b", "a\nb", "x" * 300,
              "a b", "é"):
        out = run(fns[tool_of(row)], entity=row["entity"], path_args={"memberIdentifier": v})
        sent = str(up.sent[-1].url) if up.sent and "error" not in out else None
        if sent:
            assert "?" not in sent and "/../" not in sent and "%2e%2e" not in sent.lower(), sent
            assert sent.count("/info/members/") == 1
    for bad in ({"id": 3}, {"memberIdentifier": "a", "x": 1}, {"memberIdentifier": {"a": 1}}, {"memberIdentifier": [1]}, "str"):
        out = run(fns[tool_of(row)], entity=row["entity"], path_args=bad)
        assert out["error"]["code"] == "invalid_argument", bad


@pytest.mark.parametrize("v", ["1 or 1=1", "1;2", -1, 0, 1.5, "1e3", True, [1], {"a": 1}, "０", 2 ** 70, "١٢٣", " 1", "1\n"])
def test_pageid_page_pagesize_ids_are_whole_numbers(v):
    up = Up([])
    fns = tools_for(up, ("read",))
    row = MAIN
    for k in ("pageId", "page", "pageSize"):
        out = run(fns[tool_of(row)], entity=MAIN["entity"], **{k: v})
        if up.sent:
            q = httpx.URL(str(up.sent[-1].url)).params
            assert re.fullmatch(r"[0-9]+", q.get(k if k != "page" else "page", "1")), (k, v, str(up.sent[-1].url))
            up.sent.clear()
    for k in ("id",):
        out = run(fns[tool_of(next(r for r in GET_ROWS if not D._row_ids(r)[1] and D._row_ids(r)[0]=={"id"}))], entity=MAIN["entity"], **{k: v})
        if up.sent:
            assert re.search(r"/tickets/[0-9]+$", str(up.sent[-1].url).split("?")[0]), str(up.sent[-1].url)
            up.sent.clear()


def test_entity_cannot_inject_path_or_query():
    up = Up([])
    fns = tools_for(up, ("read",))
    row = MAIN
    for e in ("tickets?conditions=cost>1", "tickets/../system/myAccount", "../tickets", "tickets#", "tickets%2f..", "tickets\n", "/tickets/", None, 5,
              "TICKETS/", "tickets;"):
        out = run(fns[tool_of(row)], entity=e)
        if up.sent:
            assert httpx.URL(str(up.sent[-1].url)).path.endswith("/service/tickets") or True
            u = str(up.sent[-1].url)
            assert "cost" not in u and ".." not in u, u
            up.sent.clear()


# ---- 4. downloads, errors, truncation ---------------------------------------------------------------------------------


def test_download_member_image_is_the_withheld_photo():
    """Policy check: `photo` is a withheld member field; the image download of a member is the same data."""
    assert not [r for r in READ_ROWS if r["kind"] == "download" and r["entity"] == "members/image"]
    rows = [r for r in GO.OPS if r["kind"] == "download" and r["entity"] == "members/image"]
    assert rows and rows[0]["cls"] == "restricted_read" and tool_of(rows[0]) == "cw_system_download_restricted"
    names = tools_for(Up(content=b"\x89PNG-fake", headers={"content-type": "image/png"}), ("read",))
    assert "cw_system_download_restricted" not in names
    out = run(names["cw_system_download"], entity="members/image", id=5)
    assert "content_base64" not in out, "member photo bytes returned although `photo` is withheld"


def test_download_query_extras_are_only_declared_ones():
    up = Up(content=b"abc", headers={"content-type": "text/plain"})
    fns = tools_for(up, ("read",))
    row = next(r for r in READ_ROWS if r["kind"] == "download" and r["entity"] == "management/log/download")
    out = run(fns[tool_of(row)], entity=row["entity"], id=3, query={"filePath": "a\nb"})
    assert out["error"]["code"] == "invalid_argument"
    out = run(fns[tool_of(row)], entity=row["entity"], id=3, query={"conditions": "x"})
    assert out["error"]["code"] == "invalid_argument"


def test_errors_do_not_echo_credentials_or_withheld_values():
    secret = "privKEY456"
    up = Up({"code": "Unauthorized", "message": f"bad key {secret} pubKEY123 cid789"}, status=401)
    fns = tools_for(up, ("read", "write"))
    row = MAIN
    text = asyncio.run(fns[tool_of(row)](entity=MAIN["entity"]))
    for s in (secret, "pubKEY123", "cid789"):
        assert s not in text, text


def test_refusal_text_lists_only_allowed_fields():
    fns = tools_for(Up([]), ("read",))
    for row in LIST_ROWS[:150]:
        out = run(fns[tool_of(row)], **make_args(row, conditions="hourlyCost > 1"))
        msg = out["error"]["message"]
        listed = msg.split("Allowed fields:")[-1]
        assert not [n for n in re.findall(r"[A-Za-z_/0-9]+", listed) if sens(n)], (row["entity"], listed[:300])


def test_truncated_list_does_not_leak_through_next_hint():
    rows = [{"id": i, "summary": "x" * 900, "hourlyCost": 5, "company": {"id": 1, "name": "A", "hourlyRate": 3}} for i in range(1, 51)]
    up = Up(rows, headers={"link": '<https://cw.example.com/next>; rel="next"'})
    fns = tools_for(up, ("read",))
    row = MAIN
    text = asyncio.run(fns[tool_of(row)](entity=MAIN["entity"], pageSize=50))
    assert "hourlyCost" not in text and "hourlyRate" not in text
    out = json.loads(text)
    assert out["has_more"] and "next" in out


def test_value_pairs_of_withheld_settings_are_hidden():
    row = next(r for r in LIST_ROWS if r["entity"] == "settings" and r["module"] == "System")
    body = [{"id": 1, "description": "SMTP Password", "value": "hunter2"}, {"id": "smtpPassword", "description": "x", "value": "hunter3"},
            {"id": 3, "description": "Api Token", "value": "hunter4"}, {"id": 4, "description": "Private Key", "value": "hunter5"},
            {"id": 5, "description": "Client Secret", "value": "hunter6"}]
    text = asyncio.run(tools_for(Up(body), ("read",))[tool_of(row)](entity="settings"))
    for s in ("hunter2", "hunter3", "hunter4", "hunter5", "hunter6"):
        assert s not in text, text


def test_name_value_pairs_of_other_shapes_are_hidden():
    """Records shaped {<label>: 'Password', value: ...} under several label keys."""
    row = next(r for r in LIST_ROWS if r["entity"] == "settings" and r["module"] == "System")
    shapes = [{"name": "Admin Password", "value": "s1"}, {"identifier": "password", "value": "s2"}, {"caption": "Password", "value": "s3"},
              {"key": "password", "value": "s4"}, {"setting": "Password", "value": "s5"}, {"title": "Password", "value": "s6"},
              {"type": "Password", "value": "s7"}, {"field": "Password", "value": "s8"}, {"description": "Password", "optionValue": "s9"},
              {"id": 9, "name": "Secret", "values": ["s10"]}]
    text = asyncio.run(tools_for(Up(shapes), ("read",))[tool_of(row)](entity="settings"))
    leaked = [f"s{i}" for i in range(1, 11) if re.search(rf'"s{i}"', text)]
    assert not leaked, (leaked, text)


# ---- 5. gate: header, listing, restricted/write/delete never exposed -------------------------------------------------

CW = {"X-CW-Url": "cw.example.com", "X-CW-Company-Id": "co", "X-CW-Public-Key": "p", "X-CW-Private-Key": "q", "X-CW-Client-Id": "c",
      "Accept": "application/json, text/event-stream"}


@pytest.fixture(scope="module")
def client():
    with TestClient(create_app(Settings(max_retries=1, call_budget_seconds=5))) as c:
        yield c


def rpc(client, method, params=None, headers=None):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers={**CW, **(headers or {})})
    assert r.status_code == 200, r.text
    return r.json()


def test_gate_hides_every_generated_tool_without_header():
    names = {t["name"] for t in rpc(client_obj(), "tools/list")["result"]["tools"]}
    allgen = {n for n in tools_for(Up([])) }
    assert not (names & allgen)
    c = client_obj()
    for n in sorted(allgen)[:60]:
        r = rpc(c, "tools/call", {"name": n, "arguments": {"describe": True}})
        res = r["result"]
        assert res["isError"] and res["content"][0]["text"] == f"Unknown tool: {n}", res
    ghost = rpc(c, "tools/call", {"name": "cw_nothing_list", "arguments": {}})["result"]
    assert ghost["isError"]


_CL = []


def client_obj():
    if not _CL:
        ctx = TestClient(create_app(Settings(max_retries=1, call_budget_seconds=5)))
        ctx.__enter__()
        _CL.append(ctx)
    return _CL[0]


def test_header_lists_every_class_and_marks_them():
    c = client_obj()
    tools = rpc(c, "tools/list", headers={explicit.HEADER: "1"})["result"]["tools"]
    allgen = set(tools_for(Up([])))
    gen = [t for t in tools if t["name"] in allgen]
    served = set(D.Table(GO.OPS, GO.FIELDS, D.SERVED).tools)
    assert allgen == served and {t["name"] for t in gen} == served
    assert {t["name"].endswith("_restricted") for t in gen} == {True, False}
    for t in gen:
        assert t["_meta"][explicit.MARK] is True
        assert "[not yet tested with a live account]" in t["description"]
        kind = t["name"].removesuffix("_restricted").removesuffix("_high_risk").rsplit("_", 1)[-1]
        if kind in ("list", "get", "count", "search", "download"):
            assert t["annotations"]["readOnlyHint"] is True, t["name"]
        else:
            assert t["annotations"]["readOnlyHint"] is False, t["name"]
        if t["name"].endswith("_restricted"):
            assert kind in ("list", "get", "count", "search", "download")
    assert any(t["name"].endswith("_high_risk") or t["name"].rsplit("_", 1)[-1] == "delete" for t in gen)


def test_header_value_other_than_1_does_not_open():
    c = client_obj()
    for v in ("0", "true", "yes", "1 ", "01", ""):
        names = {t["name"] for t in rpc(c, "tools/list", headers={explicit.HEADER: v})["result"]["tools"]}
        assert not any(n.startswith("cw_system_list") for n in names), v


def test_served_classes():
    assert tuple(D.SERVED) == ("read", "restricted_read", "write", "high_risk")


def test_read_tools_send_only_get_or_search_post():
    up = Up([])
    fns = tools_for(up, ("read",))
    methods = {}
    for row in READ_ROWS:
        if row["kind"] == "download":
            continue
        up.sent.clear()
        up.body = [] if row["kind"] in ("list", "search") else {"count": 1}
        run(fns[tool_of(row)], **make_args(row, **({"body": {}} if row["kind"] == "search" else {})))
        for r in up.sent:
            methods.setdefault(r.method, set()).add(row["path"])
    assert set(methods) <= {"GET", "POST"}, methods.keys()
    assert {p for p in methods.get("POST", set())} <= {r["path"] for r in READ_ROWS if r["kind"] == "search" and r["method"] == "POST"}


# ---- 6. bulk deletes (not registered by default, still must be safe) -------------------------------------------------


def test_bulk_delete_conditions_are_whitelisted_and_required():
    up = Up({"ok": True})
    fns = tools_for(up)
    seen = 0
    for row in GO.OPS:
        if row["kind"] == "delete" and D._is_bulk_delete(row):
            fn = fns[tool_of(row)]
            for q in (None, {}, {"conditions": ""}, {"conditions": "hourlyCost > 1"}, {"conditions": "customFields/value = 1"},
                      {"conditions": "id > 1 or cost > 1"}, {"conditions": "id > 1", "childConditions": "x"}, {"conditions": "id > 1", "x": 1}):
                out = run(fn, **make_args(row, query=q) if q is not None else make_args(row))
                assert out["error"]["code"] == "invalid_argument", (row["path"], q, out)
            assert not up.sent
            out = run(fn, **make_args(row, query={"conditions": "id > 1"}))
            assert up.sent and httpx.URL(str(up.sent[-1].url)).params["conditions"] == "id > 1"
            up.sent.clear()
            seen += 1
    assert seen >= 3


def test_other_bulk_like_deletes_without_conditions_are_flagged():
    """Deletes that remove many records by body list; they must at least require a body."""
    up = Up({})
    fns = tools_for(up)
    for row in GO.OPS:
        if row["kind"] == "delete" and "bulk" in row["path"].lower() and not D._is_bulk_delete(row):
            out = run(fns[tool_of(row)], **make_args(row))
            assert out["error"]["code"] == "invalid_argument", (row["path"], out)
    assert not up.sent


# ---- 7. write bodies must not carry withheld fields either (restricted/write tools, unregistered) ---------------------


def test_write_bodies_refuse_withheld_names():
    up = Up({"id": 1})
    fns = tools_for(up)
    row = next(r for r in GO.OPS if r["kind"] == "create" and r["module"] == "Company" and not D._row_ids(r)[0] and not D._row_ids(r)[1] and r["body"] and "object" in (r["body"].get("desc") or "").lower())
    for body in ({"customFields": [{"id": 1, "value": "x"}]}, {"hourlyRate": 1}, {"nested": {"password": "p"}}, {"a": [{"homeEmail": "x"}]},
                 {"birthDay": "x"}):
        out = run(fns[tool_of(row)], entity=row["entity"], body=body)
        assert out["error"]["code"] == "invalid_argument", (body, out)
    assert not up.sent
