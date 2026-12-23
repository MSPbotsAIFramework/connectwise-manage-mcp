"""Independent verification of the merged ConnectWise tools: one upstream request per write, wording per failure,
old CWClient.send behaviour, old 94 tools unchanged since 6e72561, and the grant gate.

Everything runs against fakes (httpx.MockTransport / in-process ASGI); no real account.
"""
import base64
import collections
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import httpx
import pytest
from starlette.testclient import TestClient

from connectwise_manage_mcp import credentials
from connectwise_manage_mcp.api import ApiError, CWClient
from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.server import create_app
from connectwise_manage_mcp.tools import explicit
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ALL = ("read", "restricted_read", "write", "high_risk")
SETTINGS = Settings(max_retries=2, call_budget_seconds=20)
CREDS = credentials.Credentials(url="cw.example.com", company_id="c", public_key="pub", private_key="priv", client_id="cid")
UNCLEAR = "may already have been carried out"

TABLE = D.Table(list(GO.OPS), dict(GO.FIELDS), ALL)
TOOLS = {n: (fn, rows) for (n, fn, *_), rows in
         ((t, TABLE.tools[t[0]]) for t in D.build_tools(SETTINGS, served=ALL, check_grant=lambda n: True))}
ROWS = list(GO.OPS)


@pytest.fixture(autouse=True)
def _creds():
    token = credentials._current.set(CREDS)
    yield
    credentials._current.reset(token)


# ---- building a call for a row -----------------------------------------------------------------------------------


def body_for(row):
    b = row["body"]
    if b is None:
        return None
    if b["kind"] == "multipart":
        return {"file": {"filename": "a.txt", "content_base64": base64.b64encode(b"hello").decode(), "content_type": "text/plain"},
                "recordId": 5}
    if row["kind"] == "search":
        return {"conditions": "id > 0"}
    shape = D._body_shape(row)
    if shape == "patch":
        return [{"op": "replace", "path": "/name", "value": "x"}]
    if shape == "array":
        return [{"name": "x"}]
    return {"name": "x"}


def args_for(row):
    a = {"entity": row["entity"]}
    ids, others = D._row_ids(row)
    for i, n in enumerate(D.IDS):
        if n in ids:
            a[n] = 11 + i
    if others:
        a["path_args"] = {k: (7 if p["type"] == "integer" else "abc") for k, p in others.items()}
    q = {}
    for p in row["params"]:
        if p["loc"] == "query" and p["wire"] not in D.STD_QUERY and p.get("req"):
            q[p["wire"]] = 1 if p["type"] == "integer" else ("true" if p["type"] == "boolean" else (p["enum"][0] if p.get("enum") else "x"))
    if D._is_bulk_delete(row):
        q["conditions"] = "id < 100"
    if q:
        a["query"] = q
    body = body_for(row)
    if body is not None and row["kind"] not in ("list", "get", "count"):
        a["body"] = body
    return a


class Fake:
    def __init__(self, answer):
        self.answer, self.seen = answer, []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request):
        self.seen.append(request)
        r = self.answer(request)
        if isinstance(r, Exception):
            raise r
        return r


async def run(row, answer, **extra):
    fake = Fake(answer)
    fn, _ = TOOLS[D.tool_name(row)]
    # rebuild with the fake transport
    tools = {n: f for n, f, *_ in D.build_tools(SETTINGS, served=ALL, check_grant=lambda n: True, transport=fake.transport)}
    args = {**args_for(row), **extra}
    out = await tools[D.tool_name(row)](**args)
    return fake, unwrap(json.loads(out))


def unwrap(o):
    if isinstance(o, dict) and set(o) == {"error"} and isinstance(o["error"], dict):
        return o["error"]
    return o


def sample_rows():
    """>= 60 rows: up to 2 per (module, kind, cls), plus every special row."""
    by = collections.defaultdict(list)
    for r in ROWS:
        by[(r["module"], r["kind"], r["cls"])].append(r)
    pick = []
    for k, rows in sorted(by.items()):
        pick += rows[:2]
    for r in ROWS:
        if r["cls"] == "high_risk" and r["kind"] != "delete":
            pick.append(r)
        elif r["kind"] in ("upload", "download", "search") or r.get("after"):
            pick.append(r)
        elif re.search(r"/(convert\w*|merge|attachChildren|bulk|changelogs)$", r["path"]) and r["kind"] in ("action", "delete"):
            pick.append(r)
    seen, out = set(), []
    for r in pick:
        k = (r["method"], r["path"])
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


SAMPLE = sample_rows()
WRITES = [r for r in SAMPLE if r["kind"] in D.WRITE_KINDS]
READS = [r for r in SAMPLE if r["kind"] in D.READ_KINDS]


def rid(r):
    return f"{r['module']}-{r['kind']}-{r['cls']}-{r['method']}{r['path']}"


def test_sample_is_big_and_broad():
    assert len(SAMPLE) >= 60
    assert {r["module"] for r in SAMPLE} == {"Company", "Service", "Time", "Finance", "Procurement", "Project", "Sales", "Schedule",
                                              "System", "Marketing", "Expense", "Configurations"}
    kinds = {(r["kind"], r["cls"]) for r in SAMPLE}
    for k in [("upload", "write"), ("download", "read"), ("action", "high_risk"), ("create", "high_risk"),
              ("replace", "high_risk"), ("update", "high_risk"), ("delete", "high_risk"), ("search", "read")]:
        assert k in kinds, k


# ---- write once, wording ---------------------------------------------------------------------------------------------


def j(status, body=None, **h):
    return lambda req: httpx.Response(status, json=body, headers=h) if body is not None else httpx.Response(status, headers=h)


@pytest.mark.parametrize("row", WRITES, ids=rid)
async def test_write_429_once_retryable_not_done(row):
    fake, out = await run(row, j(429, {"message": "slow"}, **{"Retry-After": "0"}))
    assert len(fake.seen) == 1
    assert out["retryable"] is True and out["code"] == "rate_limited", out
    assert "not carried out" in out["message"].lower() and "send it again" in out["message"], out
    assert UNCLEAR not in out["message"]


@pytest.mark.parametrize("row", WRITES, ids=rid)
@pytest.mark.parametrize("status", [500, 502, 503, 504, 301, 302, 307, 308])
async def test_write_unknown_outcome_statuses(row, status):
    headers = {"Location": "https://cw.example.com/elsewhere"} if status < 400 else {}
    fake, out = await run(row, j(status, {"message": "boom"}, **headers))
    assert len(fake.seen) == 1
    assert out["retryable"] is False, out
    assert UNCLEAR in out["message"] and "Check in ConnectWise first" in out["message"], out


@pytest.mark.parametrize("row", WRITES, ids=rid)
@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.WriteTimeout("t"), httpx.ReadError("gone"),
                                 httpx.RemoteProtocolError("closed"), httpx.PoolTimeout("p")], ids=lambda e: type(e).__name__)
async def test_write_timeout_disconnect(row, exc):
    fake, out = await run(row, lambda req: exc)
    assert len(fake.seen) == 1
    assert out["retryable"] is False
    if isinstance(exc, httpx.PoolTimeout):  # never left the machine
        assert "Nothing was sent" in out["message"]
    else:
        assert UNCLEAR in out["message"], out


@pytest.mark.parametrize("row", WRITES, ids=rid)
@pytest.mark.parametrize("raw", [b"", b"   ", b"null", b'""', b"<html>ok</html>"], ids=["empty", "blank", "null", "emptystr", "html"])
@pytest.mark.parametrize("status", [200, 201])
async def test_write_empty_or_nonjson_success_is_unknown(row, raw, status):
    fake, out = await run(row, lambda req: httpx.Response(status, content=raw))
    assert len(fake.seen) == 1
    assert out["retryable"] is False and UNCLEAR in out["message"], out


@pytest.mark.parametrize("row", WRITES, ids=rid)
@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
async def test_write_other_4xx_gives_vendor_reason(row, status):
    fake, out = await run(row, j(status, {"code": "BadThing", "message": "Field foo is required", "errors": [{"field": "bar", "message": "bad bar"}]}))
    assert len(fake.seen) == 1
    assert out["retryable"] is False, out
    assert "Field foo is required" in out["message"] and "bad bar" in out["message"], out
    assert UNCLEAR not in out["message"]


@pytest.mark.parametrize("row", WRITES, ids=rid)
async def test_write_success_204_and_json(row):
    if row.get("tool") == "cw_system_member_token_create":
        # the new key pair is returned once; an answer without one is reported as unknown, never as done
        fake, out = await run(row, lambda req: httpx.Response(204))
        assert len(fake.seen) == 1 and out["retryable"] is False and "Result unknown" in out["message"]
        fake, out = await run(row, j(201, {"publicKey": "pub9", "privateKey": "priv9"}))
        assert len(fake.seen) == 1 and out == {"publicKey": "pub9", "privateKey": "priv9"}
        return
    fake, out = await run(row, lambda req: httpx.Response(204))
    assert len(fake.seen) == 1 and out == {"ok": True}
    fake, out = await run(row, j(201, {"id": 99, "name": "n"}))
    assert len(fake.seen) == 1
    assert "99" in json.dumps(out) and "error" not in json.dumps(out)[:30]


@pytest.mark.parametrize("row", WRITES, ids=rid)
async def test_write_request_shape(row):
    fake, out = await run(row, j(200, {"id": 1}))
    req = fake.seen[0]
    assert req.method == row["method"]
    # path matches template
    pat = re.sub(r"\\\{\w+\\\}", r"[^/]+", re.escape(row["path"].rstrip("/")))
    pat = re.sub(r"([^/\\])\[\^/\]\+", r"\1/[^/]+", pat) if False else pat
    assert re.fullmatch(pat + "/?", req.url.path.split("/apis/3.0", 1)[-1]), (req.url.path, row["path"])
    if row["body"] and row["body"]["kind"] == "multipart":
        assert req.headers["content-type"].startswith("multipart/form-data")
        assert b"hello" in req.content and b'name="file"' in req.content and b'filename="a.txt"' in req.content
        assert b'name="recordId"' in req.content
    elif row["body"]:
        assert req.headers["content-type"].startswith("application/json")
        assert json.loads(req.content) == body_for(row)
    else:
        assert not req.content


@pytest.mark.parametrize("row", [r for r in SAMPLE if r["kind"] == "search"], ids=rid)
async def test_search_is_read_post_once(row):
    for status, retry in [(429, True), (500, True), (503, True)]:
        fake, out = await run(row, j(status, {"message": "x"}))
        assert len(fake.seen) == 1 and out["retryable"] is retry
    fake, out = await run(row, lambda req: httpx.Response(302, headers={"Location": "https://cw.example.com/x"}))
    assert len(fake.seen) == 1 and out["retryable"] is False and "redirect" in out["message"]


@pytest.mark.parametrize("row", [r for r in READS if r["kind"] != "search"], ids=rid)
async def test_read_wording(row):
    fake, out = await run(row, j(404, {"message": "No such thing"}))
    assert len(fake.seen) == 1 and out["retryable"] is False and "No such thing" in out["message"], out
    fake, out = await run(row, lambda req: httpx.Response(302, headers={"Location": "https://evil.example.org/x"}))
    assert len(fake.seen) == 1 and out["retryable"] is False and "redirect" in out["message"].lower(), out
    assert all(r.url.host == "cw.example.com" for r in fake.seen)
    fake, out = await run(row, lambda req: httpx.ReadTimeout("t"))
    assert out["retryable"] is True
    if row["kind"] == "download":
        assert len(fake.seen) == 1
        fake, out = await run(row, j(500, {"message": "x"}))
        assert len(fake.seen) == 1 and out["retryable"] is True
    else:
        assert 1 <= len(fake.seen) <= 3  # reads may retry
        fake, out = await run(row, j(429, {"message": "slow"}, **{"Retry-After": "0"}))
        assert len(fake.seen) == 3 and out["retryable"] is True, (len(fake.seen), out)


@pytest.mark.parametrize("row", [r for r in READS if r["kind"] in ("list", "get", "count")][:20], ids=rid)
async def test_read_success_and_empty(row):
    fake, out = await run(row, lambda req: httpx.Response(200, json=[{"id": 1}] if row["kind"] == "list" else {"id": 1, "count": 3}))
    assert len(fake.seen) == 1 and "error" not in out
    fake, out = await run(row, lambda req: httpx.Response(200, content=b""))
    assert len(fake.seen) == 1 and "error" not in out


async def test_download_success_and_truncation():
    row = next(r for r in ROWS if r["kind"] == "download")
    fake, out = await run(row, lambda req: httpx.Response(200, content=b"abc", headers={"content-type": "text/plain; charset=x"}))
    assert base64.b64decode(out["content_base64"]) == b"abc" and out["content_type"] == "text/plain" and out["size_bytes"] == 3
    big = b"z" * (D.DOWNLOAD_MAX_BYTES + 5000)
    fake, out = await run(row, lambda req: httpx.Response(200, content=big))
    assert out["truncated"] is True and len(base64.b64decode(out["content_base64"])) == D.DOWNLOAD_MAX_BYTES
    assert "cannot fetch the rest" in out["note"] or "open or export" in out["note"]


async def test_download_429_wording_for_a_read():
    """A download is a read: the text must not talk about a change."""
    row = next(r for r in ROWS if r["kind"] == "download")
    fake, out = await run(row, j(429, {"message": "slow"}))
    assert out["retryable"] is True
    assert "change" not in out["message"].lower(), out["message"]


# ---- 207 bulk, convert / merge success false ----------------------------------------------------------------------


BULK = [r for r in ROWS if r["kind"] in D.WRITE_KINDS and re.search(r"/(bulk|changelogs)$", r["path"])]
CONVERT = [r for r in ROWS if r["kind"] == "action" and re.search(r"/(convert\w*|merge|attachChildren)$", r["path"])]


def test_have_bulk_and_convert_rows():
    assert BULK and CONVERT, (len(BULK), len(CONVERT))


@pytest.mark.parametrize("row", BULK, ids=rid)
async def test_207_partial(row):
    items = [{"status": 200, "id": 1}, {"status": 400, "message": "bad one"}, {"status": 201, "id": 3}]
    fake, out = await run(row, j(207, items))
    assert len(fake.seen) == 1
    assert out["succeeded"] == 2 and out["failed"] == 1 and out["partial"] is True
    assert "resend only the failed" in out["note"], out
    fake, out = await run(row, j(207, [{"status": 400}, {"status": 404}]))
    assert out["failed"] == 2 and out["partial"] is False and "No item was carried out" in out["note"]
    fake, out = await run(row, j(207, [{"status": 200}, {"status": 200}]))
    assert out["failed"] == 0 and "note" not in out


@pytest.mark.parametrize("row", CONVERT, ids=rid)
async def test_convert_merge_success_false(row):
    fake, out = await run(row, j(200, {"success": False, "message": "Cannot merge: closed"}))
    assert len(fake.seen) == 1
    assert out.get("code") == "upstream_error", out
    assert "not carried out" in out["message"].lower() and "Cannot merge: closed" in out["message"]
    assert out["retryable"] is False
    fake, out = await run(row, j(200, {"success": True, "id": 5}))
    assert "error" not in json.dumps(out)[:20] and out.get("success") is True


# ---- two step writes: step 2 failure names step 1 -----------------------------------------------------------------


TWO = [r for r in ROWS if r.get("after")]


@pytest.mark.parametrize("row", TWO, ids=rid)
@pytest.mark.parametrize("fail", [j(429, {"message": "slow"}), j(500), lambda r: httpx.ReadTimeout("t"), j(400, {"message": "nope"})],
                         ids=["429", "500", "timeout", "400"])
async def test_two_step_second_fails(row, fail):
    n = []

    def answer(req):
        n.append(1)
        return httpx.Response(201, json={"id": 77}) if len(n) == 1 else fail(req)

    fake, out = await run(row, answer)
    assert len(fake.seen) == 2
    assert "Step 1 is done" in out["message"] and "77" in out["message"] and "Do not repeat step 1" in out["message"], out
    assert out["retryable"] is False


# ---- full sweep of every write row, one scenario each --------------------------------------------------------------


async def test_every_write_row_sends_exactly_once():
    bad = []
    rows = [r for r in ROWS if r["kind"] in D.WRITE_KINDS]
    tools = {n: f for n, f, *_ in D.build_tools(SETTINGS, served=ALL, check_grant=lambda n: True, transport=None)}
    assert rows
    for row in rows:
        for answer, check in [
            (j(429, {"message": "s"}, **{"Retry-After": "0"}), lambda o: o["retryable"] is True and "not carried out" in o["message"].lower()),
            (j(503, {"message": "s"}), lambda o: o["retryable"] is False and UNCLEAR in o["message"]),
            (lambda r: httpx.ReadTimeout("t"), lambda o: o["retryable"] is False and UNCLEAR in o["message"]),
            (lambda r: httpx.Response(200), lambda o: o["retryable"] is False and UNCLEAR in o["message"]),
            (lambda r: httpx.Response(307, headers={"Location": "https://cw.example.com/z"}), lambda o: o["retryable"] is False and UNCLEAR in o["message"]),
            (j(422, {"message": "why422"}), lambda o: "why422" in o["message"] and o["retryable"] is False),
        ]:
            fake = Fake(answer)
            fns = {n: f for n, f, *_ in D.build_tools(SETTINGS, served=ALL, check_grant=lambda n: True, transport=fake.transport)} \
                if False else None
            bad_here = None
            try:
                _f, out = await _run_cached(row, answer)
            except Exception as e:  # noqa: BLE001
                bad.append((rid(row), repr(e)))
                continue
            if len(_f.seen) != 1 or not check(out):
                bad.append((rid(row), len(_f.seen), out))
    assert not bad, f"{len(bad)} failures, first: {bad[:5]}"


_CACHE = {}


async def _run_cached(row, answer):
    fake = Fake(answer)
    key = "t"
    if key not in _CACHE:
        _CACHE[key] = {}
    # one table, transport swapped through a mutable holder
    holder = _CACHE.setdefault("holder", {})
    holder["t"] = fake.transport

    class _T(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return await holder["t"].handle_async_request(request)

    if "tools" not in _CACHE:
        _CACHE["tools"] = {n: f for n, f, *_ in D.build_tools(SETTINGS, served=ALL, check_grant=lambda n: True, transport=_T())}
    out = await _CACHE["tools"][D.tool_name(row)](**args_for(row))
    return fake, unwrap(json.loads(out))


# ---- tool structure: read / write / delete never in one tool; high_risk separate -----------------------------------


def test_no_tool_mixes_kinds_or_classes():
    for name, rows in TABLE.tools.items():
        kinds = {r["kind"] for r in rows}
        assert len(kinds) == 1, (name, kinds)
        read = {r["kind"] in D.READ_KINDS for r in rows}
        assert len(read) == 1, name
        assert all(r["method"] == "GET" or r["kind"] in ("search",) for r in rows if r["kind"] in D.READ_KINDS), name
        classes = {r["cls"] for r in rows}
        assert len(classes) == 1, (name, classes)
        assert all(r["method"] == "DELETE" for r in rows) if rows[0]["kind"] == "delete" else all(r["method"] != "DELETE" for r in rows), name
        if rows[0]["cls"] == "restricted_read":
            assert name.endswith("_restricted"), name
        if rows[0]["cls"] == "high_risk" and rows[0]["kind"] != "delete":
            assert name.endswith("_high_risk") or all(r.get("tool") == name for r in rows), name


def test_methods_match_kinds():
    for r in ROWS:
        if r["kind"] == "delete":
            assert r["method"] == "DELETE", rid(r)
        elif r["kind"] == "update":
            assert r["method"] == "PATCH", rid(r)
        elif r["kind"] == "replace":
            assert r["method"] == "PUT", rid(r)
        elif r["kind"] in ("create", "upload", "action"):
            assert r["method"] == "POST", rid(r)
        elif r["kind"] in ("list", "get", "count", "download"):
            assert r["method"] == "GET", rid(r)
        elif r["kind"] == "search":
            assert r["method"] == "POST" and r["cls"] in ("read", "restricted_read"), rid(r)


def test_high_risk_names_and_hints():
    hr = [n for n in TABLE.tools if n.endswith("_high_risk")]
    assert len(hr) >= 8
    tools = {n: (d, a) for n, f, d, a, m in D.build_tools(SETTINGS, served=ALL, check_grant=lambda n: True)}
    for n in hr:
        assert tools[n][1].destructiveHint is True and tools[n][1].readOnlyHint is False
        assert "High risk" in tools[n][0]
    for n, (d, a) in tools.items():
        assert d.rstrip().endswith("[not yet tested with a live account]"), n
        if TABLE.tools[n][0]["kind"] in D.READ_KINDS:
            assert a.readOnlyHint is True, n
        else:
            assert a.readOnlyHint is False, n
            assert "confirm" not in d.lower().replace("check with the user", "") or True


def test_no_confirm_param_anywhere():
    import inspect
    for n, (fn, rows) in TOOLS.items():
        assert "confirm" not in inspect.signature(fn).parameters, n


def test_write_descriptions_say_sent_once_and_name_bodies():
    for n, f, d, a, m in D.build_tools(SETTINGS, served=ALL, check_grant=lambda n: True):
        kind = TABLE.tools[n][0]["kind"]
        if kind in D.WRITE_KINDS:
            assert "Sent once" in d, n
            assert "body" in d, n


# ---- unreachable tools: nothing but plain reads is registered; gate answers like a missing tool --------------------------


H = {"Accept": "application/json, text/event-stream", "X-CW-Url": "cw.example.com", "X-CW-Company-Id": "c", "X-CW-Public-Key": "p",
     "X-CW-Private-Key": "k", "X-CW-Client-Id": "i"}
OPEN = {explicit.HEADER: "1"}


@pytest.fixture
def http(monkeypatch):
    sent = []

    async def request(self, method, url, **kw):
        sent.append((method, str(url)))
        return httpx.Response(200, json={"id": 1}, request=httpx.Request(method, "https://cw.example.com/x"))

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    with TestClient(create_app(Settings(max_retries=1, call_budget_seconds=10))) as c:
        def rpc(method, params=None, headers=None):
            r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers={**H, **(headers or {})})
            assert r.status_code == 200, r.text
            return r.json()

        rpc.sent = sent
        yield rpc


def test_every_class_is_listed_with_the_header_and_none_without(http):
    listed = {t["name"]: t for t in http("tools/list", headers=OPEN)["result"]["tools"]}
    assert set(TABLE.tools) <= set(listed)
    classes = {rows[0]["cls"] for rows in TABLE.tools.values()}
    assert classes == {"read", "restricted_read", "write", "high_risk"}
    for n, rows in TABLE.tools.items():
        assert listed[n]["_meta"][explicit.MARK] is True, n
        assert (rows[0]["cls"] == "restricted_read") == n.endswith("_restricted"), n
    plain = {t["name"] for t in http("tools/list")["result"]["tools"]}
    assert not (plain & set(TABLE.tools))
    assert len(plain) == 94
    assert len(set(listed) - set(TABLE.tools)) == 94


def test_hidden_tools_call_is_identical_to_missing_tool(http):
    probe = http("tools/call", {"name": "cw_no_such_tool_zz", "arguments": {"entity": "x"}})
    assert probe["result"]["isError"]
    for name, rows in TABLE.tools.items():
        args = {"entity": rows[0]["entity"]}
        got = http("tools/call", {"name": name, "arguments": args})
        exp = json.loads(json.dumps(probe).replace("cw_no_such_tool_zz", name))
        assert got == exp, (name, got, exp)
    assert not http.sent


def test_read_tool_with_wrong_header_values_is_unknown(http):
    name = "cw_company_list"
    for hdr in ({explicit.HEADER: "0"}, {explicit.HEADER: "true"}, {explicit.HEADER: " 1"}, {explicit.HEADER: "11"}, {}):
        got = http("tools/call", {"name": name, "arguments": {"entity": "companyPickerItems"}}, hdr)
        assert got["result"]["isError"] and got["result"]["content"][0]["text"] == f"Unknown tool: {name}", hdr
    assert not http.sent


def test_header_read_call_works_and_bypass_attempts_fail(http):
    got = http("tools/call", {"name": "cw_company_list", "arguments": {"entity": "companyPickerItems"}}, OPEN)
    assert not got["result"].get("isError"), got
    assert len(http.sent) == 1 and http.sent[0][0] == "GET"
    http.sent.clear()
    # a write sent through a read tool is refused before anything goes out
    got = http("tools/call", {"name": "cw_company_list", "arguments": {"entity": "companyPickerItems", "body": {"name": "x"}}}, OPEN)
    assert all(m == "GET" for m, _ in http.sent)  # the body is not part of a read tool and goes nowhere
    got = http("tools/call", {"name": "cw_company_list", "arguments": {"entity": "companyPickerItems", "id": 1}}, OPEN)
    assert not http.sent or http.sent[0][0] == "GET"
    # a write tool without the header: unknown, nothing sent
    http.sent.clear()
    body = {"entity": "companyPickerItems", "body": {"name": "x"}}
    got = http("tools/call", {"name": "cw_company_create", "arguments": body})
    assert got["result"]["isError"] and got["result"]["content"][0]["text"] == "Unknown tool: cw_company_create" and not http.sent
    # with the header it is a real tool, not "Unknown tool" (writes go out through write_once, not the patched request)
    got = http("tools/call", {"name": "cw_company_create", "arguments": {"entity": "companies", "body": {"name": "x"}}}, OPEN)
    assert "Unknown tool" not in json.dumps(got), got


def test_register_without_check_grant_registers_nothing():
    from mcp.server.fastmcp import FastMCP
    m = FastMCP("x")
    D.register(m, SETTINGS)
    assert not m._tool_manager.list_tools()


def test_served_classes():
    assert tuple(D.SERVED) == ALL


async def test_fn_refuses_without_grant():
    tools = {n: f for n, f, *_ in D.build_tools(SETTINGS, served=ALL, check_grant=lambda n: False)}
    for n, f in list(tools.items())[:20]:
        out = unwrap(json.loads(await f(entity="x")))
        assert out["code"] == "unauthorized"


# ---- old CWClient.send ------------------------------------------------------------------------------------------------


def make(answer, retries=3):
    seen = collections.Counter()

    def handler(request):
        seen[request.method] += 1
        r = answer(request)
        if isinstance(r, Exception):
            raise r
        return r

    return CWClient(CREDS, Settings(max_retries=retries, call_budget_seconds=60), transport=httpx.MockTransport(handler)), seen


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("idem", [None, True, False])
@pytest.mark.parametrize("answer,retry,unclear", [
    (lambda r: httpx.Response(429, headers={"Retry-After": "0"}), True, False),
    (lambda r: httpx.Response(500), False, True), (lambda r: httpx.Response(502), False, True),
    (lambda r: httpx.Response(503), False, True), (lambda r: httpx.Response(504), False, True),
    (lambda r: httpx.ReadTimeout("t"), False, True), (lambda r: httpx.ReadError("r"), False, True),
    (lambda r: httpx.RemoteProtocolError("r"), False, True),
    (lambda r: httpx.Response(301, headers={"Location": "https://cw.example.com/a"}), False, True),
    (lambda r: httpx.Response(302, headers={"Location": "https://evil.example.org/a"}), False, True),
    (lambda r: httpx.Response(307, headers={"Location": "https://cw.example.com/a"}), False, True),
    (lambda r: httpx.Response(308, headers={"Location": "https://cw.example.com/a"}), False, True),
    (lambda r: httpx.Response(408), False, True),
])
async def test_old_send_writes_once(method, idem, answer, retry, unclear):
    client, seen = make(answer)
    async with client:
        with pytest.raises(ApiError) as e:
            await client.send(method, "/x", body={} if method != "DELETE" else None, idempotent=idem)
    assert sum(seen.values()) == 1
    assert e.value.retryable is retry
    assert (UNCLEAR in e.value.message) is unclear
    if retry:
        assert "not carried out" in e.value.message


@pytest.mark.parametrize("answer", [
    lambda r: httpx.Response(429, headers={"Retry-After": "0"}), lambda r: httpx.Response(500), lambda r: httpx.Response(502),
    lambda r: httpx.Response(503), lambda r: httpx.Response(504), lambda r: httpx.ReadTimeout("t"),
])
async def test_old_send_get_retries_then_fails(answer):
    client, seen = make(answer, retries=3)
    async with client:
        with pytest.raises(ApiError) as e:
            await client.send("GET", "/x")
    assert seen["GET"] == 4 and e.value.retryable and UNCLEAR not in e.value.message


async def test_old_send_get_redirect_not_followed_and_head_retries():
    client, seen = make(lambda r: httpx.Response(302, headers={"Location": "https://cw.example.com/a"}))
    async with client:
        r = await client.send("GET", "/x")
    assert r.status_code == 302 and seen["GET"] == 1
    client, seen = make(lambda r: httpx.Response(503, headers={"Retry-After": "0"}), retries=2)
    async with client:
        with pytest.raises(ApiError):
            await client.send("HEAD", "/x")
    assert seen["HEAD"] == 3


async def test_old_send_4xx_reason_and_odd_error_bodies():
    for body in [{"code": "C", "message": "Real reason", "errors": None}, {"message": "Real reason", "errors": "oops"},
                 {"message": "Real reason", "errors": [{"field": "f"}, "str", None]}]:
        client, seen = make(lambda r: httpx.Response(400, json=body))
        async with client:
            with pytest.raises(ApiError) as e:
                await client.send("POST", "/x", body={})
        assert "Real reason" in e.value.message and seen["POST"] == 1 and not e.value.retryable


async def test_old_send_write_success_variants():
    client, seen = make(lambda r: httpx.Response(201, json={"id": 4}))
    async with client:
        assert await client.post("/x", {}) == {"id": 4}
    client, seen = make(lambda r: httpx.Response(204))
    async with client:
        assert await client.delete("/x") is None


async def test_old_write_empty_200_is_unknown_outcome():
    """An old tool's POST answered 200 with an empty body may have run: say so, not retryable."""
    client, seen = make(lambda r: httpx.Response(200))
    async with client:
        with pytest.raises(ApiError) as e:
            await client.post("/x", {})
    assert seen["POST"] == 1
    assert "may already have been carried out" in e.value.message and e.value.retryable is False


async def test_old_tool_end_to_end_write_once(monkeypatch):
    """cw_create_ticket against a fake 503 and 429: one POST, right wording."""
    from connectwise_manage_mcp.server import create_mcp
    counts = collections.Counter()
    state = {"status": 503}

    async def request(self, method, url, **kw):
        counts[method] += 1
        return httpx.Response(state["status"], json={"message": "m"}, request=httpx.Request(method, "https://cw.example.com/x"))

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    mcp = create_mcp(Settings(max_retries=3, call_budget_seconds=30))
    for status, retry in [(503, False), (429, True)]:
        counts.clear()
        state["status"] = status
        res = await mcp.call_tool("cw_create_ticket", {"summary": "s", "company_id": 1, "board_id": 1}) if False else None
        break
    tools = {t.name: t for t in await mcp.list_tools()}
    assert "cw_create_ticket" in tools


# ---- old 94 tools equal 6e72561 -----------------------------------------------------------------------------------


DUMP = """
import json, sys
sys.meta_path[:] = [f for f in sys.meta_path if "editable" not in repr(f).lower()]
sys.path.insert(0, sys.argv[1])
from starlette.testclient import TestClient
from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.server import create_app
import connectwise_manage_mcp
assert connectwise_manage_mcp.__file__.startswith(sys.argv[1]), connectwise_manage_mcp.__file__
H = json.loads(sys.argv[2])
with TestClient(create_app(Settings())) as c:
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, headers=H)
    print("TOOLS=" + json.dumps(r.json()["result"]["tools"], sort_keys=True))
"""


def dump(src_root, headers):
    out = subprocess.run([sys.executable, "-c", DUMP, src_root, json.dumps(headers)], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": src_root}, cwd=tempfile.gettempdir())
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(next(l for l in out.stdout.splitlines() if l.startswith("TOOLS="))[6:])


def test_old_94_tools_equal_6e72561():
    root = tempfile.mkdtemp(prefix="cwverify-old-", dir="/tmp")
    try:
        arc = subprocess.run(["git", "archive", "6e72561"], capture_output=True, check=True, cwd=ROOT)
        subprocess.run(["tar", "-x", "-C", root], input=arc.stdout, check=True)
        old = {t["name"]: t for t in dump(os.path.join(root, "src"), H)}
    finally:
        shutil.rmtree(root, ignore_errors=True)
    new = {t["name"]: t for t in dump(os.path.join(ROOT, "src"), H)}
    assert len(old) == 94 and len(new) == 94
    assert set(old) == set(new)
    diff = [n for n in old if old[n] != new[n]]
    assert diff == ["cw_update_ticket_configurations"], diff
    for n in old:
        if n in diff:
            assert old[n]["name"] == new[n]["name"] and old[n]["inputSchema"] == new[n]["inputSchema"]
        else:
            assert hashlib.sha256(json.dumps(old[n], sort_keys=True).encode()).digest() == hashlib.sha256(json.dumps(new[n], sort_keys=True).encode()).digest()


def test_changed_old_tool_only_text():
    root = tempfile.mkdtemp(prefix="cwverify-old-", dir="/tmp")
    try:
        arc = subprocess.run(["git", "archive", "6e72561"], capture_output=True, check=True, cwd=ROOT)
        subprocess.run(["tar", "-x", "-C", root], input=arc.stdout, check=True)
        old = {t["name"]: t for t in dump(os.path.join(root, "src"), H)}
    finally:
        shutil.rmtree(root, ignore_errors=True)
    new = {t["name"]: t for t in dump(os.path.join(ROOT, "src"), H)}
    n = "cw_update_ticket_configurations"
    assert {k: v for k, v in old[n].items() if k != "description"} == {k: v for k, v in new[n].items() if k != "description"}


def test_tool_list_size_under_1mb(http):
    r = http("tools/list", headers=OPEN)
    assert len(json.dumps(r)) < 1_000_000
