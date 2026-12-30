from __future__ import annotations

import dataclasses
import http.client
import json
import logging
from pathlib import Path
import re
import sys
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from app import main as main_mod
from app.observability.logging import JsonLogFormatter, bind_log_context
from app.observability.metrics import MetricsRegistry
from app.observability.worker_health import WorkerHealthServer, is_worker_loop_healthy
from app.tasks.repository import TaskRepository
from app.worker import TaskWorker

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"


def _strip_sql_comments(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def _make_fake_runner() -> MagicMock:
    runner = MagicMock()
    runner.close.return_value = None
    runner._repo = MagicMock()
    runner._repo.get_system_metrics.return_value = {
        "tasks_by_status": {"queued": 2, "completed": 5},
        "expired_running_leases": 0,
        "total_retry_records": 1,
        "outbox_by_dest_status": {"event_bus:pending": 3},
        "dead_letter_count": 0,
        "oldest_event_bus_age_seconds": 12.5,
        "archived_outbox_count": 4,
    }
    return runner


# ---------- Logging & Correlation IDs ----------


def test_json_log_formatter_includes_context_and_redacts_secrets():
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="agentflow.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello world",
        args=(),
        exc_info=None,
    )
    record.fields = {
        "event": "test.event",
        "Authorization": "Bearer super-secret",
        "access_token": "tok-123",
        "safe_key": "ok",
    }
    with bind_log_context(request_id="req-1", task_id="task-2", worker_id="wrk-3"):
        rendered = formatter.format(record)

    payload = json.loads(rendered)
    assert payload["level"] == "INFO"
    assert payload["message"] == "hello world"
    assert payload["request_id"] == "req-1"
    assert payload["task_id"] == "task-2"
    assert payload["worker_id"] == "wrk-3"
    assert payload["Authorization"] == "[REDACTED]"
    assert payload["access_token"] == "[REDACTED]"
    assert payload["safe_key"] == "ok"


# ---------- Metrics Registry ----------


def test_metrics_registry_renders_prometheus_and_snapshot():
    reg = MetricsRegistry()
    reg.inc("agentflow_tasks_claimed_total")
    reg.inc("agentflow_tasks_finished_total", status='comp"leted')
    reg.set_gauge("agentflow_worker_in_flight", 1.0)
    reg.observe_ms("agentflow_task_execution_duration_ms", 120.0)
    reg.observe_ms("agentflow_task_execution_duration_ms", 30.0)

    prom = reg.render_prometheus()
    assert "# TYPE agentflow_tasks_claimed_total counter" in prom
    assert 'agentflow_tasks_finished_total{status="comp\\"leted"} 1.0' in prom
    assert "agentflow_worker_in_flight 1.0" in prom
    assert "agentflow_task_execution_duration_ms_count 2.0" in prom
    assert "agentflow_task_execution_duration_ms_sum 150.0" in prom
    assert "agentflow_task_execution_duration_ms_max 120.0" in prom

    snap = reg.snapshot()
    assert len(snap["counters"]) == 2
    assert len(snap["gauges"]) == 1
    assert snap["durations_ms"][0]["count"] == 2.0


# ---------- FastAPI Middleware, Health, Readiness & Metrics Endpoints ----------


def test_healthz_is_fast_and_sets_request_id(monkeypatch):
    def _boom():
        raise AssertionError("healthz must not call external dependencies")

    monkeypatch.setattr(main_mod, "ping_supabase", _boom)
    monkeypatch.setattr(main_mod, "check_ollama_health", _boom)

    app = main_mod.create_app(runner_override=_make_fake_runner())
    with TestClient(app) as client:
        resp = client.get("/healthz", headers={"X-Request-ID": "trace-abc_123"})
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert resp.headers["X-Request-ID"] == "trace-abc_123"

        bad = client.get("/healthz", headers={"X-Request-ID": "bad\nheader!!"})
        assert bad.status_code == 200
        assert re.fullmatch(r"[0-9a-f]{32}", bad.headers["X-Request-ID"])


def test_readyz_reports_200_with_redis_down_and_503_when_db_down(monkeypatch):
    monkeypatch.setattr(main_mod, "check_ollama_health", lambda: (True, True, True, {}))
    monkeypatch.setattr(main_mod, "ping_redis", lambda _c: ("unavailable", {"reason": "conn refused"}))
    monkeypatch.setattr(main_mod, "ping_supabase", lambda: (True, None))

    app = main_mod.create_app(runner_override=_make_fake_runner())
    with TestClient(app) as client:
        ok_resp = client.get("/readyz")
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {
            "status": "ok",
            "database": "ok",
            "ollama": "ok",
            "redis": "unavailable",
        }

        monkeypatch.setattr(main_mod, "ping_supabase", lambda: (False, "timeout"))
        fail_resp = client.get("/readyz")
        assert fail_resp.status_code == 503
        assert fail_resp.json()["status"] == "degraded"
        assert fail_resp.json()["database"] == "error"


def test_metrics_and_summary_support_optional_auth(monkeypatch):
    monkeypatch.setattr(main_mod, "ping_redis", lambda _c: ("disabled", {}))
    monkeypatch.setattr(
        main_mod,
        "settings",
        dataclasses.replace(main_mod.settings, metrics_auth_token="secret-metrics-tok"),
    )

    runner = _make_fake_runner()
    app = main_mod.create_app(runner_override=runner)
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics/summary").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401

        auth_hdr = {"Authorization": "Bearer secret-metrics-tok"}
        m_resp = client.get("/metrics", headers=auth_hdr)
        assert m_resp.status_code == 200
        assert "agentflow_http_requests_total" in m_resp.text

        s_resp = client.get("/metrics/summary", headers=auth_hdr)
        assert s_resp.status_code == 200
        body = s_resp.json()
        assert body["redis"] == "disabled"
        assert body["database_aggregates"]["dead_letter_count"] == 0
        assert body["database_aggregates"]["archived_outbox_count"] == 4
        assert body["database_aggregates_error"] is None
        runner._repo.get_system_metrics.assert_called_once()


# ---------- Worker Health Server & Task Context ----------


def test_worker_loop_health_states():
    healthy, age = is_worker_loop_healthy(100.0, stale_after_seconds=30.0, fatal_stuck=False, now_monotonic=110.0)
    assert healthy is True
    assert age == 10.0

    stale, age_s = is_worker_loop_healthy(100.0, stale_after_seconds=30.0, fatal_stuck=False, now_monotonic=145.0)
    assert stale is False
    assert age_s == 45.0

    stuck, _ = is_worker_loop_healthy(100.0, stale_after_seconds=30.0, fatal_stuck=True, now_monotonic=101.0)
    assert stuck is False


def test_worker_health_server_serves_healthz_metrics_and_404():
    def _get(port: int, path: str) -> tuple[int, str]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8")
        finally:
            conn.close()

    state = {"ok": True, "body": {"status": "ok", "worker_id": "w1"}}
    srv = WorkerHealthServer(
        host="127.0.0.1",
        port=0,
        status_fn=lambda: (state["ok"], state["body"]),
        metrics_fn=lambda: "agentflow_worker_in_flight 0.0\n",
    )
    port = srv.start()
    try:
        status, text = _get(port, "/healthz")
        assert status == 200
        assert json.loads(text) == {"status": "ok", "worker_id": "w1"}

        state["ok"] = False
        state["body"] = {"status": "unhealthy", "fatal_stuck": True}
        status, text = _get(port, "/healthz")
        assert status == 503
        assert json.loads(text)["fatal_stuck"] is True

        status, text = _get(port, "/metrics")
        assert status == 200
        assert "agentflow_worker_in_flight 0.0" in text

        status, _ = _get(port, "/nope")
        assert status == 404
    finally:
        srv.stop()


def test_worker_binds_task_id_in_log_context(caplog):
    seen_task_ids: list[str | None] = []
    formatter = JsonLogFormatter()

    class _CaptureRunner:
        def execute_claimed_task(self, task_doc, guard=None):
            rec = logging.LogRecord("agentflow.test", logging.INFO, __file__, 1, "exec", (), None)
            seen_task_ids.append(json.loads(formatter.format(rec)).get("task_id"))
            return {"status": "completed", "result": "done", "step_count": 1}

    queue = MagicMock()
    queue.recover_expired.return_value = 0
    queue.claim_next.return_value = {
        "task_id": "task-ctx-99",
        "user_id": "user-1",
        "lease_token": "tok-1",
        "attempt_count": 1,
        "max_attempts": 3,
    }
    repo = MagicMock()
    repo.update.return_value = {"task_id": "task-ctx-99", "status": "completed"}

    worker = TaskWorker(queue=queue, repository=repo, runner=_CaptureRunner(), worker_id="w-ctx")
    assert worker.run_once() == "completed"
    assert seen_task_ids == ["task-ctx-99"]


def test_repository_get_system_metrics_calls_rpc():
    fake_db = MagicMock()
    fake_db.rpc.return_value.execute.return_value = MagicMock(data={"dead_letter_count": 2})
    repo = TaskRepository(db_provider=lambda: fake_db)
    assert repo.get_system_metrics() == {"dead_letter_count": 2}
    fake_db.rpc.assert_called_once_with("get_system_metrics", {})


# ---------- Outbox Retention Script ----------


def test_maintain_outbox_dry_run_and_apply(monkeypatch, capsys):
    sys.path.insert(0, str(SCRIPTS_DIR))
    import maintain_outbox

    fake_db = MagicMock()
    fake_db.rpc.return_value.execute.return_value = MagicMock(data=7)
    monkeypatch.setattr(maintain_outbox, "get_db", lambda: fake_db)
    monkeypatch.setattr(maintain_outbox, "close_client", lambda: None)
    monkeypatch.setattr(maintain_outbox, "count_eligible", lambda dest, days: 4)

    monkeypatch.setattr(sys, "argv", ["maintain_outbox.py", "--destination", "event_bus", "--older-than-days", "14"])
    assert maintain_outbox.main() == 0
    out = capsys.readouterr().out
    assert "[DRY-RUN]" in out and "eligible_rows=4" in out
    fake_db.rpc.assert_not_called()

    monkeypatch.setattr(
        sys,
        "argv",
        ["maintain_outbox.py", "--destination", "event_bus", "--older-than-days", "14", "--batch-size", "250", "--apply"],
    )
    assert maintain_outbox.main() == 0
    out = capsys.readouterr().out
    assert "[OK] Archived 7 row(s)" in out
    fake_db.rpc.assert_called_once_with(
        "archive_outbox_events",
        {"p_destination": "event_bus", "p_older_than_days": 14, "p_max_batch": 250},
    )


# ---------- Static SQL Security Checks for Migration 006 ----------


def test_migration_006_sql_security_and_safety():
    up_sql = _strip_sql_comments((MIGRATIONS_DIR / "006_observability_and_retention.up.sql").read_text(encoding="utf-8"))
    down_sql = _strip_sql_comments((MIGRATIONS_DIR / "006_observability_and_retention.down.sql").read_text(encoding="utf-8"))

    # No invalid schema-qualified special expressions
    for bad in ("pg_catalog.greatest", "pg_catalog.least", "pg_catalog.left", "pg_catalog.extract"):
        assert bad not in up_sql.lower(), f"Found invalid {bad} in migration 006"

    # RLS + strict grants on archive table
    assert "ALTER TABLE public.outbox_events_archive ENABLE ROW LEVEL SECURITY;" in up_sql
    assert "REVOKE ALL ON TABLE public.outbox_events_archive FROM PUBLIC, anon, authenticated;" in up_sql
    assert "GRANT ALL ON TABLE public.outbox_events_archive TO service_role;" in up_sql

    # SECURITY DEFINER + fixed search_path + service_role-only EXECUTE for both RPCs
    assert up_sql.count("SECURITY DEFINER") == 2
    assert up_sql.count("SET search_path = public, pg_temp") == 2
    assert "REVOKE ALL ON FUNCTION public.archive_outbox_events(text, integer, integer) FROM PUBLIC, anon, authenticated;" in up_sql
    assert "GRANT EXECUTE ON FUNCTION public.archive_outbox_events(text, integer, integer) TO service_role;" in up_sql
    assert "REVOKE ALL ON FUNCTION public.get_system_metrics() FROM PUBLIC, anon, authenticated;" in up_sql
    assert "GRANT EXECUTE ON FUNCTION public.get_system_metrics() TO service_role;" in up_sql

    # Never deletes audit history tables
    assert "DELETE FROM public.task_events" not in up_sql
    assert "DELETE FROM public.task_retry_history" not in up_sql

    # Down migration removes everything created in up
    assert "DROP FUNCTION IF EXISTS public.get_system_metrics();" in down_sql
    assert "DROP FUNCTION IF EXISTS public.archive_outbox_events(text, integer, integer);" in down_sql
    assert "DROP TABLE IF EXISTS public.outbox_events_archive;" in down_sql
