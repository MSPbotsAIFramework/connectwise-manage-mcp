"""Adapter over CWClient for the merged tools: reads go through CWClient (with its retries); a change is sent exactly once,
redirects are never followed, and an unclear outcome says so."""
import time
from typing import Any

import httpx

from ..api import NOT_SENT, ApiError, CWClient, _status_to_error
from ..config import Settings
from ..credentials import Credentials

UNCLEAR_TAIL = " The change may already have been carried out. Check in ConnectWise first; do not run it again before that."
NOT_DONE = "Not carried out: ConnectWise rate limit reached. Nothing was changed; wait a moment, then send it again."
NOT_DONE_READ = "Rate limited by ConnectWise. Wait a moment and retry."


class GenError(Exception):
    """code is one of the _json error codes."""

    def __init__(self, code: str, message: str, retryable: bool = False, status: int | None = None, unclear: bool = False):
        super().__init__(message)
        self.code, self.message, self.retryable, self.status, self.unclear = code, message, retryable, status, unclear


def unclear(why: str, status: int | None = None) -> GenError:
    return GenError("upstream_error", f"Result unknown: {why}.{UNCLEAR_TAIL}", False, status, True)


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def _error_detail(response: httpx.Response) -> str:
    """Error text from a ConnectWise error body; tolerates odd shapes (errors not a list, entries without text)."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    parts = []
    if body.get("code"):
        parts.append(str(body["code"]))
    if body.get("message"):
        parts.append(str(body["message"]))
    errors = body.get("errors")
    for err in errors[:5] if isinstance(errors, list) else []:
        if isinstance(err, dict):
            text = err.get("message") or err.get("code")
            if text and err.get("field"):
                text = f"{err['field']}: {text}"
            if text:
                parts.append(str(text))
    return "; ".join(parts)[:600]


def _refusal(response: httpx.Response, secrets: tuple[str, ...] = (), read: bool = False) -> GenError:
    status = response.status_code
    if status == 429:
        return GenError("rate_limited", NOT_DONE_READ if read else NOT_DONE, True, status)
    detail = _redact(_error_detail(response), secrets)
    err = _status_to_error(status, detail)
    return GenError(err.code, err.message, False, status)


class GeneratedClient:
    def __init__(self, creds: Credentials, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self._cw = CWClient(creds, settings, transport)
        self._secrets = tuple(sorted((creds.private_key, creds.public_key, creds.client_id), key=len, reverse=True))
        self._http = self._cw._http  # follow_redirects stays at the httpx default: off
        self._deadline = time.monotonic() + settings.call_budget_seconds
        self.bytes_seen = 0

    async def __aenter__(self) -> "GeneratedClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._cw.__aexit__(*exc)

    @property
    def request_count(self) -> int:
        return self._cw.request_count

    @property
    def request_ms(self) -> float:
        return self._cw.request_ms

    async def read(self, method: str, path: str, params: dict[str, Any] | None = None, json: Any = None) -> httpx.Response:
        """A read. GET is retried by CWClient; a POST that only reads is sent once and a failure is a plain error."""
        try:
            if method == "GET":
                response = await self._cw.send("GET", path, params=params)
                if response.status_code >= 300:
                    raise GenError("upstream_error", f"ConnectWise answered with a redirect ({response.status_code}); it is not followed.", False, response.status_code)
                return response
            return await self._once(method, path, params=params, json=json, read=True)
        except ApiError as exc:
            raise GenError(exc.code, _redact(exc.message, self._secrets), exc.retryable, exc.status) from exc

    async def write_once(
        self, method: str, path: str, *, json: Any = None, data: dict | None = None, files: dict | None = None
    ) -> Any:
        """Send a change once. Returns the decoded JSON answer, or {"ok": True} for 204."""
        response = await self._once(method, path, json=json, data=data, files=files, read=False)
        if response.status_code == 204:
            return {"ok": True}
        try:
            body = response.json() if response.content.strip() else None
        except ValueError:
            body = None
        if body is None or body == "":
            raise unclear(f"ConnectWise answered {response.status_code} without a record", response.status_code)
        return body

    async def _once(self, method, path, *, params=None, json=None, data=None, files=None, read: bool) -> httpx.Response:
        clean = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        self._cw.request_count += 1
        started = time.monotonic()
        try:
            response = await self._http.request(method, path, params=clean or None, json=json, data=data, files=files)
        except httpx.HTTPError as exc:
            self._cw.request_ms += (time.monotonic() - started) * 1000
            if isinstance(exc, NOT_SENT):
                raise GenError("upstream_error", "Could not reach ConnectWise. Nothing was sent.", False) from exc
            if read:
                raise GenError("upstream_error", "ConnectWise did not answer. Try again shortly.", True) from exc
            raise unclear("ConnectWise did not answer in time or the connection broke") from exc
        self._cw.request_ms += (time.monotonic() - started) * 1000
        status = response.status_code
        if status < 300:
            return response
        if read:
            if status == 429 or status >= 500:
                raise GenError("rate_limited" if status == 429 else "upstream_error", f"ConnectWise returned {status}. Try again shortly.", True, status)
            if status < 400:
                raise GenError("upstream_error", f"ConnectWise answered with a redirect ({status}); it is not followed.", False, status)
            raise _refusal(response, self._secrets, read=True)
        if status < 400 or status == 408 or status >= 500:
            raise unclear(f"ConnectWise returned {status}", status)
        raise _refusal(response, self._secrets)

    async def download(self, path: str, params: dict[str, Any] | None, cap: int) -> tuple[bytes, int | None, str]:
        """GET a file: (first `cap` bytes, total size or None if unknown, content type). Redirects are not followed.
        Reading stops once the cap is passed; if the size is not declared and the file is longer than the cap,
        the size returned is None and `bytes_seen` holds the lower bound."""
        self._cw.request_count += 1
        clean = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        started = time.monotonic()
        try:
            async with self._http.stream("GET", path, params=clean or None, headers={"Accept": "*/*"}) as response:
                status = response.status_code
                if status >= 300:
                    await response.aread()
                    if status < 400:
                        raise GenError("upstream_error", f"ConnectWise answered with a redirect ({status}); it is not followed.", False, status)
                    if status >= 500:
                        raise GenError("upstream_error", f"ConnectWise returned {status}. Try again shortly.", True, status)
                    raise _refusal(response, self._secrets, read=True)
                buf = bytearray()
                total = 0
                async for chunk in response.aiter_bytes():
                    if time.monotonic() > self._deadline:
                        raise GenError("upstream_error", "The file download took too long. Try again shortly.", True)
                    total += len(chunk)
                    if len(buf) < cap:
                        buf += chunk[: cap - len(buf)]
                    if total > cap:
                        break
                declared = response.headers.get("content-length")
                size: int | None = int(declared) if declared and declared.isdigit() else None
                if size is None and total <= cap:
                    size = total
                self.bytes_seen = total  # when the size is not declared and the file is longer than the cap: only a lower bound
                return bytes(buf), size, response.headers.get("content-type", "application/octet-stream").split(";")[0]
        except httpx.HTTPError as exc:
            raise GenError("upstream_error", "Could not read the file from ConnectWise. Try again shortly.", True) from exc
        finally:
            self._cw.request_ms += (time.monotonic() - started) * 1000
