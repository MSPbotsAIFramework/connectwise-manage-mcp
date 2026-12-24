# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""New (generated/explicit) tools: a write goes out once. Old tools keep the 6e72561 behaviour (429 is retried)."""

import collections

import httpx
import pytest

from connectwise_manage_mcp import credentials
from connectwise_manage_mcp.api import ApiError, CWClient
from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools.generated_client import GenError, GeneratedClient

CREDS = credentials.Credentials(
    url="cw.example.com", company_id="c", public_key="pub", private_key="priv", client_id="cid"
)
WRITES = ["POST", "PUT", "PATCH", "DELETE"]


def make(answer, cls=GeneratedClient):
    seen: collections.Counter = collections.Counter()

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.method] += 1
        result = answer(request)
        if isinstance(result, Exception):
            raise result
        return result

    return cls(CREDS, Settings(max_retries=3, call_budget_seconds=30), transport=httpx.MockTransport(handler)), seen


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr("connectwise_manage_mcp.api.asyncio.sleep", no_sleep)


@pytest.mark.parametrize("method", WRITES)
@pytest.mark.parametrize("status", [500, 503, 302, 307, 408])
async def test_new_write_5xx_3xx_sent_once_and_unknown(method, status):
    client, seen = make(lambda r: httpx.Response(status, headers={"Location": "https://cw.example.com/o"}))
    async with client:
        with pytest.raises(GenError) as e:
            await client.write_once(method, "/x", json={})
    assert sum(seen.values()) == 1
    assert e.value.unclear and not e.value.retryable
    assert "may already have been carried out" in e.value.message


@pytest.mark.parametrize("method", WRITES)
@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.ReadError("gone")])
async def test_new_write_timeout_or_disconnect_sent_once_and_unknown(method, exc):
    client, seen = make(lambda r: exc)
    async with client:
        with pytest.raises(GenError) as e:
            await client.write_once(method, "/x", json={})
    assert seen[method] == 1 and e.value.unclear and not e.value.retryable


@pytest.mark.parametrize("method", WRITES)
async def test_new_write_429_sent_once_not_executed_retryable(method):
    client, seen = make(lambda r: httpx.Response(429, headers={"Retry-After": "0"}))
    async with client:
        with pytest.raises(GenError) as e:
            await client.write_once(method, "/x", json={})
    assert seen[method] == 1
    assert e.value.retryable and e.value.status == 429 and not e.value.unclear
    assert "Not carried out" in e.value.message


async def test_old_client_429_is_retried_new_write_is_not():
    answers = iter([httpx.Response(429, headers={"Retry-After": "0"}), httpx.Response(201, json={"id": 1})])
    old, old_seen = make(lambda r: next(answers), cls=CWClient)
    async with old:
        assert await old.post("/x", {"a": 1}) == {"id": 1}
    assert old_seen["POST"] == 2
    new, new_seen = make(lambda r: httpx.Response(429, headers={"Retry-After": "0"}))
    async with new:
        with pytest.raises(GenError):
            await new.write_once("POST", "/x", json={"a": 1})
    assert new_seen["POST"] == 1


@pytest.mark.parametrize("status", [400, 404, 409, 422])
async def test_new_write_other_4xx_gives_vendor_reason(status):
    client, seen = make(lambda r: httpx.Response(status, json={"code": "Bad", "message": "Field foo is required"}))
    async with client:
        with pytest.raises(GenError) as e:
            await client.write_once("POST", "/x", json={})
    assert seen["POST"] == 1 and "Field foo is required" in e.value.message and not e.value.retryable


async def test_new_write_odd_error_body_does_not_crash():
    client, _ = make(lambda r: httpx.Response(400, json={"errors": "boom"}))
    async with client:
        with pytest.raises(GenError) as e:
            await client.write_once("POST", "/x", json={})
    assert e.value.code and not e.value.unclear


async def test_new_write_success_returns():
    client, seen = make(lambda r: httpx.Response(201, json={"id": 1}))
    async with client:
        assert await client.write_once("POST", "/x", json={"a": 1}) == {"id": 1}
    assert seen["POST"] == 1


async def test_new_write_204_is_ok():
    client, _ = make(lambda r: httpx.Response(204))
    async with client:
        assert await client.write_once("DELETE", "/x") == {"ok": True}


@pytest.mark.parametrize("content", [b"", b"null", b"  ", b"not json"])
@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
async def test_new_write_empty_or_non_json_200_is_unknown(method, content):
    client, _ = make(lambda r: httpx.Response(200, content=content))
    async with client:
        with pytest.raises(GenError) as e:
            await client.write_once(method, "/x", json={})
    assert e.value.unclear and not e.value.retryable


@pytest.mark.parametrize("status", [429, 503])
async def test_new_get_still_retries(status):
    answers = iter([httpx.Response(status, headers={"Retry-After": "0"}), httpx.Response(200, json=[{"id": 1}])])
    client, seen = make(lambda r: next(answers))
    async with client:
        r = await client.read("GET", "/x")
    assert r.json() == [{"id": 1}] and seen["GET"] == 2
