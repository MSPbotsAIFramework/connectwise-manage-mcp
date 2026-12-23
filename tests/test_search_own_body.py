import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

CASES = [
    ("cw_system_search", "bundles/count", None, {"requests": [{"a": 1}]}),
    ("cw_system_search", "info/links/resolveurl", 5, {"referenceId": 3}),
    ("cw_procurement_search", "invoicegrouping/count", None, {"name": "g", "customerDescription": "d"}),
]


@pytest.mark.parametrize("tool,entity,id_,body", CASES)
async def test_search_rows_with_their_own_body_are_sent(creds, tool, entity, id_, body):
    seen = []

    def up(req):
        seen.append(req)
        return httpx.Response(200, json={"count": 1})

    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, transport=httpx.MockTransport(up))
    args = {"entity": entity, "body": body, **({"id": id_} if id_ else {})}
    out = await mcp.call_tool(tool, args)
    text = (out[0] if isinstance(out, tuple) else out)[0].text
    assert "error" not in json.loads(text), text
    assert len(seen) == 1 and json.loads(seen[0].content) == body


async def test_own_body_still_refuses_secrets(creds):
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    out = await mcp.call_tool("cw_system_search", {"entity": "bundles/count", "body": {"requests": [], "password": "x"}})
    text = (out[0] if isinstance(out, tuple) else out)[0].text
    assert "error" in json.loads(text)
