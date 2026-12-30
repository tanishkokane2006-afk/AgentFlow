from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from typing import Any, Callable


class WorkerHealthServer:
    """Lightweight stdlib HTTP server exposing /healthz and /metrics for the worker container."""

    def __init__(
        self,
        host: str,
        port: int,
        status_fn: Callable[[], tuple[bool, dict[str, Any]]],
        metrics_fn: Callable[[], str],
    ) -> None:
        self.host = host
        self.port = int(port)
        self._status_fn = status_fn
        self._metrics_fn = metrics_fn
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        status_fn = self._status_fn
        metrics_fn = self._metrics_fn

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args) -> None:
                pass

            def do_GET(self) -> None:
                if self.path.startswith("/healthz"):
                    ok, body = status_fn()
                    payload = json.dumps(body).encode("utf-8")
                    self.send_response(200 if ok else 503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if self.path.startswith("/metrics"):
                    payload = metrics_fn().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                self.send_response(404)
                self.end_headers()

        self._server = ThreadingHTTPServer((self.host, self.port), _Handler)
        actual_port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="worker-health",
            daemon=True,
        )
        self._thread.start()
        return actual_port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


def is_worker_loop_healthy(
    last_loop_monotonic: float,
    stale_after_seconds: float,
    fatal_stuck: bool,
    now_monotonic: float | None = None,
) -> tuple[bool, float]:
    """Return (healthy, age_seconds) for worker /healthz."""
    now = time.monotonic() if now_monotonic is None else now_monotonic
    age = max(0.0, now - last_loop_monotonic)
    return (not fatal_stuck and age <= stale_after_seconds), round(age, 2)
