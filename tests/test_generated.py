"""Offline tests for the spec-generated tools: one parametrized case per row of generated_ops (none until a module file exists).

A fake client records what the tool sends, so no network and no credentials are involved.
"""

import json
from types import SimpleNamespace

import pytest
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import request_ctx

from connectwise_manage_mcp.tools import explicit
from connectwise_manage_mcp.tools import generated as G
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
SAMPLE = {"integer": 7, "number": 1.5, "boolean": True, "string": "x"}


class FakeClient:
    def __init__(self, reply=None):
        self.calls, self.reply = [], {"id": 1} if reply is None else reply

    async def request(self, method, path, **kw):
        self.calls.append((method, path, kw))
        return self.reply


def _row(name, cls, method="GET", path="/x/items/{id}"):
    return {
        "name": name, "method": method, "path": path, "cls": cls, "summary": "Row", "oid": name,
        "params": [{"py": "id", "wire": "id", "loc": "path", "req": True, "type": "integer", "item": None, "enum": None,
                    "csv": False, "desc": ""}],
        "body": None,
    }


def _mcp(client, rows, served=G.SERVED, grant=lambda _n: True):
    mcp = FastMCP("t")
    saved = G.OPS[:]
    G.OPS[:] = rows
    try:
        G.register(mcp, lambda: client, check_grant=grant, served=served)
    finally:
        G.OPS[:] = saved
    return mcp


def _arg(p):
    if p.get("enum"):
        return p["enum"][0]
    if p["type"] == "array":
        return [SAMPLE.get(p["item"], "x")] if p["item"] != "object" else [{"a": 1}]
    if p["type"] == "object":
        return {"a": 1}
    return SAMPLE[p["type"]]


async def _call(mcp, name, args):
    _, out = await mcp.call_tool(name, args)
    return out["result"] if isinstance(out, dict) and "result" in out else out


def test_package_tables_are_consistent():
    names = [o["name"] for o in GO.OPS]
    assert len(names) == len(set(names))
    assert all(o["cls"] in ALL for o in GO.OPS)
    assert all(len(n) <= 64 for n in names)


def test_empty_tables_register_nothing():
    mcp = FastMCP("t")
    saved = G.OPS[:]
    G.OPS[:] = []
    try:
        G.register(mcp, lambda: None, check_grant=lambda _n: True)
    finally:
        G.OPS[:] = saved
    assert mcp._tool_manager.list_tools() == []


def test_all_four_classes_register_and_all_are_gated():
    rows = [_row("cw_r", "read"), _row("cw_rr", "restricted_read"), _row("cw_w", "write", "PATCH"), _row("cw_d", "high_risk", "DELETE")]
    mcp = _mcp(FakeClient(), rows)
    tools = mcp._tool_manager.list_tools()
    assert [t.name for t in tools] == ["cw_r", "cw_rr", "cw_w", "cw_d"]
    assert all(t.meta["requiresExplicitGrant"] is True for t in tools)


def test_not_registered_without_a_grant_check():
    mcp = FastMCP("t")
    saved = G.OPS[:]
    G.OPS[:] = [_row("cw_r", "read")]
    try:
        G.register(mcp, lambda: FakeClient())
    finally:
        G.OPS[:] = saved
    assert mcp._tool_manager.list_tools() == []


async def test_listed_and_run_only_with_the_header():
    mcp = _mcp(FakeClient(), [_row("cw_r", "read")])
    handler = mcp._mcp_server.request_handlers[types.ListToolsRequest]
    req = types.ListToolsRequest(method="tools/list")
    assert (await handler(req)).root.tools == []
    token = request_ctx.set(SimpleNamespace(request=SimpleNamespace(headers={explicit.HEADER: "1"})))
    try:
        listed = (await handler(req)).root.tools
        assert [t.name for t in listed] == ["cw_r"] and listed[0].meta[explicit.MARK] is True
    finally:
        request_ctx.reset(token)
    call = mcp._mcp_server.request_handlers[types.CallToolRequest]
    res = await call(types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name="cw_r", arguments={"id": 1})))
    assert res.root.isError and "Unknown tool" in res.root.content[0].text


async def test_withheld_keys_are_dropped_from_answers(monkeypatch):
    monkeypatch.setattr(G, "DROP_PATTERN", __import__("re").compile(GO.DROP_PATTERN, 2))
    monkeypatch.setattr(G, "DROP_FIELDS", frozenset(k.lower() for k in GO.DROP_FIELDS))
    reply = {"id": 3, "summary": "s", "hourlyRate": 90, "unitCost": 4, "password": "p", "customFields": [{"id": 1}]}
    mcp = _mcp(FakeClient(reply), [_row("cw_r", "read")])
    out = json.loads(await _call(mcp, "cw_r", {"id": 3}))
    assert out == {"id": 3, "summary": "s"}


@pytest.mark.parametrize("op", GO.OPS, ids=lambda o: o["name"])
async def test_each_row_sends_what_it_says(op):
    client = FakeClient()
    mcp = _mcp(client, [op], served=ALL)
    args = {p["py"]: _arg(p) for p in op["params"]}
    if op["body"]:
        args["body"] = [{"op": "replace", "path": "a", "value": 1}] if op["body"]["kind"] == "json" else {"a": "b"}
    if op["cls"] in ("write", "high_risk"):
        args["confirm"] = True
    await _call(mcp, op["name"], args)
    method, path, kw = client.calls[-1]
    want = op["path"]
    for p in op["params"]:
        if p["loc"] == "path":
            want = want.replace("{" + p["wire"] + "}", str(args[p["py"]]))
    assert (method, path) == (op["method"], want)
    assert set(kw.get("params") or {}) == {p["wire"] for p in op["params"] if p["loc"] == "query"}
