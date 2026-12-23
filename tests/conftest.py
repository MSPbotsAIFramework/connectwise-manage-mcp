# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
import json

import pytest

from connectwise_manage_mcp import credentials
from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.server import create_mcp

SITE = "cw.example.com"
BASE = "https://cw.example.com/v4_6_release/apis/3.0"


@pytest.fixture
def settings() -> Settings:
    # Keep retries fast in tests.
    return Settings(max_retries=2, call_budget_seconds=10)


@pytest.fixture
def mcp(settings):
    return create_mcp(settings)


@pytest.fixture
def creds():
    token = credentials._current.set(
        credentials.Credentials(
            url=SITE,
            company_id="examplecompany",
            public_key="YOUR_PUBLIC_KEY",
            private_key="YOUR_PRIVATE_KEY",
            client_id="YOUR_CLIENT_ID",
        )
    )
    yield
    credentials._current.reset(token)


@pytest.fixture
def call(mcp):
    async def _call(tool: str, /, **args):
        result = await mcp.call_tool(tool, args)
        blocks = result[0] if isinstance(result, tuple) else result
        return json.loads(blocks[0].text)

    return _call


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    # Retries still happen, without waiting.
    async def _sleep(_seconds):
        return None

    monkeypatch.setattr("connectwise_manage_mcp.api.asyncio.sleep", _sleep)


@pytest.fixture
def gate():
    """What a request sees through the low-level handlers (where the explicit-tools gate sits), with or without the header."""
    from types import SimpleNamespace

    from mcp import types
    from mcp.server.lowlevel.server import request_ctx

    from connectwise_manage_mcp.tools import explicit

    class Gate:
        @staticmethod
        def _ctx(opened):
            headers = {explicit.HEADER: "1"} if opened else {}
            return request_ctx.set(SimpleNamespace(request=SimpleNamespace(headers=headers)))

        async def listed(self, mcp, opened=False):
            tok = self._ctx(opened)
            try:
                req = types.ListToolsRequest(method="tools/list")
                res = await mcp._mcp_server.request_handlers[types.ListToolsRequest](req)
                return {t.name: t for t in res.root.tools}
            finally:
                request_ctx.reset(tok)

        async def called(self, mcp, name, args, opened=False):
            tok = self._ctx(opened)
            try:
                req = types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=name, arguments=args))
                res = await mcp._mcp_server.request_handlers[types.CallToolRequest](req)
                return res.root
            finally:
                request_ctx.reset(tok)

    return Gate()
