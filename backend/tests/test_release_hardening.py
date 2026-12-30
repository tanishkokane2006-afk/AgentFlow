from __future__ import annotations

import base64
import dataclasses
import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from app import main as main_mod
from app import worker as worker_mod
from app.observability.logging import configure_logging
from app.tasks.pagination import (
    InvalidCursorError,
    decode_event_cursor,
    decode_task_cursor,
    encode_event_cursor,
    encode_task_cursor,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _raw_cursor(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).decode("ascii").rstrip("=")


def _make_fake_runner() -> MagicMock:
    runner = MagicMock()
    runner.close.return_value = None
    runner._repo = MagicMock()
    runner._repo.get_system_metrics.return_value = {"dead_letter_count": 0}
    return runner


# ---------- 1. Pagination Cursor Security ----------


@pytest.mark.parametrize(
    "bad_task_id",
    [
        "",
        "   ",
        "x),status.eq.completed",
        "task_1,and(user_id.neq.0)",
        "task_1;DROP TABLE tasks",
        "task 1",
        "task'1",
        "task.1",
        "a" * 129,
    ],
)
def test_decode_task_cursor_rejects_malicious_or_invalid_task_ids(bad_task_id):
    cur = _raw_cursor({"created_at": "2026-12-30T12:00:00+00:00", "task_id": bad_task_id})
    with pytest.raises(InvalidCursorError):
        decode_task_cursor(cur)


@pytest.mark.parametrize(
    "bad_ts",
    [
        "",
        "not-a-timestamp",
        "2026-12-30T12:00:00Z,status.eq.completed",
        "2026-12-30T12:00:00)OR(1=1",
        "2026-12-30 12:00:00",
        123456,
    ],
)
def test_decode_task_cursor_rejects_malformed_timestamps(bad_ts):
    cur = _raw_cursor({"created_at": bad_ts, "task_id": "task_abc123"})
    with pytest.raises(InvalidCursorError):
        decode_task_cursor(cur)


def test_decode_task_cursor_normalizes_valid_timestamp_to_utc():
    cur = encode_task_cursor("2026-12-30T17:30:00+05:30", "task_abc-123_XYZ")
    ts, tid = decode_task_cursor(cur)
    assert ts == "2026-12-30T12:00:00+00:00"
    assert tid == "task_abc-123_XYZ"


@pytest.mark.parametrize(
    "bad_event_id",
    [
        "",
        "not-a-uuid",
        "00000000-0000-0000-0000-000000000000),status.eq.x",
        "12345",
    ],
)
def test_decode_event_cursor_requires_valid_uuid(bad_event_id):
    cur = _raw_cursor({"created_at": "2026-12-30T12:00:00Z", "event_id": bad_event_id})
    with pytest.raises(InvalidCursorError):
        decode_event_cursor(cur)


def test_decode_event_cursor_canonicalizes_uuid_and_utc():
    cur = encode_event_cursor("2026-12-30T12:00:00Z", "893021AD-8054-496C-A02D-2BCCBFC95901")
    ts, eid = decode_event_cursor(cur)
    assert ts == "2026-12-30T12:00:00+00:00"
    assert eid == "893021ad-8054-496c-a02d-2bccbfc95901"


# ---------- 2. Worker Fail-Fast Startup Readiness ----------


def test_verify_worker_schema_ready_passes_read_only():
    fake_db = MagicMock()
    repo = MagicMock()
    repo._db.return_value = fake_db
    repo.get_system_metrics.return_value = {"dead_letter_count": 0}

    worker_mod.verify_worker_schema_ready(repo)
    fake_db.table.assert_called_once_with("tasks")
    fake_db.table.return_value.select.return_value.limit.assert_called_once_with(0)
    repo.get_system_metrics.assert_called_once()


def test_verify_worker_schema_ready_fails_fast_when_rpc_missing():
    fake_db = MagicMock()
    repo = MagicMock()
    repo._db.return_value = fake_db
    repo.get_system_metrics.side_effect = RuntimeError("PGRST202: function not found")

    with pytest.raises(RuntimeError, match="Apply migrations 001..006"):
        worker_mod.verify_worker_schema_ready(repo)


def test_worker_main_returns_exit_code_3_on_missing_schema(monkeypatch):
    fake_lock = MagicMock()
    fake_runner = MagicMock()
    monkeypatch.setattr(worker_mod, "SingleInstanceLock", lambda _p: fake_lock)
    monkeypatch.setattr(worker_mod, "TaskRunner", lambda **_kw: fake_runner)
    monkeypatch.setattr(worker_mod, "TaskRepository", lambda: MagicMock())
    monkeypatch.setattr(worker_mod, "close_client", lambda: None)
    monkeypatch.setattr(
        worker_mod,
        "verify_worker_schema_ready",
        lambda _r: (_ for _ in ()).throw(RuntimeError("missing RPC")),
    )

    assert worker_mod.main() == 3
    fake_runner.close.assert_called_once()
    fake_lock.release.assert_called_once()


# ---------- 3. Metrics Endpoint Security ----------


def test_metrics_auth_fail_closed_in_production(monkeypatch):
    monkeypatch.setattr(
        main_mod,
        "settings",
        dataclasses.replace(
            main_mod.settings,
            app_env="production",
            metrics_auth_token="",
            metrics_require_auth=False,
        ),
    )
    app = main_mod.create_app(runner_override=_make_fake_runner())
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 503
        assert client.get("/metrics/summary").status_code == 503


def test_metrics_auth_constant_time_and_case_insensitive_scheme(monkeypatch):
    monkeypatch.setattr(main_mod, "ping_redis", lambda _c: ("disabled", {}))
    monkeypatch.setattr(
        main_mod,
        "settings",
        dataclasses.replace(
            main_mod.settings,
            app_env="production",
            metrics_auth_token="tok-prod-xyz",
            metrics_require_auth=True,
        ),
    )
    app = main_mod.create_app(runner_override=_make_fake_runner())
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Basic tok-prod-xyz"}).status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/metrics", headers={"Authorization": "bearer tok-prod-xyz"}).status_code == 200
        assert client.get("/metrics/summary", headers={"Authorization": "BEARER tok-prod-xyz"}).status_code == 200


# ---------- 4. CORS expose_headers & Security Headers ----------


def test_cors_expose_headers_and_security_headers():
    app = main_mod.create_app(runner_override=_make_fake_runner())
    with TestClient(app) as client:
        resp = client.get("/healthz", headers={"Origin": "http://127.0.0.1:5173"})
        assert resp.status_code == 200
        exposed = resp.headers.get("access-control-expose-headers", "")
        for h in ("X-Idempotent-Replay", "X-Next-Cursor", "X-Has-More", "X-Request-ID"):
            assert h.lower() in exposed.lower()
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
        assert "camera=()" in resp.headers.get("permissions-policy", "")


# ---------- 5. Logging Noise Suppression ----------


def test_configure_logging_quiets_httpx_at_info_and_keeps_at_debug():
    configure_logging("INFO", "json")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING

    configure_logging("DEBUG", "json")
    assert logging.getLogger("httpx").level == logging.DEBUG
    assert logging.getLogger("httpcore").level == logging.DEBUG

    # Restore INFO level for remaining tests.
    configure_logging("INFO", "text")


# ---------- 6. Git Hygiene Rules ----------


def test_gitignore_protects_sqlite_sidecars_and_patches():
    content = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("backend/data/*.sqlite-*", "backend/data/*.sqlite.lock", "*.patch"):
        assert pattern in content
