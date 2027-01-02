from __future__ import annotations

from contextlib import contextmanager
import json
from typing import Any, Callable, Iterator, Literal
from urllib.parse import urlparse

import httpx
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.config import settings

MAX_RESPONSE_BYTES = 16384
MAX_PREVIEW_CHARS = 4000
MAX_TIMEOUT_SECONDS = 15.0

_http_get_fn: Callable[..., httpx.Response] | None = None
_http_stream_fn: Callable[..., Any] | None = None


def set_http_get(fn: Callable[..., httpx.Response] | None) -> None:
    """Override HTTP GET function (kept for test compatibility)."""
    global _http_get_fn
    _http_get_fn = fn


def set_http_stream(fn: Callable[..., Any] | None) -> None:
    """Override HTTP streaming context-manager function (used by tests)."""
    global _http_stream_fn
    _http_stream_fn = fn


def reset_http_stream() -> None:
    global _http_stream_fn
    _http_stream_fn = None


def reset_http_get() -> None:
    global _http_get_fn, _http_stream_fn
    _http_get_fn = None
    _http_stream_fn = None


def _effective_port(parsed) -> int | None:
    if parsed.port is not None:
        return parsed.port
    if parsed.scheme == "http":
        return 80
    if parsed.scheme == "https":
        return 443
    return None


def _path_matches_prefix(target_path: str, allowed_path: str) -> bool:
    norm_allowed = (allowed_path or "/").rstrip("/")
    norm_target = target_path or "/"
    if norm_allowed == "":
        return True
    if norm_target == norm_allowed:
        return True
    return norm_target.startswith(norm_allowed + "/")


def validate_rest_api_url(
    url: str,
    method: str = "GET",
    allowlist: list[str] | None = None,
) -> str:
    """Validate that a REST API call is read-only GET to an explicitly allowlisted URL."""
    if not isinstance(method, str) or method.upper().strip() != "GET":
        raise ValueError(f"Only GET requests are allowed (got {method!r}).")

    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string.")
    clean_url = url.strip()

    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"URL scheme '{parsed.scheme}' is not allowed. Only http/https are permitted.")
    if not parsed.hostname:
        raise ValueError("URL must include a valid hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs containing embedded credentials are not allowed.")

    approved = allowlist if allowlist is not None else settings.rest_api_allowlist
    if not approved:
        raise ValueError("No external URLs are allowlisted in REST_API_ALLOWLIST.")

    target_host = parsed.hostname.lower()
    target_port = _effective_port(parsed)
    target_path = parsed.path or "/"

    for entry in approved:
        allowed_parsed = urlparse(entry.strip())
        if allowed_parsed.scheme not in ("http", "https") or not allowed_parsed.hostname:
            continue
        if (
            parsed.scheme == allowed_parsed.scheme
            and target_host == allowed_parsed.hostname.lower()
            and target_port == _effective_port(allowed_parsed)
            and _path_matches_prefix(target_path, allowed_parsed.path)
        ):
            return clean_url

    raise ValueError(
        f"URL '{clean_url}' is not on the approved allowlist. "
        f"Approved entries: {', '.join(approved)}."
    )


@contextmanager
def _open_get_stream(
    url: str,
    timeout: float,
    headers: dict[str, str],
) -> Iterator[httpx.Response]:
    """Open a streaming GET response and guarantee closure on exit."""
    if _http_stream_fn is not None:
        with _http_stream_fn(
            "GET",
            url,
            timeout=timeout,
            follow_redirects=False,
            headers=headers,
        ) as resp:
            yield resp
        return

    if _http_get_fn is not None:
        resp = _http_get_fn(
            url,
            timeout=timeout,
            follow_redirects=False,
            headers=headers,
        )
        try:
            yield resp
        finally:
            if hasattr(resp, "close"):
                resp.close()
        return

    with httpx.stream(
        "GET",
        url,
        timeout=timeout,
        follow_redirects=False,
        headers=headers,
    ) as resp:
        yield resp


def _read_bounded_bytes(resp: httpx.Response, max_bytes: int) -> tuple[bytes, bool]:
    """Read at most max_bytes + 1 from a streaming response, stopping immediately past limit."""
    buf = bytearray()
    truncated = False
    for chunk in resp.iter_bytes():
        if not chunk:
            continue
        remaining = (max_bytes + 1) - len(buf)
        if len(chunk) >= remaining:
            buf.extend(chunk[:remaining])
            truncated = len(buf) > max_bytes
            break
        buf.extend(chunk)
    return bytes(buf[:max_bytes]), truncated


def execute_rest_api_call(
    url: str,
    method: str = "GET",
    timeout_seconds: float | None = None,
    allowlist: list[str] | None = None,
) -> dict[str, Any]:
    """Perform a safe, read-only GET request against an allowlisted URL with streaming size cap."""
    try:
        clean_url = validate_rest_api_url(url=url, method=method, allowlist=allowlist)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    timeout = settings.rest_api_timeout_seconds if timeout_seconds is None else float(timeout_seconds)
    timeout = min(max(timeout, 0.1), MAX_TIMEOUT_SECONDS)

    try:
        with _open_get_stream(
            url=clean_url,
            timeout=timeout,
            headers={"Accept": "application/json, text/plain;q=0.8"},
        ) as resp:
            if 300 <= resp.status_code < 400:
                return {
                    "ok": False,
                    "url": clean_url,
                    "status_code": resp.status_code,
                    "error": "Redirects are blocked to prevent leaving the approved URL allowlist.",
                }

            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "url": clean_url,
                    "status_code": resp.status_code,
                    "error": f"REST API returned HTTP {resp.status_code}.",
                }

            raw_bytes, truncated = _read_bounded_bytes(resp, MAX_RESPONSE_BYTES)
            encoding = resp.encoding or "utf-8"
            content_type = (resp.headers.get("content-type") or "").lower()
            status_code = resp.status_code
    except httpx.TimeoutException:
        return {"ok": False, "url": clean_url, "error": f"Request timed out after {timeout:.1f}s."}
    except httpx.HTTPError as exc:
        return {"ok": False, "url": clean_url, "error": f"REST API request failed ({type(exc).__name__})."}

    text = raw_bytes.decode(encoding, errors="replace")

    data: Any
    if "application/json" in content_type and not truncated:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = text[:MAX_PREVIEW_CHARS]
    else:
        data = text[:MAX_PREVIEW_CHARS]
        if len(text) > MAX_PREVIEW_CHARS:
            truncated = True

    return {
        "ok": True,
        "url": clean_url,
        "status_code": status_code,
        "truncated": truncated,
        "data": data,
    }


class RestApiCallInput(BaseModel):
    url: str = Field(
        ...,
        min_length=8,
        max_length=500,
        description=(
            "Full http/https URL to call. MUST match REST_API_ALLOWLIST "
            "(exact scheme, host, port, and path prefix)."
        ),
    )
    method: Literal["GET"] = Field(
        default="GET",
        description="HTTP method (only read-only 'GET' is allowed).",
    )


@tool("rest_api_call", args_schema=RestApiCallInput)
def rest_api_call_tool(url: str, method: str = "GET") -> str:
    """WHEN TO USE: Read-only HTTP GET request to an explicitly approved external/internal REST endpoint
    listed in REST_API_ALLOWLIST (for example, checking service health).
    WHEN NOT TO USE: Do NOT use for arbitrary web browsing, candidate/job lookups (use db_query),
    policy questions (use document_search), or drafting emails (use email_draft).
    """
    payload = execute_rest_api_call(url=url, method=method)
    return json.dumps(payload, default=str)
