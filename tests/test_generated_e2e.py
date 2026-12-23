"""End to end over HTTP (in-process ASGI, fake ConnectWise): the gated generated tools next to the old ones."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

import httpx
import pytest
from starlette.testclient import TestClient

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.server import create_app
from connectwise_manage_mcp.tools import explicit
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

# HEAD is the baseline of the tools in use. 6e72561 is the older commit named in the task: the write-once
# commits on top of it changed only the text of the tools listed in CHANGED_SINCE_6E72561.
BASELINES = ("HEAD", "6e72561")
CHANGED_SINCE_6E72561 = {"cw_update_ticket_configurations"}
OLD_TOOLS = 94
OPEN = {explicit.HEADER: "1"}
CW = {
    "X-CW-Url": "cw.example.com",
    "X-CW-Company-Id": "examplecompany",
    "X-CW-Public-Key": "pub",
    "X-CW-Private-Key": "priv",
    "X-CW-Client-Id": "cid",
}
DUMP = """
import json, sys
sys.meta_path[:] = [f for f in sys.meta_path if "editable" not in repr(f).lower()]
sys.path.insert(0, sys.argv[1])
import httpx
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

pytestmark = pytest.mark.skipif(not GO.OPS, reason="no generated rows")
SIZES: dict = {}


def digest(tool: dict) -> str:
    return hashlib.sha256(json.dumps(tool, sort_keys=True).encode()).hexdigest()


def dump_old(commit):
    root = tempfile.mkdtemp(prefix="cw-old-")
    archive = subprocess.run(["git", "archive", commit], capture_output=True, check=True, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    subprocess.run(["tar", "-x", "-C", root], input=archive.stdout, check=True)
    src = os.path.join(root, "src")
    env = {**os.environ, "PYTHONPATH": src}
    headers = json.dumps({"Accept": "application/json, text/event-stream", **CW})
    out = subprocess.run([sys.executable, "-c", DUMP, src, headers], capture_output=True, text=True, env=env, cwd=root)
    shutil.rmtree(root, ignore_errors=True)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(next(l for l in out.stdout.splitlines() if l.startswith("TOOLS="))[6:])


@pytest.fixture
def rpc(monkeypatch):
    sent = []
    state = {"status": 200, "body": [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}], "headers": {}}

    async def request(self, method, url, **kw):
        sent.append((method, str(url), kw.get("params")))
        req = httpx.Request(method, "https://cw.example.com" + str(url) if str(url).startswith("/") else str(url))
        return httpx.Response(state["status"], json=state["body"], headers=state["headers"], request=req)

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    with TestClient(create_app(Settings(max_retries=1, call_budget_seconds=10))) as client:

        def call(method, params=None, headers=None, raw=False):
            r = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers={"Accept": "application/json, text/event-stream", **CW, **(headers or {})},
            )
            assert r.status_code == 200, r.text
            return r if raw else r.json()["result"]

        call.sent, call.state = sent, state
        yield call


@pytest.fixture(scope="module", params=BASELINES)
def old_tools(request):
    return request.param, dump_old(request.param)


def by_name(tools):
    return {t["name"]: t for t in tools}


def test_default_list_is_the_old_94_tools_byte_identical(rpc, old_tools):
    commit, old_list = old_tools
    now = rpc("tools/list")["tools"]
    assert len(old_list) == OLD_TOOLS and len(now) == OLD_TOOLS
    old, new = by_name(old_list), by_name(now)
    assert set(old) == set(new)
    changed = {n for n in old if digest(old[n]) != digest(new[n])}
    assert changed == (set() if commit == "HEAD" else CHANGED_SINCE_6E72561), changed


def test_header_adds_only_gated_plain_reads(rpc):
    base = by_name(rpc("tools/list")["tools"])
    r = rpc("tools/list", headers=OPEN, raw=True)
    opened = by_name(r.json()["result"]["tools"])
    new = set(opened) - set(base)
    assert new and {n: opened[n] for n in base} == base
    served = {name for name in D.Table(GO.OPS, GO.FIELDS, D.SERVED).tools}
    assert new == served
    kinds = {name: {row["kind"] for row in rows} for name, rows in D.Table(GO.OPS, GO.FIELDS, D.SERVED).tools.items()}
    assert all(k <= {"list", "get", "count", "search", "download"} for k in kinds.values())
    for n in new:
        t = opened[n]
        assert t["_meta"][explicit.MARK] is True, n
        assert t["description"].endswith("[not yet tested with a live account]"), n
        assert "generated" in t["_meta"].get("tags", []), n
        assert t["annotations"]["readOnlyHint"] is True, n
    size = len(r.content)
    SIZES["http_body_bytes"] = size
    SIZES["tools_json_bytes"] = len(json.dumps(opened and list(opened.values())))
    SIZES["new_tools"] = len(new)
    print(f"\nSIZE tools/list with header: {SIZES['tools_json_bytes']} bytes tools JSON, {size} bytes HTTP body, {len(new)} new tools")
    assert size < 1_000_000


def first_list_tool():
    t = D.Table(GO.OPS, GO.FIELDS, D.SERVED)
    for name, rows in sorted(t.tools.items()):
        if rows[0]["kind"] == "list":
            return name, t.entities(name)[0]
    raise AssertionError("no list tool")


def test_call_without_header_equals_a_missing_tool(rpc):
    name, entity = first_list_tool()
    gated = rpc("tools/call", {"name": name, "arguments": {"entity": entity}})
    missing = rpc("tools/call", {"name": "cw_no_such_tool", "arguments": {"entity": entity}})
    assert gated["isError"] and missing["isError"]
    assert gated["content"][0]["text"] == f"Unknown tool: {name}"
    assert missing["content"][0]["text"].replace("cw_no_such_tool", name) == gated["content"][0]["text"]
    assert not rpc.sent
    for hdr in ({explicit.HEADER: "0"}, {explicit.HEADER: "true"}, {explicit.HEADER: ""}):
        r = rpc("tools/call", {"name": name, "arguments": {"entity": entity}}, hdr)
        assert r["isError"] and "Unknown tool" in r["content"][0]["text"]
    assert not rpc.sent


def test_list_end_to_end_with_paging_fields(rpc):
    name, entity = first_list_tool()
    rpc.state["headers"] = {"Link": '<https://cw.example.com/v4_6_release/apis/3.0/x?page=2>; rel="next"'}
    r = rpc("tools/call", {"name": name, "arguments": {"entity": entity, "pageSize": 2}}, OPEN)
    assert not r.get("isError"), r
    out = json.loads(r["content"][0]["text"])
    assert out["count"] == 2 and [i["id"] for i in out["items"]] == [1, 2]
    assert out["page"] == 1 and out["page_size"] == 2 and out["has_more"] is True
    assert "page=2" in out["next"]
    assert len(rpc.sent) == 1 and rpc.sent[0][0] == "GET"
    assert rpc.sent[0][2]["pageSize"] == 2


def test_last_page_has_no_more(rpc):
    name, entity = first_list_tool()
    out = json.loads(rpc("tools/call", {"name": name, "arguments": {"entity": entity, "pageSize": 5}}, OPEN)["content"][0]["text"])
    assert out["has_more"] is False and "next" not in out


def test_describe_mode_lists_entities_and_one_entity(rpc):
    name, entity = first_list_tool()
    r = rpc("tools/call", {"name": name, "arguments": {"describe": True}}, OPEN)
    assert not r.get("isError"), r
    out = json.loads(r["content"][0]["text"])
    assert entity in out["entities"] and len(out["entities"]) > 5
    one = json.loads(rpc("tools/call", {"name": name, "arguments": {"describe": True, "entity": entity}}, OPEN)["content"][0]["text"])
    assert "method" in one or "variants" in one
    assert not rpc.sent


def test_describe_without_header_is_unknown(rpc):
    name, _ = first_list_tool()
    r = rpc("tools/call", {"name": name, "arguments": {"describe": True}})
    assert r["isError"] and "Unknown tool" in r["content"][0]["text"]
