from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver


class ExecutionAbortError(RuntimeError):
    """Base error raised when a running task must stop before doing more work or writing checkpoints."""


class LeaseLostError(ExecutionAbortError):
    """Raised when the worker no longer holds the task's active lease token."""


class TaskCancelledError(ExecutionAbortError):
    """Raised when the user cancelled the task while it was executing."""


class TaskTimeoutError(ExecutionAbortError):
    """Raised when task execution exceeds the configured timeout."""


class ShutdownRequestedError(ExecutionAbortError):
    """Raised when the worker is shutting down gracefully and must abort cooperatively."""


class WorkerLockError(RuntimeError):
    """Raised when another worker process already holds the exclusive SQLite checkpoint lock."""


class ExecutionGuard:
    """Thread-safe cooperative fence shared across heartbeat thread, graph nodes, and checkpointer.

    Why this matters:
    Supabase lease_token checks only fence PostgreSQL updates. They CANNOT prevent a stale worker
    from continuing LangGraph execution or writing to local checkpoints.sqlite. ExecutionGuard
    pairs with FencedCheckpointer so lease loss, cancellation, timeout, or shutdown immediately
    block further checkpoint writes and node transitions.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._event = threading.Event()

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    @property
    def is_aborted(self) -> bool:
        return self._event.is_set()

    def trigger(self, reason: str) -> None:
        """Record the first abort reason (first-writer-wins so root cause is preserved)."""
        with self._lock:
            if self._reason is None:
                self._reason = reason
                self._event.set()

    def trigger_lease_lost(self) -> None:
        self.trigger("lease_lost")

    def trigger_cancelled(self) -> None:
        self.trigger("cancelled")

    def trigger_timeout(self) -> None:
        self.trigger("timeout")

    def trigger_shutdown(self) -> None:
        self.trigger("shutdown")

    def check(self) -> None:
        """Raise the matching ExecutionAbortError if execution has been fenced off."""
        reason = self.reason
        if reason is None:
            return
        if reason == "cancelled":
            raise TaskCancelledError("Task was cancelled during execution.")
        if reason == "timeout":
            raise TaskTimeoutError("Task execution exceeded configured timeout.")
        if reason == "shutdown":
            raise ShutdownRequestedError("Worker is shutting down gracefully.")
        raise LeaseLostError("Worker lost task lease; aborting to avoid stale writes.")


class FencedCheckpointer(BaseCheckpointSaver):
    """Wraps a LangGraph checkpointer and checks ExecutionGuard before every write.

    Prevents a worker that lost its lease (or was cancelled/timed out/shutting down) from
    appending or mutating checkpoints in SQLite.
    """

    def __init__(self, inner: BaseCheckpointSaver, guard: ExecutionGuard) -> None:
        super().__init__(serde=inner.serde)
        self._inner = inner
        self._guard = guard

    def get_tuple(self, config):
        return self._inner.get_tuple(config)

    def list(self, config, *, filter=None, before=None, limit=None):
        return self._inner.list(config, filter=filter, before=before, limit=limit)

    def put(self, config, checkpoint, metadata, new_versions):
        self._guard.check()
        return self._inner.put(config, checkpoint, metadata, new_versions)

    def put_writes(self, config, writes, task_id, task_path=""):
        self._guard.check()
        return self._inner.put_writes(config, writes, task_id, task_path)

    def delete_thread(self, thread_id: str) -> None:
        self._guard.check()
        return self._inner.delete_thread(thread_id)

    def get_next_version(self, current: str | None, channel: Any) -> str:
        return self._inner.get_next_version(current, channel)

    async def aget_tuple(self, config):
        return await self._inner.aget_tuple(config)

    async def alist(self, config, *, filter=None, before=None, limit=None):
        async for item in self._inner.alist(config, filter=filter, before=before, limit=limit):
            yield item

    async def aput(self, config, checkpoint, metadata, new_versions):
        self._guard.check()
        return await self._inner.aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        self._guard.check()
        return await self._inner.aput_writes(config, writes, task_id, task_path)


class SingleInstanceLock:
    """OS-level non-blocking exclusive file lock ensuring only one worker owns checkpoints.sqlite."""

    def __init__(self, lock_path: Path | str) -> None:
        self.lock_path = Path(lock_path)
        self._fh = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fh = fh
        except OSError as exc:
            fh.close()
            raise WorkerLockError(
                f"Another worker process already holds the checkpoint lock at {self.lock_path}."
            ) from exc

    def release(self) -> None:
        if self._fh is None:
            return
        fh = self._fh
        self._fh = None
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fh.close()

    def __enter__(self) -> "SingleInstanceLock":
        self.acquire()
        return self

    def __exit__(self, *_args) -> None:
        self.release()
