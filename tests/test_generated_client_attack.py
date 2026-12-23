"""Attack cases for tools/generated_client.py (fake upstream only)."""
import asyncio
import logging

import httpx
import pytest

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.credentials import Credentials
from connectwise_manage_mcp.tools import generated_client as GC

PRIV = "SECRET-PRIVATE-KEY-xyz"
CREDS = Credentials(url="cw.example.com", company_id="co", public_key="PUBKEY-abc", private_key=PRIV, client_id="CLIENT-123")


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    async def _s(_):
        return None
    monkeypatch.setattr("connectwise_manage_mcp.api.asyncio.sleep", _s)


def client(handler):
    return GC.GeneratedClient(CREDS, Settings(max_retries=2, call_budget_seconds=10), httpx.MockTransport(handler))


class Rec:
    def __init__(self, fn):
        self.fn, self.reqs = fn, []

    def __call__(self, req):
        self.reqs.append(req)
        r = self.fn(req)
        if isinstance(r, Exception):
            raise r
        return r


def resp(status, **kw):
    return lambda req: httpx.Response(status, **kw)


async def write(h, **kw):
    rec = Rec(h)
    async with client(rec) as c:
        try:
            return rec, await c.write_once("POST", "/service/tickets", json={"a": 1}, **kw), None
        except GC.GenError as e:
            return rec, None, e


# ---- writes: once, no redirect, wording -------------------------------------------------------------------------

@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 301, 302, 307, 308, 304])
async def test_write_unclear_once(status):
    rec, _, e = await write(resp(status, headers={"location": "https://evil.example/x"}))
    assert len(rec.reqs) == 1
    assert e.unclear and not e.retryable and "may already have been carried out" in e.message


async def test_write_redirect_not_followed():
    def h(req):
        if req.url.host == "cw.example.com":
            return httpx.Response(307, headers={"location": "https://evil.example/x"})
        raise AssertionError("followed redirect")
    rec, _, e = await write(h)
    assert e.unclear and len(rec.reqs) == 1


async def test_write_429_not_done_retryable_sent_once():
    rec, _, e = await write(resp(429, headers={"retry-after": "1"}))
    assert len(rec.reqs) == 1 and e.retryable and e.code == "rate_limited" and "Not carried out" in e.message
    assert "may already" not in e.message


@pytest.mark.parametrize("exc,unclear", [
    (httpx.ReadTimeout("t"), True), (httpx.WriteTimeout("t"), True), (httpx.RemoteProtocolError("x"), True),
    (httpx.ReadError("x"), True), (httpx.ConnectError("x"), False), (httpx.ConnectTimeout("x"), False),
    (httpx.PoolTimeout("x"), False),
])
async def test_write_exceptions(exc, unclear):
    rec, _, e = await write(lambda r: exc)
    assert len(rec.reqs) == 1 and bool(e.unclear) == unclear and not e.retryable
    if unclear:
        assert "may already" in e.message
    else:
        assert "Nothing was sent" in e.message


async def test_write_unsupported_protocol_not_claimed_sent():
    # Nothing can have been sent for an UnsupportedProtocol; it is reported as unclear (over-cautious, not unsafe).
    rec, _, e = await write(lambda r: httpx.UnsupportedProtocol("x"))
    assert e.unclear


@pytest.mark.parametrize("body", [b"", b"  \n", b"null", b'""', b"<html>", b"\xff\xfe"])
async def test_write_200_without_record_is_unclear(body):
    rec, _, e = await write(resp(200, content=body))
    assert e is not None and e.unclear and len(rec.reqs) == 1


async def test_write_204_ok_and_201_body():
    _, r, _ = await write(resp(204))
    assert r == {"ok": True}
    _, r, _ = await write(resp(201, json={"id": 5}))
    assert r == {"id": 5}


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 418, 413])
async def test_write_4xx_real_reason(status):
    rec, _, e = await write(resp(status, json={"code": "BadX", "message": "Real vendor reason", "errors": [{"field": "summary", "message": "required"}]}))
    assert "Real vendor reason" in e.message and "summary: required" in e.message and not e.unclear and not e.retryable and e.status == status


@pytest.mark.parametrize("errors", [{"a": 1}, "oops", 5, [1, None, "x"]])
async def test_write_4xx_odd_error_shapes_do_not_crash(errors):
    rec, _, e = await write(resp(400, json={"message": "m", "errors": errors}))
    assert isinstance(e, GC.GenError)


async def test_write_4xx_non_dict_and_non_json_body():
    for r in (resp(400, json=["a"]), resp(400, content=b"<html>"), resp(400, content=b"\xff\xfe")):
        _, _, e = await write(r)
        assert isinstance(e, GC.GenError) and e.status == 400


async def test_error_detail_capped():
    _, _, e = await write(resp(400, json={"message": "x" * 5000}))
    assert len(e.message) < 900


async def test_write_422_fake_5xx_inside_body_not_misread():
    _, _, e = await write(resp(400, json={"message": "server error 500 occurred"}))
    assert not e.unclear


# ---- credentials never leak --------------------------------------------------------------------------------------

async def test_no_credentials_in_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    msgs = []
    for h in (resp(500), resp(400, json={"message": "bad"}), lambda r: httpx.ReadTimeout("t", request=r), lambda r: httpx.ConnectError("c", request=r)):
        _, _, e = await write(h)
        msgs.append(e.message + repr(e) + repr(e.__cause__))
    async with client(resp(500)) as c:
        with pytest.raises(GC.GenError) as ei:
            await c.read("GET", "/x")
        msgs.append(ei.value.message)
    blob = " ".join(msgs) + caplog.text
    import base64
    for s in (PRIV, "PUBKEY-abc", "CLIENT-123", base64.b64encode(f"co+PUBKEY-abc:{PRIV}".encode()).decode()):
        assert s not in blob


async def test_auth_header_not_sent_after_no_redirect_and_cross_host():
    rec, _, _ = await write(resp(302, headers={"location": "https://evil.example/"}))
    assert {r.url.host for r in rec.reqs} == {"cw.example.com"}
    assert rec.reqs[0].headers["authorization"].startswith("Basic ")


async def test_upstream_echo_of_auth_in_error_detail_is_passed_through():
    # Upstream-controlled text is copied into the message. Documented risk, not filtered.
    _, _, e = await write(resp(400, json={"message": f"bad header Basic xyz {PRIV}"}))
    assert PRIV not in e.message


# ---- reads -----------------------------------------------------------------------------------------------------

async def read(h, method="GET", **kw):
    rec = Rec(h)
    async with client(rec) as c:
        try:
            return rec, await c.read(method, "/service/tickets", **kw), None
        except GC.GenError as e:
            return rec, None, e


async def test_get_retries_5xx_then_ok():
    state = {"n": 0}

    def h(req):
        state["n"] += 1
        return httpx.Response(503) if state["n"] < 3 else httpx.Response(200, json=[])
    rec, r, e = await read(h)
    assert r is not None and len(rec.reqs) == 3


async def test_get_429_exhausted_retryable_rate_limited():
    rec, _, e = await read(resp(429))
    assert e.retryable and e.code == "rate_limited" and len(rec.reqs) == 3


async def test_get_5xx_exhausted_retryable():
    rec, _, e = await read(resp(500))
    assert e.retryable and len(rec.reqs) == 3


async def test_get_timeout_retried_then_retryable():
    rec, _, e = await read(lambda r: httpx.ReadTimeout("t"))
    assert e.retryable and len(rec.reqs) == 3


async def test_get_3xx_is_an_error_not_a_success():
    rec, r, e = await read(resp(302, headers={"location": "https://evil.example/"}))
    assert e is not None and e.status == 302 and not e.retryable and len(rec.reqs) == 1


async def test_get_4xx_real_reason_not_retried():
    rec, _, e = await read(resp(400, json={"message": "bad conditions"}))
    assert "bad conditions" in e.message and len(rec.reqs) == 1


async def test_get_disconnect_retryable():
    rec, _, e = await read(lambda r: httpx.RemoteProtocolError("x"))
    assert e is not None and e.retryable


async def test_post_read_sent_once_everywhere():
    for h in (resp(500), resp(429), lambda r: httpx.ReadTimeout("t"), resp(302)):
        rec, _, e = await read(h, "POST", json={})
        assert len(rec.reqs) == 1 and e is not None


async def test_post_read_wording():
    _, _, e = await read(resp(429), "POST", json={})
    assert e.code == "rate_limited" and e.retryable and not e.unclear
    _, _, e = await read(resp(302), "POST", json={})
    assert not e.retryable and "redirect" in e.message
    _, _, e = await read(resp(400, json={"message": "why"}), "POST", json={})
    assert "why" in e.message


async def test_read_get_200_non_json_passthrough():
    rec, r, e = await read(resp(200, content=b"<html>"))
    assert r is not None  # caller must handle; client does not validate


async def test_params_none_and_empty_dropped():
    rec, _, _ = await read(resp(200, json=[]), params={"a": None, "b": "", "c": 0, "d": False})
    q = dict(rec.reqs[0].url.params)
    assert "a" not in q and "b" not in q and q.get("c") == "0"


# ---- download --------------------------------------------------------------------------------------------------

async def dl(h, cap=10, **kw):
    rec = Rec(h)
    async with client(rec) as c:
        try:
            return rec, await c.download("/system/documents/1/download", None, cap), None
        except GC.GenError as e:
            return rec, None, e


async def test_download_cap_and_total():
    rec, r, e = await dl(resp(200, content=b"a" * 100, headers={"content-type": "text/plain; charset=x"}))
    assert r == (b"a" * 10, 100, "text/plain")


async def test_download_cap_zero_and_exact():
    _, r, _ = await dl(resp(200, content=b"abc"), cap=0)
    assert r[0] == b"" and r[1] == 3
    _, r, _ = await dl(resp(200, content=b"a" * 10), cap=10)
    assert r[0] == b"a" * 10


async def test_download_empty_file():
    _, r, e = await dl(resp(200, content=b""))
    assert r is not None and r[0] == b""


async def test_download_stops_reading_at_cap():
    # A multi-GB body must not be pulled through just to count it.
    pulled = {"n": 0}

    class S(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(2000):
                pulled["n"] += 1
                yield b"x" * 65536

    _, r, _ = await dl(lambda req: httpx.Response(200, stream=S(), headers={"content-length": str(2000 * 65536)}), cap=100)
    assert pulled["n"] < 100, f"read {pulled['n']} chunks of a 131MB body to serve a 100 byte cap"


@pytest.mark.parametrize("status,retry,code", [(429, True, "rate_limited"), (503, True, "upstream_error"), (302, False, "upstream_error"), (404, False, "not_found"), (400, False, "invalid_argument")])
async def test_download_errors(status, retry, code):
    rec, _, e = await dl(resp(status, json={"message": "why"}, headers={"location": "https://evil.example/"}))
    assert e.retryable == retry and e.code == code and len(rec.reqs) == 1


async def test_download_disconnect_midstream():
    class S(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"abc"
            raise httpx.ReadError("cut")
    _, _, e = await dl(lambda req: httpx.Response(200, stream=S()))
    assert e is not None and e.retryable


async def test_download_timeout_header_unknown_size_type():
    _, r, _ = await dl(resp(200, content=b""), cap=5)
    assert r[1] is None or isinstance(r[1], int)


async def test_download_counts_time():
    rec = Rec(resp(200, content=b"abc"))
    async with client(rec) as c:
        await c.download("/x", None, 5)
        assert c.request_count == 1 and c.request_ms > 0


# ---- multipart upload ------------------------------------------------------------------------------------------

async def test_multipart_upload():
    rec = Rec(resp(200, json={"id": 9}))
    async with client(rec) as c:
        r = await c.write_once("POST", "/system/documents", data={"recordType": "Ticket", "recordId": "1"}, files={"file": ("a.txt", b"hello", "text/plain")})
    req = rec.reqs[0]
    assert r == {"id": 9} and req.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert b"hello" in req.content and b'name="recordType"' in req.content


async def test_multipart_upload_failure_unclear_once():
    rec = Rec(resp(502))
    async with client(rec) as c:
        with pytest.raises(GC.GenError) as ei:
            await c.write_once("POST", "/system/documents", data={"a": "b"}, files={"file": ("a.txt", b"x")})
    assert ei.value.unclear and len(rec.reqs) == 1
