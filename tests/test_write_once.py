# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""Writes through CWClient.send go out once; reads keep retrying."""

import collections

import httpx
import pytest

from connectwise_manage_mcp import credentials
from connectwise_manage_mcp.api import ApiError, CWClient
from connectwise_manage_mcp.config import Settings

CREDS = credentials.Credentials(
    url="cw.example.com", company_id="c", public_key="pub", private_key="priv", client_id="cid"
)
WRITES = ["POST", "PUT", "PATCH", "DELETE"]


def make(answer):
    seen: collections.Counter = collections.Counter()

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.method] += 1
        result = answer(request)
        if isinstance(result, Exception):
            raise result
        return result

    client = CWClient(CREDS, Settings(max_retries=3, call_budget_seconds=30), transport=httpx.MockTransport(handler))
    return client, seen


@pytest.mark.parametrize("method", WRITES)
@pytest.mark.parametrize("flag", [None, True])
async def test_5xx_is_sent_once_and_unknown(method, flag):
    client, seen = make(lambda r: httpx.Response(503))
    async with client:
        with pytest.raises(ApiError) as e:
            await client.send(method, "/x", body={}, idempotent=flag)
    assert seen[method] == 1
    assert not e.value.retryable
    assert "may already have been carried out" in e.value.message


@pytest.mark.parametrize("method", WRITES)
async def test_timeout_is_sent_once_and_unknown(method):
    client, seen = make(lambda r: httpx.ReadTimeout("t"))
    async with client:
        with pytest.raises(ApiError) as e:
            await client.send(method, "/x", body={}, idempotent=True)
    assert seen[method] == 1
    assert not e.value.retryable
    assert "may already have been carried out" in e.value.message


async def test_disconnect_after_send_is_unknown():
    client, seen = make(lambda r: httpx.ReadError("gone"))
    async with client:
        with pytest.raises(ApiError) as e:
            await client.send("POST", "/x", body={})
    assert seen["POST"] == 1 and not e.value.retryable
    assert "may already have been carried out" in e.value.message


@pytest.mark.parametrize("method", WRITES)
async def test_429_is_sent_once_not_executed_and_retryable(method):
    client, seen = make(lambda r: httpx.Response(429, headers={"Retry-After": "0"}))
    async with client:
        with pytest.raises(ApiError) as e:
            await client.send(method, "/x", body={})
    assert seen[method] == 1
    assert e.value.retryable and e.value.status == 429
    assert "not carried out" in e.value.message


@pytest.mark.parametrize("method", WRITES)
async def test_redirect_not_followed_and_unknown(method):
    client, seen = make(lambda r: httpx.Response(307, headers={"Location": "https://cw.example.com/other"}))
    async with client:
        with pytest.raises(ApiError) as e:
            await client.send(method, "/x", body={})
    assert sum(seen.values()) == 1
    assert not e.value.retryable
    assert "may already have been carried out" in e.value.message


@pytest.mark.parametrize("status", [400, 404, 409, 422])
async def test_other_4xx_gives_vendor_reason(status):
    client, seen = make(lambda r: httpx.Response(status, json={"code": "Bad", "message": "Field foo is required"}))
    async with client:
        with pytest.raises(ApiError) as e:
            await client.send("POST", "/x", body={})
    assert seen["POST"] == 1
    assert "Field foo is required" in e.value.message
    assert not e.value.retryable


async def test_write_success_returns():
    client, seen = make(lambda r: httpx.Response(201, json={"id": 1}))
    async with client:
        assert await client.post("/x", {"a": 1}) == {"id": 1}
    assert seen["POST"] == 1


@pytest.mark.parametrize("status", [429, 503])
async def test_get_still_retries(status):
    answers = iter([httpx.Response(status, headers={"Retry-After": "0"}), httpx.Response(200, json=[{"id": 1}])])
    client, seen = make(lambda r: next(answers))
    async with client:
        assert await client.get("/x") == [{"id": 1}]
    assert seen["GET"] == 2


async def test_get_timeout_retries(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr("connectwise_manage_mcp.api.asyncio.sleep", no_sleep)
    answers = iter([httpx.ReadTimeout("t"), httpx.Response(200, json=[])])
    client, seen = make(lambda r: next(answers))
    async with client:
        assert await client.get("/x") == []
    assert seen["GET"] == 2


@pytest.mark.parametrize("content,status", [(b"", 200), (b"null", 200), (b"", 204), (b"  ", 200)])
async def test_empty_answer_to_a_post_or_patch_is_unknown_not_success(content, status):
    import httpx
    from connectwise_manage_mcp.api import ApiError, CWClient  # noqa: F401
    import connectwise_manage_mcp.api as api
    for method in ("POST", "PATCH", "PUT"):
        class R:
            status_code = status
        c = object.__new__(api.CWClient)
        async def fake_send(*a, **k):
            return httpx.Response(status, content=content)
        c.send = fake_send
        with pytest.raises(api.ApiError) as e:
            await api.CWClient.request(c, method, "/x", body={})
        assert "may already have been carried out" in e.value.message and e.value.retryable is False


@pytest.mark.parametrize("content,status,ok", [(b"", 200, False), (b"null", 200, False), (b"", 204, True)])
async def test_old_delete_empty_200_is_unknown_204_is_success(content, status, ok):
    import httpx
    import connectwise_manage_mcp.api as api

    c = object.__new__(api.CWClient)

    async def fake_send(*a, **k):
        return httpx.Response(status, content=content)

    c.send = fake_send
    if ok:
        assert await api.CWClient.request(c, "DELETE", "/x") is None
    else:
        with pytest.raises(api.ApiError) as e:
            await api.CWClient.request(c, "DELETE", "/x")
        assert "may already have been carried out" in e.value.message and e.value.retryable is False
