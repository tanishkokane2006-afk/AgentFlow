from __future__ import annotations

import logging
import re
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.observability.logging import bind_log_context
from app.observability.metrics import MetricsRegistry

logger = logging.getLogger("agentflow.http")
_SAFE_REQ_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _route_label(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        return path
    return "unmatched"


class RequestObservabilityMiddleware(BaseHTTPMiddleware):
    """Assigns X-Request-ID, binds log context, records request duration/count metrics."""

    def __init__(self, app, metrics: MetricsRegistry) -> None:
        super().__init__(app)
        self.metrics = metrics

    async def dispatch(self, request: Request, call_next) -> Response:
        incoming = (request.headers.get("x-request-id") or "").strip()
        req_id = incoming if _SAFE_REQ_ID_RE.match(incoming) else uuid.uuid4().hex
        request.state.request_id = req_id

        t0 = time.perf_counter()
        status_code = 500
        with bind_log_context(request_id=req_id):
            try:
                response = await call_next(request)
                status_code = response.status_code
                response.headers["X-Request-ID"] = req_id
                return response
            finally:
                duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                route_path = _route_label(request)
                self.metrics.inc(
                    "agentflow_http_requests_total",
                    method=request.method,
                    path=route_path,
                    status=str(status_code),
                )
                self.metrics.observe_ms(
                    "agentflow_http_request_duration_ms",
                    duration_ms,
                    method=request.method,
                    path=route_path,
                )
                logger.info(
                    "http_request",
                    extra={
                        "fields": {
                            "event": "http.request",
                            "method": request.method,
                            "path": route_path,
                            "status_code": status_code,
                            "duration_ms": duration_ms,
                        }
                    },
                )


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Applies baseline defensive HTTP response headers."""

    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )
        return response
