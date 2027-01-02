from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage

from app.agent import runner as runner_mod
from app.agent.runner import TaskRunner
from app.tools import rest_api


@pytest.fixture(autouse=True)
def _reset_http():
    yield
    rest_api.reset_http_get()


# ---------- REST API Tool tests ----------


def test_rest_api_allows_approved_url_and_parses_json():
    def fake_get(url, timeout, follow_redirects, headers):
        assert follow_redirects is False
        assert timeout == 5.0
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=json.dumps({"status": "ok", "service": "demo"}).encode("utf-8"),
        )

    rest_api.set_http_get(fake_get)
    res = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/status",
        method="GET",
        timeout_seconds=5.0,
        allowlist=["https://api.example.com/v1"],
    )
    assert res["ok"] is True
    assert res["status_code"] == 200
    assert res["truncated"] is False
    assert res["data"] == {"status": "ok", "service": "demo"}


@pytest.mark.parametrize(
    "url,method",
    [
        ("https://evil.example.org/data", "GET"),  # unapproved host
        ("https://api.example.com.evil.com/v1/items", "GET"),  # subdomain spoof
        ("https://api.example.com/v10/items", "GET"),  # path-prefix spoof
        ("http://api.example.com/v1/items", "GET"),  # scheme mismatch
        ("file:///etc/passwd", "GET"),  # non-http scheme
        ("https://user:pass@api.example.com/v1/items", "GET"),  # embedded creds
        ("https://api.example.com/v1/items", "POST"),  # non-GET method
        ("https://api.example.com/v1/items", "DELETE"),  # non-GET method
    ],
)
def test_rest_api_blocks_unapproved_or_unsafe_requests(url, method):
    res = rest_api.execute_rest_api_call(
        url=url,
        method=method,
        allowlist=["https://api.example.com/v1"],
    )
    assert res["ok"] is False
    assert "error" in res


def test_rest_api_handles_timeout_redirect_http_error_and_truncation():
    # Timeout
    def timeout_get(url, **kwargs):
        raise httpx.TimeoutException("timed out")

    rest_api.set_http_get(timeout_get)
    r_to = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/slow",
        timeout_seconds=2.0,
        allowlist=["https://api.example.com/v1"],
    )
    assert r_to["ok"] is False
    assert "timed out" in r_to["error"].lower()

    # Redirect blocked
    rest_api.set_http_get(lambda url, **kwargs: httpx.Response(302, headers={"location": "https://evil.com"}))
    r_red = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/move",
        allowlist=["https://api.example.com/v1"],
    )
    assert r_red["ok"] is False
    assert "redirect" in r_red["error"].lower()

    # HTTP 500 error
    rest_api.set_http_get(lambda url, **kwargs: httpx.Response(500, content=b"boom"))
    r_err = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/fail",
        allowlist=["https://api.example.com/v1"],
    )
    assert r_err["ok"] is False
    assert "500" in r_err["error"]

    # Oversized body truncated
    rest_api.set_http_get(
        lambda url, **kwargs: httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            content=b"a" * (rest_api.MAX_RESPONSE_BYTES + 500),
        )
    )
    r_big = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/big",
        allowlist=["https://api.example.com/v1"],
    )
    assert r_big["ok"] is True
    assert r_big["truncated"] is True
    assert len(r_big["data"]) == rest_api.MAX_PREVIEW_CHARS


def test_rest_api_streams_and_stops_immediately_at_byte_limit():
    from contextlib import contextmanager

    state = {"chunks_consumed": 0, "closed": False}

    class FakeStreamResp:
        status_code = 200
        encoding = "utf-8"
        headers = {"content-type": "text/plain"}

        def iter_bytes(self):
            for _ in range(10):  # 40 KB total > 16 KB cap
                state["chunks_consumed"] += 1
                yield b"x" * 4096

    @contextmanager
    def fake_stream(method, url, timeout, follow_redirects, headers):
        assert method == "GET"
        assert follow_redirects is False
        try:
            yield FakeStreamResp()
        finally:
            state["closed"] = True

    rest_api.set_http_stream(fake_stream)
    res = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/huge",
        allowlist=["https://api.example.com/v1"],
    )
    assert res["ok"] is True
    assert res["truncated"] is True
    assert len(res["data"]) == rest_api.MAX_PREVIEW_CHARS
    # Byte 16385 arrives on chunk 5 (5 * 4096 = 20480); chunks 6..10 must NEVER be read.
    assert state["chunks_consumed"] == 5
    assert state["closed"] is True


def test_rest_api_stream_normal_json_errors_and_redirect_skip_body():
    from contextlib import contextmanager

    # 1. Normal multi-chunk JSON
    state = {"closed": False}

    class JsonStreamResp:
        status_code = 200
        encoding = "utf-8"
        headers = {"content-type": "application/json"}

        def iter_bytes(self):
            yield b'{"ok": true, '
            yield b'"items": [1, 2]}'

    @contextmanager
    def ok_stream(*args, **kwargs):
        try:
            yield JsonStreamResp()
        finally:
            state["closed"] = True

    rest_api.set_http_stream(ok_stream)
    ok_res = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/items",
        allowlist=["https://api.example.com/v1"],
    )
    assert ok_res["ok"] is True
    assert ok_res["truncated"] is False
    assert ok_res["data"] == {"ok": True, "items": [1, 2]}
    assert state["closed"] is True

    # 2. Mid-stream ReadError closes stream cleanly
    err_state = {"closed": False}

    class BrokenStreamResp:
        status_code = 200
        encoding = "utf-8"
        headers = {"content-type": "text/plain"}

        def iter_bytes(self):
            yield b"partial"
            raise httpx.ReadError("stream interrupted")

    @contextmanager
    def broken_stream(*args, **kwargs):
        try:
            yield BrokenStreamResp()
        finally:
            err_state["closed"] = True

    rest_api.set_http_stream(broken_stream)
    err_res = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/drop",
        allowlist=["https://api.example.com/v1"],
    )
    assert err_res["ok"] is False
    assert "ReadError" in err_res["error"]
    assert err_state["closed"] is True

    # 3. ConnectError opening stream
    @contextmanager
    def connect_fail(*args, **kwargs):
        raise httpx.ConnectError("connection refused")
        yield  # pragma: no cover

    rest_api.set_http_stream(connect_fail)
    conn_res = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/down",
        allowlist=["https://api.example.com/v1"],
    )
    assert conn_res["ok"] is False
    assert "ConnectError" in conn_res["error"]

    # 4. Redirect skips reading body bytes completely
    redir_state = {"iter_called": False, "closed": False}

    class RedirResp:
        status_code = 302
        encoding = "utf-8"
        headers = {"location": "https://evil.example.org"}

        def iter_bytes(self):
            redir_state["iter_called"] = True
            yield b"should never read"

    @contextmanager
    def redir_stream(*args, **kwargs):
        try:
            yield RedirResp()
        finally:
            redir_state["closed"] = True

    rest_api.set_http_stream(redir_stream)
    redir_res = rest_api.execute_rest_api_call(
        url="https://api.example.com/v1/redir",
        allowlist=["https://api.example.com/v1"],
    )
    assert redir_res["ok"] is False
    assert redir_state["iter_called"] is False
    assert redir_state["closed"] is True


# ---------- Persistent SQLite Checkpoint survives restart ----------


class _FakeResp:
    def __init__(self, data: list[dict[str, Any]]) -> None:
        self.data = data


class _FakeQuery:
    def __init__(self, store: dict[str, dict[str, Any]], key: str) -> None:
        self._store = store
        self._key = key
        self._op = "select"
        self._payload = None
        self._rows = list(store.values())

    def select(self, _cols: str):
        self._op = "select"
        return self

    def upsert(self, doc: dict[str, Any], on_conflict: str | None = None):
        self._op = "upsert"
        self._key = on_conflict or self._key
        self._payload = dict(doc)
        return self

    def eq(self, col: str, val: Any):
        self._rows = [r for r in self._rows if r.get(col) == val]
        return self

    def in_(self, col: str, vals: list[Any]):
        s = set(vals)
        self._rows = [r for r in self._rows if r.get(col) in s]
        return self

    def order(self, *args, **kwargs):
        return self

    def limit(self, n: int):
        self._rows = self._rows[:n]
        return self

    def execute(self):
        if self._op == "upsert" and self._payload is not None:
            k = self._payload[self._key]
            self._store[k] = dict(self._payload)
            return _FakeResp([dict(self._store[k])])
        return _FakeResp([dict(r) for r in self._rows])


class _FakeDB:
    def __init__(self) -> None:
        self.stores = {"tasks": {}, "email_drafts": {}}
        self.keys = {"tasks": "task_id", "email_drafts": "draft_id"}

    def table(self, name: str):
        return _FakeQuery(self.stores[name], self.keys[name])


class _ScriptedLLM:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = responses
        self._idx = 0

    def invoke(self, _messages):
        item = self._responses[self._idx]
        self._idx += 1
        return item


def test_approval_checkpoint_survives_runner_restart(tmp_path: Path, monkeypatch):
    ckpt_file = tmp_path / "checkpoints.sqlite"
    fake_db = _FakeDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: fake_db)

    # Instance 1 creates a task that pauses at approval_gate.
    llm1 = _ScriptedLLM(
        [
            AIMessage(content="1. Draft email"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_persist",
                        "name": "email_draft",
                        "args": {
                            "recipients": ["aarav.demo@example.com"],
                            "subject": "Persistence Check",
                            "body": "Hello Aarav, verifying saved approval checkpoints.",
                        },
                    }
                ],
            ),
        ]
    )
    runner1 = TaskRunner(llm_factory=lambda _tools: llm1, checkpoint_db_path=ckpt_file)
    created = runner1.start_task("Draft an email to Aarav", user_id="user-1")
    assert created["status"] == "awaiting_approval"
    task_id = created["task_id"]
    draft_id = created["pending_draft"]["draft_id"]
    runner1.close()  # Simulate server shutdown

    # Instance 2 starts fresh from the same SQLite file and approves the paused draft.
    llm2 = _ScriptedLLM([AIMessage(content="Draft approved after restart (not sent).")])
    runner2 = TaskRunner(llm_factory=lambda _tools: llm2, checkpoint_db_path=ckpt_file)
    outcome, updated = runner2.resolve_approval(
        task_id=task_id,
        decision="approved",
        note="Survived restart",
        user_id="user-1",
    )
    runner2.close()

    assert outcome == "ok"
    assert updated is not None
    assert updated["status"] == "completed"
    assert updated["pending_draft"]["status"] == "approved"
    assert updated["pending_draft"]["note"] == "Survived restart"
    assert fake_db.stores["email_drafts"][draft_id]["status"] == "approved"
