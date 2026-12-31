from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from typing import Any

from app.agent.runner import TaskRunner
from app.config import settings
from app.db import close_client, utc_now_iso
from app.infra.redis_client import RedisCircuitBreaker, RedisTaskLock, TaskCache, create_redis_client
from app.observability.logging import bind_log_context, configure_logging
from app.observability.metrics import MetricsRegistry
from app.observability.worker_health import WorkerHealthServer, is_worker_loop_healthy
from app.tasks.fencing import (
    ExecutionAbortError,
    ExecutionGuard,
    SingleInstanceLock,
    WorkerLockError,
)
from app.tasks.outbox import OutboxProcessor, PostgresOutboxStore
from app.tasks.queue import PostgresTaskQueue, TaskQueue
from app.tasks.repository import TaskRepository
from app.tasks.retry_policy import classify_failure, compute_backoff_seconds, compute_next_retry_at

logger = logging.getLogger("agentflow.worker")


def verify_worker_schema_ready(repository: TaskRepository) -> None:
    """Read-only fail-fast check that migrations 001..006 are present before worker polls.

    The worker intentionally requires atomic PostgreSQL RPCs (use_atomic_commit=True) and
    never falls back to non-atomic REST writes. Calling select(...).limit(0) and the
    read-only get_system_metrics() RPC verifies schema prerequisites without mutating rows.
    """
    try:
        db = repository._db()
        db.table("tasks").select("task_id,task_version,pending_decision,lease_token").limit(0).execute()
        metrics = repository.get_system_metrics()
        if not isinstance(metrics, dict):
            raise RuntimeError("get_system_metrics() returned an unexpected payload.")
    except Exception as exc:
        raise RuntimeError(
            "Worker startup aborted: required PostgreSQL schema/RPCs are missing or unreachable "
            f"({type(exc).__name__}). Apply migrations 001..006 in order before starting the worker "
            "(no REST fallback is performed). See backend/migrations/README.md."
        ) from exc


class TaskWorker:
    """Single-flight background worker that claims tasks atomically via Postgres RPCs
    and owns the local SQLite LangGraph checkpointer.

    Delivery model: at-least-once execution with fencing tokens (lease_token) +
    FencedCheckpointer + pre-invocation checkpoint inspection.
    """

    def __init__(
        self,
        queue: TaskQueue,
        repository: TaskRepository,
        runner: TaskRunner,
        worker_id: str | None = None,
        poll_interval_seconds: float | None = None,
        lease_seconds: int | None = None,
        heartbeat_interval_seconds: float | None = None,
        task_timeout_seconds: float | None = None,
        shutdown_grace_seconds: float | None = None,
        drain_seconds: float | None = None,
        retry_base_seconds: float | None = None,
        retry_max_seconds: float | None = None,
        shutdown_event: threading.Event | None = None,
        outbox_processor: OutboxProcessor | None = None,
        use_atomic_commit: bool = False,
        task_cache: TaskCache | None = None,
        redis_lock: RedisTaskLock | None = None,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self.queue = queue
        self.repo = repository
        self.runner = runner
        self.worker_id = worker_id or settings.worker_id
        self.poll_interval_seconds = (
            settings.worker_poll_interval_seconds
            if poll_interval_seconds is None
            else poll_interval_seconds
        )
        self.lease_seconds = (
            settings.worker_lease_seconds if lease_seconds is None else lease_seconds
        )
        self.heartbeat_interval_seconds = (
            settings.worker_heartbeat_interval_seconds
            if heartbeat_interval_seconds is None
            else heartbeat_interval_seconds
        )
        self.task_timeout_seconds = (
            settings.worker_task_timeout_seconds
            if task_timeout_seconds is None
            else task_timeout_seconds
        )
        self.shutdown_grace_seconds = (
            settings.worker_shutdown_grace_seconds
            if shutdown_grace_seconds is None
            else shutdown_grace_seconds
        )
        self.drain_seconds = (
            settings.worker_drain_seconds if drain_seconds is None else drain_seconds
        )
        self.retry_base_seconds = (
            settings.worker_retry_base_seconds
            if retry_base_seconds is None
            else retry_base_seconds
        )
        self.retry_max_seconds = (
            settings.worker_retry_max_seconds
            if retry_max_seconds is None
            else retry_max_seconds
        )
        self.shutdown_event = shutdown_event or threading.Event()
        self.outbox_processor = outbox_processor
        self.use_atomic_commit = use_atomic_commit
        self.task_cache = task_cache
        self.redis_lock = redis_lock
        self.metrics = metrics or MetricsRegistry()
        self.last_loop_monotonic = time.monotonic()
        self.in_flight = False
        self.fatal_stuck = False

    def health_status(self) -> tuple[bool, dict[str, Any]]:
        healthy, age = is_worker_loop_healthy(
            last_loop_monotonic=self.last_loop_monotonic,
            stale_after_seconds=settings.worker_stale_loop_seconds,
            fatal_stuck=self.fatal_stuck,
        )
        self.metrics.set_gauge("agentflow_worker_last_loop_age_seconds", age)
        self.metrics.set_gauge("agentflow_worker_in_flight", 1.0 if self.in_flight else 0.0)
        return healthy, {
            "status": "ok" if healthy else "unhealthy",
            "worker_id": self.worker_id,
            "last_loop_age_seconds": age,
            "in_flight": self.in_flight,
            "fatal_stuck": self.fatal_stuck,
        }

    def render_metrics(self) -> str:
        self.health_status()
        return self.metrics.render_prometheus()

    def _invalidate_cache(self, task_doc: dict[str, Any]) -> None:
        if self.task_cache is None:
            return
        self.task_cache.invalidate(task_doc.get("user_id"), task_doc["task_id"])

    def _safe_log(
        self,
        task_id: str,
        level: str,
        component: str,
        message: str,
        attempt_number: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        fn = getattr(self.repo, "append_execution_log", None)
        if not callable(fn):
            return
        try:
            fn(
                task_id=task_id,
                level=level,
                component=component,
                message=message,
                attempt_number=attempt_number,
                worker_id=self.worker_id,
                metadata=metadata,
            )
        except Exception:
            pass

    def request_shutdown(self) -> None:
        self.shutdown_event.set()

    def _fenced_update(
        self,
        task_id: str,
        lease_token: str,
        updates: dict[str, Any],
    ) -> tuple[bool, dict[str, Any] | None]:
        """Update task ONLY if (task_id, worker_id, lease_token, status='running') still matches."""
        updated = self.repo.update(
            task_id=task_id,
            updates=updates,
            expected_status="running",
            extra_eq={"worker_id": self.worker_id, "lease_token": lease_token},
        )
        return (updated is not None), updated

    def _classify_abort_miss(self, task_id: str) -> str:
        """Determine whether a lost lease was due to user cancellation or reclaim."""
        try:
            current = self.repo.get(task_id)
            if current and current.get("status") == "cancelled":
                return "cancelled"
        except Exception:
            pass
        return "lease_lost"

    def _schedule_retry_or_fail(
        self,
        task_doc: dict[str, Any],
        lease_token: str,
        error_msg: str,
        failure_type: str,
    ) -> str:
        task_id = task_doc["task_id"]
        attempt = int(task_doc.get("attempt_count") or 1)
        max_attempts = int(task_doc.get("max_attempts") or settings.worker_max_attempts)
        now = utc_now_iso()

        cleared_lease = {
            "worker_id": None,
            "lease_token": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
        }

        if failure_type in ("transient", "timeout") and attempt < max_attempts:
            backoff_seconds = compute_backoff_seconds(
                attempt=attempt,
                base_seconds=self.retry_base_seconds,
                max_seconds=self.retry_max_seconds,
            )
            next_retry_at = compute_next_retry_at(
                attempt=attempt,
                base_seconds=backoff_seconds,
                max_seconds=backoff_seconds,
                jitter_ratio=0.0,
            )
            retry_updates = {
                **cleared_lease,
                "status": "retrying",
                "failure_type": failure_type,
                "last_error": error_msg[:500],
                "error": error_msg[:500],
                "next_retry_at": next_retry_at,
                "updated_at": now,
            }
            if self.use_atomic_commit:
                ok = self.repo.commit_task_transition_atomic(
                    task_id=task_id,
                    worker_id=self.worker_id,
                    lease_token=lease_token,
                    updates=retry_updates,
                    event_type="task.retrying",
                    event_payload={"attempt_number": attempt, "failure_type": failure_type, "retry_kind": "automatic"},
                    draft_payload=None,
                    retry_record={
                        "attempt_number": attempt,
                        "retry_kind": "automatic",
                        "failure_type": failure_type,
                        "error_message": error_msg[:500],
                        "backoff_seconds": backoff_seconds,
                        "next_retry_at": next_retry_at,
                    },
                )
            else:
                ok, _ = self._fenced_update(task_id, lease_token, retry_updates)
            if not ok:
                return self._classify_abort_miss(task_id)
            self._invalidate_cache(task_doc)
            self._safe_log(
                task_id,
                "warning",
                "worker",
                f"Scheduled automatic retry (attempt {attempt}/{max_attempts}, type={failure_type}).",
                attempt_number=attempt,
                metadata={"backoff_seconds": backoff_seconds, "next_retry_at": next_retry_at},
            )
            logger.warning(
                "Task %s scheduled for retry (attempt %s/%s, type=%s, next_retry_at=%s).",
                task_id,
                attempt,
                max_attempts,
                failure_type,
                next_retry_at,
            )
            return "retrying"

        fail_updates = {
            **cleared_lease,
            "status": "failed",
            "failure_type": failure_type,
            "last_error": error_msg[:500],
            "error": error_msg[:500],
            "result": f"Task could not be completed: {error_msg[:500]}",
            "next_retry_at": None,
            "completed_at": now,
            "updated_at": now,
        }
        if self.use_atomic_commit:
            ok = self.repo.commit_task_transition_atomic(
                task_id=task_id,
                worker_id=self.worker_id,
                lease_token=lease_token,
                updates=fail_updates,
                event_type="task.failed",
                event_payload={"attempt_number": attempt, "failure_type": failure_type},
                draft_payload=None,
                retry_record={
                    "attempt_number": attempt,
                    "retry_kind": "terminal",
                    "failure_type": failure_type,
                    "error_message": error_msg[:500],
                    "backoff_seconds": None,
                    "next_retry_at": None,
                },
            )
        else:
            ok, _ = self._fenced_update(task_id, lease_token, fail_updates)
        if not ok:
            return self._classify_abort_miss(task_id)
        self._invalidate_cache(task_doc)
        self._safe_log(
            task_id,
            "error",
            "worker",
            f"Task failed permanently (attempt {attempt}/{max_attempts}, type={failure_type}).",
            attempt_number=attempt,
        )
        logger.error(
            "Task %s failed permanently (attempt %s/%s, type=%s): %s",
            task_id,
            attempt,
            max_attempts,
            failure_type,
            error_msg,
        )
        return "failed"

    def _run_heartbeat(
        self,
        task_id: str,
        lease_token: str,
        guard: ExecutionGuard,
        stop_event: threading.Event,
        advisory_lock_token: str | None = None,
    ) -> None:
        with bind_log_context(task_id=task_id, worker_id=self.worker_id):
            self._run_heartbeat_loop(
                task_id=task_id,
                lease_token=lease_token,
                guard=guard,
                stop_event=stop_event,
                advisory_lock_token=advisory_lock_token,
            )

    def _run_heartbeat_loop(
        self,
        task_id: str,
        lease_token: str,
        guard: ExecutionGuard,
        stop_event: threading.Event,
        advisory_lock_token: str | None = None,
    ) -> None:
        while not stop_event.wait(timeout=self.heartbeat_interval_seconds):
            # 1. Authoritative PostgreSQL lease renewal FIRST.
            try:
                renewed = self.queue.renew_lease(
                    task_id=task_id,
                    worker_id=self.worker_id,
                    lease_token=lease_token,
                    lease_seconds=self.lease_seconds,
                )
            except Exception as exc:
                logger.warning(
                    "Heartbeat error for task %s (%s); will retry before lease expiry.",
                    task_id,
                    type(exc).__name__,
                )
                continue

            if not renewed:
                miss_reason = self._classify_abort_miss(task_id)
                if miss_reason == "cancelled":
                    logger.info("Task %s cancelled by user; aborting execution.", task_id)
                    guard.trigger_cancelled()
                else:
                    logger.warning(
                        "Lost lease for task %s (worker=%s); fencing execution & SQLite writes.",
                        task_id,
                        self.worker_id,
                    )
                    guard.trigger_lease_lost()
                return

            # 2. Independently renew strictly advisory Redis lock (never authoritative).
            if self.redis_lock is not None and advisory_lock_token is not None:
                self.redis_lock.renew(task_id, advisory_lock_token, self.lease_seconds)

    def reconcile_draft_audit(self, limit: int = 20) -> int:
        """Reconcile email_drafts stuck in 'pending_approval' after a mid-commit worker crash.

        Why this is durable (no reliance on in-memory dicts):
        - public.email_drafts keeps the original draft payload (recipients, subject, body)
          even after public.tasks.pending_draft is cleared to NULL on rejection.
        - public.tasks durably holds the terminal status ('approved' / 'completed' / 'rejected')
          and approval_note.
        - If email_drafts is somehow missing a draft for a task whose checkpoint exists,
          TaskRunner.recover_draft_from_checkpoint_history() recovers it from SQLite history.
        """
        list_fn = getattr(self.repo, "list_pending_audit_drafts", None)
        if not callable(list_fn):
            return 0

        reconciled = 0
        for draft in list_fn(limit=limit):
            task_id = draft.get("task_id")
            if not task_id:
                continue
            task = self.repo.get(task_id)
            if not task:
                continue
            t_status = str(task.get("status") or "")
            target_draft_status: str | None = None
            if t_status == "rejected":
                target_draft_status = "rejected"
            elif t_status == "completed" and (
                task.get("pending_decision") == "approved"
                or (isinstance(task.get("pending_draft"), dict) and task["pending_draft"].get("status") == "approved")
            ):
                target_draft_status = "approved"
            if target_draft_status is None:
                continue

            updated_draft = dict(draft)
            updated_draft["status"] = target_draft_status
            if task.get("approval_note") is not None:
                updated_draft["note"] = task.get("approval_note")
            updated_draft["updated_at"] = utc_now_iso()
            self.repo.upsert_draft(updated_draft)
            reconciled += 1
            logger.info(
                "Reconciled draft %s for task %s -> '%s'.",
                updated_draft.get("draft_id"),
                task_id,
                target_draft_status,
            )
        return reconciled

    def run_once(self) -> str:
        """Recover exhausted leases, process internal outbox, claim up to one task, and run it safely."""
        if self.fatal_stuck or self.shutdown_event.is_set():
            return "idle"

        if self.outbox_processor is not None:
            try:
                ob_stats = self.outbox_processor.process_once()
                if ob_stats.get("delivered"):
                    self.metrics.inc("agentflow_outbox_delivered_total", ob_stats["delivered"])
                if ob_stats.get("failed"):
                    self.metrics.inc("agentflow_outbox_failed_total", ob_stats["failed"])
                if ob_stats.get("dead_letter") or ob_stats.get("recovered_dlq"):
                    self.metrics.inc(
                        "agentflow_outbox_dead_letter_total",
                        ob_stats.get("dead_letter", 0) + ob_stats.get("recovered_dlq", 0),
                    )
            except Exception as exc:
                logger.warning("Outbox processing failed (%s).", type(exc).__name__)

        try:
            self.reconcile_draft_audit()
        except Exception as exc:
            logger.warning("Draft audit reconciliation failed (%s).", type(exc).__name__)

        try:
            recovered = self.queue.recover_expired()
            if recovered:
                self.metrics.inc("agentflow_leases_recovered_total", recovered)
                logger.warning("Marked %s exhausted task(s) as failed.", recovered)
        except Exception as exc:
            logger.warning("Expired-lease sweep failed (%s).", type(exc).__name__)

        task_doc = self.queue.claim_next(
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
        )
        if not task_doc:
            return "idle"

        task_id = task_doc["task_id"]
        with bind_log_context(task_id=task_id):
            return self._execute_claimed_task_doc(task_doc)

    def _execute_claimed_task_doc(self, task_doc: dict[str, Any]) -> str:
        task_id = task_doc["task_id"]
        lease_token = str(task_doc.get("lease_token") or "")
        self.metrics.inc("agentflow_tasks_claimed_total")
        self.in_flight = True
        run_t0 = time.perf_counter()
        # Invalidate cached pre-claim state now that PG transition to 'running' committed.
        self._invalidate_cache(task_doc)
        # Acquire strictly advisory Redis lock after authoritative PG claim.
        advisory_lock_token: str | None = None
        if self.redis_lock is not None:
            advisory_lock_token = self.redis_lock.acquire(task_id, self.lease_seconds)

        logger.info(
            "Claimed task %s (attempt %s/%s, worker=%s).",
            task_id,
            task_doc.get("attempt_count"),
            task_doc.get("max_attempts"),
            self.worker_id,
        )

        guard = ExecutionGuard()
        exec_done = threading.Event()
        stop_hb = threading.Event()
        outcome_box: dict[str, Any] = {"result": None, "error": None}

        def _exec_target() -> None:
            try:
                with bind_log_context(task_id=task_id, worker_id=self.worker_id):
                    outcome_box["result"] = self.runner.execute_claimed_task(task_doc, guard=guard)
            except BaseException as exc:  # noqa: BLE001
                outcome_box["error"] = exc
            finally:
                exec_done.set()

        exec_thread = threading.Thread(target=_exec_target, name=f"exec-{task_id}", daemon=True)
        hb_thread = threading.Thread(
            target=self._run_heartbeat,
            args=(task_id, lease_token, guard, stop_hb, advisory_lock_token),
            name=f"hb-{task_id}",
            daemon=True,
        )

        deadline = time.monotonic() + self.task_timeout_seconds
        shutdown_deadline: float | None = None

        exec_thread.start()
        hb_thread.start()

        try:
            while not exec_done.wait(timeout=0.05):
                if guard.is_aborted:
                    break
                now_mono = time.monotonic()
                if now_mono >= deadline:
                    logger.warning(
                        "Task %s reached timeout (%.1fs); requesting cooperative abort.",
                        task_id,
                        self.task_timeout_seconds,
                    )
                    guard.trigger_timeout()
                    break
                if self.shutdown_event.is_set():
                    if shutdown_deadline is None:
                        shutdown_deadline = now_mono + self.shutdown_grace_seconds
                        logger.info(
                            "Shutdown requested; waiting up to %.1fs for task %s to finish.",
                            self.shutdown_grace_seconds,
                            task_id,
                        )
                    elif now_mono >= shutdown_deadline:
                        logger.info(
                            "Shutdown grace expired for task %s; requesting cooperative abort.",
                            task_id,
                        )
                        guard.trigger_shutdown()
                        break

            # Wait briefly for the execution thread to actually unwind before touching lease state.
            if not exec_done.is_set():
                exec_done.wait(timeout=self.drain_seconds)
            exec_thread.join(timeout=0.05)

            # SAFETY INVARIANT: Never release a lease or claim another task while the previous
            # execution thread is still alive. Exit the worker process so the OS terminates the
            # stuck thread cleanly before lease expiry allows recovery.
            if exec_thread.is_alive():
                self.fatal_stuck = True
                logger.critical(
                    "Task %s execution did not exit within drain window (%.1fs) after '%s'. "
                    "Refusing to release lease or start new tasks; worker must exit.",
                    task_id,
                    self.drain_seconds,
                    guard.reason,
                )
                return "stuck_exit"
        finally:
            self.in_flight = False
            self.last_loop_monotonic = time.monotonic()
            stop_hb.set()
            hb_thread.join(timeout=1.0)
            # Only release advisory Redis lock if execution actually stopped (not on fatal_stuck).
            if not self.fatal_stuck and self.redis_lock is not None and advisory_lock_token is not None:
                self.redis_lock.release(task_id, advisory_lock_token)

        exec_ms = round((time.perf_counter() - run_t0) * 1000.0, 2)
        self.metrics.observe_ms("agentflow_task_execution_duration_ms", exec_ms)

        # Execution thread is now guaranteed terminated. Decide final state strictly using guard + DB fence.
        if guard.reason == "cancelled":
            self.metrics.inc("agentflow_tasks_cancelled_total")
            logger.info("Task %s stopped due to cancellation; status left unchanged.", task_id)
            return "cancelled"

        if guard.reason == "lease_lost":
            self.metrics.inc("agentflow_lease_losses_total")
            logger.warning("Task %s stopped due to lost lease; status left unchanged.", task_id)
            return "lease_lost"

        if guard.reason == "shutdown":
            released = self.queue.release_lease(
                task_id=task_id,
                worker_id=self.worker_id,
                lease_token=lease_token,
                reason="Worker shutting down gracefully",
            )
            if released:
                self.metrics.inc("agentflow_tasks_released_total")
                self._invalidate_cache(task_doc)
            logger.info(
                "Graceful shutdown lease release for task %s: released=%s.",
                task_id,
                released,
            )
            return "released" if released else self._classify_abort_miss(task_id)

        if guard.reason == "timeout":
            return self._schedule_retry_or_fail(
                task_doc=task_doc,
                lease_token=lease_token,
                error_msg=f"Task execution timed out after {self.task_timeout_seconds:.1f}s.",
                failure_type="timeout",
            )

        exec_err = outcome_box["error"]
        if exec_err is not None:
            if isinstance(exec_err, ExecutionAbortError):
                return self._classify_abort_miss(task_id)
            ftype = classify_failure(exc=exec_err if isinstance(exec_err, Exception) else None)
            return self._schedule_retry_or_fail(
                task_doc=task_doc,
                lease_token=lease_token,
                error_msg=f"Worker execution failed ({type(exec_err).__name__}).",
                failure_type=ftype,
            )

        result_doc: dict[str, Any] = dict(outcome_box["result"] or {})
        draft_to_persist = result_doc.pop("_draft_to_persist", None)
        if draft_to_persist is None:
            draft_to_persist = result_doc.get("pending_draft")

        final_status = str(result_doc.get("status") or "failed")
        if final_status == "failed":
            err_text = str(result_doc.get("error") or "Task failed.")
            return self._schedule_retry_or_fail(
                task_doc=task_doc,
                lease_token=lease_token,
                error_msg=err_text,
                failure_type=classify_failure(error_text=err_text),
            )

        now = utc_now_iso()
        updates: dict[str, Any] = {
            "status": final_status,
            "plan": result_doc.get("plan") or [],
            "steps": result_doc.get("steps") or [],
            "tool_calls": result_doc.get("tool_calls") or [],
            "pending_draft": result_doc.get("pending_draft"),
            "result": result_doc.get("result"),
            "error": result_doc.get("error"),
            "step_count": int(result_doc.get("step_count") or 0),
            "worker_id": None,
            "lease_token": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
            "next_retry_at": None,
            "failure_type": None,
            "last_error": None,
            "updated_at": now,
        }
        if final_status in ("completed", "rejected"):
            updates["completed_at"] = now

        # When atomic commit RPC is enabled, task update + task_events + outbox_events
        # (including full self-contained draft.audit_upsert payload) commit in ONE PG transaction.
        if self.use_atomic_commit:
            ok = self.repo.commit_task_transition_atomic(
                task_id=task_id,
                worker_id=self.worker_id,
                lease_token=lease_token,
                updates=updates,
                event_type=f"task.{final_status}",
                event_payload={
                    "attempt_number": int(task_doc.get("attempt_count") or 0),
                    "step_count": int(result_doc.get("step_count") or 0),
                    "has_draft": bool(draft_to_persist),
                },
                draft_payload=draft_to_persist,
                retry_record=None,
            )
            if not ok:
                miss = self._classify_abort_miss(task_id)
                logger.warning(
                    "Atomic fenced completion rejected for task %s (reason=%s).",
                    task_id,
                    miss,
                )
                return miss
            self._safe_log(
                task_id,
                "info",
                "worker",
                f"Committed task status '{final_status}' atomically with outbox event(s).",
                attempt_number=int(task_doc.get("attempt_count") or 0),
            )
            # Drain internal_draft_audit immediately as a low-latency fast path; if this fails or
            # the worker crashes right here, the outbox row remains durably queued for recovery.
            if draft_to_persist and self.outbox_processor is not None:
                try:
                    self.outbox_processor.process_once()
                except Exception as exc:
                    logger.warning("Immediate outbox drain failed (%s); will retry.", type(exc).__name__)
        else:
            # Fenced UPDATE on public.tasks FIRST: if cancelled or lease reclaimed, 0 rows update
            # and we do NOT write to email_drafts either.
            ok, _ = self._fenced_update(task_id, lease_token, updates)
            if not ok:
                miss = self._classify_abort_miss(task_id)
                logger.warning(
                    "Fenced completion rejected for task %s (reason=%s); skipping draft upsert.",
                    task_id,
                    miss,
                )
                return miss

            if draft_to_persist:
                try:
                    self.repo.upsert_draft(draft_to_persist)
                except Exception as exc:
                    logger.warning(
                        "Draft upsert failed for %s (%s); draft state remains consistent in public.tasks.",
                        draft_to_persist.get("draft_id"),
                        type(exc).__name__,
                    )

        self._invalidate_cache(task_doc)
        self.metrics.inc("agentflow_tasks_finished_total", status=final_status)
        logger.info("Task %s finished with status '%s'.", task_id, final_status)
        return final_status

    def run_forever(self) -> int:
        logger.info(
            "AgentFlow worker started (worker_id=%s, checkpoint_db=%s, lease=%ss, timeout=%ss).",
            self.worker_id,
            settings.checkpoint_db_path,
            self.lease_seconds,
            self.task_timeout_seconds,
        )
        with bind_log_context(worker_id=self.worker_id):
            while not self.shutdown_event.is_set():
                self.last_loop_monotonic = time.monotonic()
                try:
                    outcome = self.run_once()
                    self.last_loop_monotonic = time.monotonic()
                    if outcome == "stuck_exit":
                        return 1
                    if outcome == "idle":
                        self.shutdown_event.wait(timeout=self.poll_interval_seconds)
                except Exception as exc:
                    logger.exception("Worker loop error (%s); backing off briefly.", type(exc).__name__)
                    self.shutdown_event.wait(timeout=self.poll_interval_seconds)
        logger.info("AgentFlow worker stopped cleanly (worker_id=%s).", self.worker_id)
        return 0


def main() -> int:
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)

    lock_path = settings.checkpoint_db_path.with_suffix(settings.checkpoint_db_path.suffix + ".lock")
    lock = SingleInstanceLock(lock_path)
    try:
        lock.acquire()
    except WorkerLockError as exc:
        logger.error("%s", exc)
        return 2

    runner = TaskRunner(enable_checkpointer=True)
    repository = TaskRepository()
    try:
        verify_worker_schema_ready(repository)
    except RuntimeError as exc:
        logger.error("%s", exc)
        runner.close()
        close_client()
        lock.release()
        return 3

    worker_id = settings.worker_id
    redis_client = create_redis_client()
    redis_breaker = RedisCircuitBreaker(
        threshold=settings.redis_circuit_breaker_threshold,
        cooldown_seconds=settings.redis_circuit_breaker_cooldown_seconds,
    )
    worker = TaskWorker(
        queue=PostgresTaskQueue(),
        repository=repository,
        runner=runner,
        worker_id=worker_id,
        outbox_processor=OutboxProcessor(
            store=PostgresOutboxStore(),
            worker_id=worker_id,
            lease_seconds=settings.worker_lease_seconds,
            retry_base_seconds=settings.worker_retry_base_seconds,
            retry_max_seconds=settings.worker_retry_max_seconds,
        ),
        use_atomic_commit=True,
        task_cache=TaskCache(client=redis_client, breaker=redis_breaker),
        redis_lock=RedisTaskLock(client=redis_client, breaker=redis_breaker),
    )

    health_server: WorkerHealthServer | None = None
    if settings.worker_health_port > 0:
        health_server = WorkerHealthServer(
            host=settings.worker_health_host,
            port=settings.worker_health_port,
            status_fn=worker.health_status,
            metrics_fn=worker.render_metrics,
        )
        bound_port = health_server.start()
        logger.info("Worker health/metrics server listening on %s:%s.", settings.worker_health_host, bound_port)

    def _handle_signal(signum, _frame) -> None:
        logger.info("Received signal %s; initiating graceful shutdown.", signum)
        worker.request_shutdown()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)
    if hasattr(signal, "SIGBREAK"):
        # Windows graceful shutdown for subprocesses created with CREATE_NEW_PROCESS_GROUP
        # (Popen.terminate() invokes TerminateProcess and bypasses Python signal handlers).
        signal.signal(signal.SIGBREAK, _handle_signal)

    exit_code = 0
    try:
        exit_code = worker.run_forever()
        if worker.fatal_stuck:
            logger.critical(
                "Exiting immediately via os._exit(1) so OS terminates stuck execution thread safely "
                "without closing SQLite underneath it."
            )
            sys.stdout.flush()
            sys.stderr.flush()
            logging.shutdown()
            os._exit(1)
        return exit_code
    finally:
        if not worker.fatal_stuck:
            if health_server is not None:
                health_server.stop()
            runner.close()
            close_client()
            lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
