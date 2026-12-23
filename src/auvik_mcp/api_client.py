# Copyright 2026 MSPbots.ai
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Async client for the Auvik REST API (JSON:API, HTTP Basic auth)."""

import asyncio
import base64
import logging
import time
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

from ._json import error_envelope
from .config import DEFAULT_REGION, api_base_url

logger = logging.getLogger("auvik_mcp.api")

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 2
_MAX_BACKOFF_SECONDS = 20.0
# Whole-call budget including retries; the gateway times a tool call out at 120s.
_CALL_BUDGET_SECONDS = 100.0

# One connection pool for the process. It never holds credentials: the
# Authorization header is built per request from the caller's own
# credentials, so sharing the pool across tenants is safe.
_shared_http_client: httpx.AsyncClient | None = None


class _RejectAllCookies(DefaultCookiePolicy):
    """Never store or send a cookie: the HTTP client is shared by every tenant."""

    def set_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False

    def return_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False


def _no_cookies() -> CookieJar:
    # A plain CookieJar: httpx uses it as is (an httpx.Cookies would be copied into a default jar).
    return CookieJar(policy=_RejectAllCookies())


def _get_shared_http_client() -> httpx.AsyncClient:
    global _shared_http_client
    if _shared_http_client is None:
        _shared_http_client = httpx.AsyncClient(cookies=_no_cookies(), timeout=_TIMEOUT)
    return _shared_http_client


# status_code -> (error code, retryable). 0 means no HTTP response at all
# (connection error or timeout).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def classify_status(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    if status_code >= 400:
        return "invalid_argument", False
    return "upstream_error", True


# A write that failed this way never reached the vendor; any other failure without an answer may have.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class AuvikError(Exception):
    """``write`` marks a failed change: it is never reported as retryable."""

    def __init__(self, status_code: int, message: str, *, write: bool = False, refused: bool | None = None):
        self.status_code = status_code
        self.message = message
        self.write = write
        # True when Auvik is known not to have changed anything (a refusal or a request never sent)
        self.refused = refused
        super().__init__(f"Auvik API error {status_code}: {message}")

    @property
    def retryable(self) -> bool:
        # A 429 means the change was not carried out, so it can be sent again; any other failed change is not retried.
        return classify_status(self.status_code)[1] and (not self.write or self.status_code == 429)

    def to_envelope(self) -> str:
        return error_envelope(classify_status(self.status_code)[0], self.message, self.retryable)


def _write_error(status_code: int, *, sent: bool = True, detail: str = "") -> AuvikError:
    """The error for a change that got no clear answer. It is sent once and never again (T-862)."""
    if not sent:
        return AuvikError(0, "Could not connect to Auvik. The request was not sent.", write=True, refused=True)
    what = f"Auvik answered HTTP {status_code}" if status_code else "Auvik did not answer"
    if detail:
        what += f" ({detail[:300]})"
    return AuvikError(
        status_code,
        f"Result unknown: {what}. The change may already have been carried out. "
        "Check in Auvik first; do not run it again before that.",
        write=True,
        refused=False,
    )


_RATE_LIMITED = "Not carried out: Auvik is rate limiting. Wait a moment, then send it again."


@dataclass(frozen=True)
class AuvikCredentials:
    username: str
    api_key: str
    region: str = DEFAULT_REGION
    # Set when a header value is malformed: tools then return invalid_argument
    # instead of calling Auvik, while tools/list still works.
    header_error: str | None = None

    def __repr__(self) -> str:  # never leak the key into logs or tracebacks
        return f"AuvikCredentials(username=<redacted>, api_key=<redacted>, region={self.region!r})"


class AuvikClient:
    """Thin wrapper over the Auvik API for one caller's credentials."""

    def __init__(self, credentials: AuvikCredentials, http_client: httpx.AsyncClient | None = None):
        self._credentials = credentials
        self._http = http_client
        self.header_error = credentials.header_error
        self.base_url = api_base_url(credentials.region)

    @property
    def region(self) -> str:
        return self._credentials.region

    def _headers(self) -> dict[str, str]:
        raw = f"{self._credentials.username}:{self._credentials.api_key}".encode()
        return {
            "Authorization": "Basic " + base64.b64encode(raw).decode("ascii"),
            "Accept": "application/vnd.api+json, application/json",
        }

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return await self.request("GET", path, params=params)

    async def post(self, path: str, params: dict[str, Any] | None = None, body: Any = None) -> Any:
        return await self.request("POST", path, params=params, body=body)

    async def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        *,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        strict_write: bool = False,
        **_unused: Any,
    ) -> Any:
        """Generic call; spec-generated tools pass json_body and the spec path ("/v1/...")."""
        if json_body is not None and body is None:
            body = json_body
        http = self._http or _get_shared_http_client()
        url = f"{self.base_url}{path}"
        query = {k: _param_value(v) for k, v in (params or {}).items() if v is not None}
        headers = {**(headers or {}), **self._headers()}
        if body is not None:
            headers["Content-Type"] = "application/vnd.api+json"

        started = time.monotonic()
        attempt = 0
        while True:
            t0 = time.monotonic()
            try:
                resp = await http.request(method, url, params=query, json=body, headers=headers)
            except httpx.TimeoutException as e:
                status, error = 0, AuvikError(0, f"Timed out calling Auvik ({method} {path})")
                resp, exc = None, e
            except httpx.RequestError as e:
                status = 0
                error = AuvikError(0, f"Network error calling Auvik ({method} {path}): {type(e).__name__}")
                resp, exc = None, e
            else:
                status, error, exc = resp.status_code, None, None

            logger.info(
                "auvik_api method=%s path=%s status=%s ms=%d attempt=%d",
                method,
                path,
                status,
                (time.monotonic() - t0) * 1000,
                attempt,
            )

            # A change is sent once: after a timeout or a 5xx Auvik may already have done it.
            write = method != "GET"
            retryable = not write and (status == 0 or status in _RETRYABLE_STATUS)
            if retryable and attempt < _MAX_RETRIES:
                delay = _retry_delay(resp, attempt)
                if time.monotonic() - started + delay < _CALL_BUDGET_SECONDS:
                    attempt += 1
                    await asyncio.sleep(delay)
                    continue

            if error is not None:
                if write:
                    raise _write_error(0, sent=not isinstance(exc, _NOT_SENT)) from exc
                raise error from exc
            assert resp is not None
            # An unfollowed redirect is no confirmation either.
            if resp.status_code >= 400 or (write and resp.status_code >= 300):
                if write and (resp.status_code >= 500 or resp.status_code == 408 or resp.status_code < 400):
                    raise _write_error(resp.status_code, detail=_error_message(resp))
                if write and resp.status_code == 429:
                    raise AuvikError(429, _RATE_LIMITED, write=True, refused=True)
                raise AuvikError(resp.status_code, _error_message(resp), write=write, refused=True if write else None)
            if write and strict_write:  # generated change tools: only a clear answer confirms the change
                if resp.status_code == 204:
                    return {"no_content": True}  # tells an empty 204 (done) from an empty 200 (not a confirmation)
                if resp.content:
                    try:
                        resp.json()
                    except ValueError:
                        raise _write_error(resp.status_code, detail="the answer was not JSON")
            return _parse_body(resp)


def _param_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _retry_delay(resp: httpx.Response | None, attempt: int) -> float:
    if resp is not None:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, min(float(retry_after), _MAX_BACKOFF_SECONDS))
            except ValueError:
                pass
    return min(float(2**attempt), _MAX_BACKOFF_SECONDS)


def _parse_body(resp: httpx.Response) -> Any:
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return {"raw_response": resp.text[:2000]}


def _error_message(resp: httpx.Response) -> str:
    """Short, credential-free description of an Auvik error response."""
    fallback = f"Auvik returned HTTP {resp.status_code}"
    try:
        payload = resp.json()
    except ValueError:
        return fallback
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            parts = []
            for err in errors[:3]:
                if isinstance(err, dict):
                    text = err.get("detail") or err.get("title") or err.get("code")
                    if text:
                        parts.append(str(text))
            if parts:
                return f"{fallback}: " + "; ".join(parts)[:500]
        for key in ("message", "error", "detail"):
            if isinstance(payload.get(key), str):
                return f"{fallback}: {payload[key][:500]}"
    return fallback
