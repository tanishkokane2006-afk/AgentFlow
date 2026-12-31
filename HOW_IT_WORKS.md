# How AgentFlow Works

This guide explains the **actual current architecture** of AgentFlow (Phases 1–12E), points to exact files and functions, walks through one complete asynchronous task lifecycle, and includes interview questions grounded in real implementation trade-offs.

For quick setup, API endpoints, configuration defaults, and validation status, see [README.md](README.md). For migration apply/rollback order, see [backend/migrations/README.md](backend/migrations/README.md).

---

## 1. Process Architecture (API vs. Worker)

AgentFlow separates request intake from durable LLM/tool execution across two independent processes:

1. **FastAPI API (`backend/app/main.py`):** Stateless HTTP process. Authenticates users via Supabase Auth JWTs, validates inputs with Pydantic (`backend/app/schemas.py`), persists tasks (`pending` → `queued`), returns **`HTTP 202 Accepted`**, serves keyset-paginated task lists and audit tabs, and records human approval/rejection decisions. It **never** opens or mounts `checkpoints.sqlite` (`API_ENABLE_CHECKPOINTER=false`).
2. **Background Worker (`backend/app/worker.py`):** Single-instance durable process guarded by an OS-level `SingleInstanceLock` (`fcntl.flock` / `msvcrt.locking` in `backend/app/tasks/fencing.py`). Sole owner of `checkpoints.sqlite` (`/data/checkpoints.sqlite` in Docker). Runs `verify_worker_schema_ready()` read-only at startup and fails fast with exit code **`3`** if migrations `001`–`006` are missing (zero non-atomic REST fallback).
3. **PostgreSQL 17 (Supabase):** Authoritative source of truth for tasks, leases, drafts, lifecycle events, diagnostic logs, retry history, and the transactional outbox.
4. **Optional Redis 7 (`backend/app/infra/redis_client.py`):** Disabled by default (`REDIS_ENABLED=false`). When enabled, provides fail-open task-status caching and strictly advisory locks. Redis outages never block startup or mark `/readyz` unhealthy.
5. **React 18 + Vite 5 UI (`frontend/src/`):** Talks exclusively to FastAPI over HTTP JSON with Bearer JWTs (zero direct Supabase SDK calls in the browser). Polls task status with adaptive backoff (`useTaskPolling`), handles cursor pagination (`usePagedResource`), and displays Events / Logs / Retries audit tabs (`TaskAuditPanel`).

---

## 2. Authentication & Task Ownership

- **Client isolation (`backend/app/db.py`):** `get_client()` returns a backend-only singleton Supabase client initialized with `SUPABASE_URL` + `SUPABASE_SECRET_KEY` (never exposed to the browser). Auth routes (`/auth/signup`, `/auth/login`, and JWT verification in `backend/app/auth.py`) always use a fresh `create_auth_client()` so `supabase-py` never mutates the singleton DB client's `Authorization` header.
- **Authorization:** Every `/tasks*` endpoint requires `get_current_user` (Supabase Auth `get_user(token)`). Repository reads, updates, cancellations, retries, approvals, and audit queries filter strictly by `user_id` (`404` on cross-account access).
- **Database security:** All 9 `public` tables have Row Level Security (RLS) enabled (`FORCE` disabled, 0 public policies) with `PUBLIC`, `anon`, and `authenticated` revoked and `service_role` granted exact least-privilege access. All 15 RPCs use `SECURITY DEFINER`, fixed `search_path = public, pg_temp`, and `service_role`-only `EXECUTE` grants.
- **Pagination cursor safety (`backend/app/tasks/pagination.py`):** Keyset cursors validate `task_id` (`^[A-Za-z0-9_-]{1,128}$`), `event_id` (canonical UUID), integer IDs, and UTC ISO-8601 timestamps before constructing PostgREST filters.

---

## 3. Asynchronous Task Lifecycle & State Machine

Defined in `backend/app/tasks/state_machine.py` and persisted in `public.tasks` (constraint `tasks_status_check`):

- **Statuses:** `pending`, `queued`, `running`, `awaiting_approval`, `retrying`, `completed`, `rejected`, `failed`, `cancelled`.
- **Submission (`POST /tasks`):** Supports `Idempotency-Key` (`X-Idempotent-Replay: true` on replay via unique index `uq_tasks_user_idempotency`). With `API_USE_ATOMIC_RPCS=true`, `create_task_with_outbox` creates the task, `task_events`, and `event_bus` outbox row atomically.
- **Claiming (`claim_next_task` RPC):** Picks one runnable task (`queued`, due `retrying`, or expired `running` lease) enforcing **`attempt_count < max_attempts`** via `FOR UPDATE SKIP LOCKED`. Issues a fresh UUID `lease_token`, sets `lease_expires_at`, and increments `attempt_count`.
- **Retries (`backend/app/tasks/retry_policy.py`):** Failures classify into `transient`, `timeout`, or `permanent`. Only `transient`/`timeout` below `max_attempts` enter `retrying` with bounded exponential backoff + jitter. Graceful shutdown releases leases via `release_task_lease` and decrements `attempt_count` so shutdowns do **not** consume retry budget or pollute `task_retry_history`.
- **Cancellation:** `POST /tasks/{id}/cancel` transitions active/waiting tasks to `cancelled`. If a cancelled task already holds a `pending_decision`, ordinary `POST /tasks/{id}/retry` returns **`HTTP 409`** so an old approval decision is never silently resumed.

---

## 4. Fencing, Heartbeats, Timeouts & Shutdown

Database fencing alone cannot stop a stale Python thread from mutating local SQLite. AgentFlow layers three defenses:

1. **Database lease fencing:** Every `renew_task_lease`, `release_task_lease`, `commit_task_transition`, and fallback fenced update requires `(task_id, worker_id, lease_token, status='running')`.
2. **Cooperative execution & SQLite fencing (`backend/app/tasks/fencing.py`):** A heartbeat thread renews the PostgreSQL lease every `WORKER_HEARTBEAT_INTERVAL_SECONDS` (and independently renews the advisory Redis lock). If renewal fails because of cancellation or lease loss—or if timeout/shutdown triggers—`ExecutionGuard` flips state and `FencedCheckpointer` blocks all subsequent SQLite `put`, `put_writes`, and `delete_thread` calls.
3. **Stuck-thread safety invariant:** If an execution thread ignores cooperative abort and remains alive past `WORKER_DRAIN_SECONDS`, the worker refuses to release the lease or claim another task and exits immediately via **`os._exit(1)`** so the OS terminates the stuck thread before lease expiry enables recovery.
4. **Graceful shutdown:** `backend/app/worker.py` registers `SIGINT`, `SIGTERM`, and Windows `SIGBREAK` (`CREATE_NEW_PROCESS_GROUP` + `signal.CTRL_BREAK_EVENT`) to the same idempotent shutdown handler.

**Delivery guarantee:** **At-least-once execution** (never claimed as exactly-once). A crash *after* a committed LangGraph checkpoint recovers without repeating checkpointed work; a crash *before* checkpoint commit may re-run an LLM/tool call on retry.

---

## 5. LangGraph Orchestration & Exact Four Tools

State schema lives in `backend/app/agent/state.py`; graph builder lives in `backend/app/agent/graph.py`:

```text
START -> route_intent -> plan -> agent -> (tools | router_nudge | respond) -> END
tools -> (approval_gate | agent)
approval_gate --[interrupt / Command(resume=...)]--> respond
```

- **Intent router (`backend/app/agent/router.py`):** Zero-LLM-call regex classifier (`lookup`, `document`, `email`, `lookup_and_email`, `refusal_write`, `general`). Bounded `router_nudge` retries remind the 3B model when a required tool is skipped (`MAX_ROUTER_RETRIES=2`) or `db_query` returns 0 rows (`MAX_EMPTY_RESULT_RETRIES=1`).
- **Four allowlisted tools:**
  1. **`db_query` (`backend/app/tools/db_query.py`):** Read-only queries on `candidates` and `job_postings` via parameterized PostgREST SDK calls. Enforces allowlisted tables/columns/enums/operators (`$gt`, `$gte`, `$lt`, `$lte`, `$eq`, `$ne`, `$in`, `$nin`, `$regex`, `$options`), safe regex checks, `Decimal` → `float` normalization, and hard cap `25` rows.
  2. **`document_search` (`backend/app/tools/document_search.py`):** Semantic cosine-similarity search over 5 seeded policy/FAQ documents embedded via Ollama `nomic-embed-text` (`POST /api/embeddings`). Validates stored `embedding_model` metadata (backward-compatible when absent), dimension match, and finite numbers (rejecting `NaN`/`Inf`). Missing store returns an actionable `ok: false` error without crashing the worker.
  3. **`email_draft` (`backend/app/tools/email_draft.py`):** Validates recipients, subject, and body (rejecting placeholders like `<email_from_db_query_result>`). **Draft only**—no SMTP or mail-sending library exists anywhere in the repo.
  4. **`rest_api_call` (`backend/app/tools/rest_api.py`):** Read-only HTTP `GET` strictly restricted to `REST_API_ALLOWLIST` (exact scheme/host/port/path-prefix match, blocks embedded credentials and redirects, timeout clamped `1–15s`, `16 KB` cap).

---

## 6. Persistent Checkpoints & Human Approval

- **Checkpointer (`backend/app/agent/runner.py`):** Worker opens `SqliteSaver` (`checkpoints.sqlite`) keyed by `thread_id = task_id`. Paused approvals survive worker restarts.
- **Pause:** When `email_draft` succeeds, `approval_gate_node` calls LangGraph `interrupt(...)`, transitioning the task to `awaiting_approval` and releasing worker resources.
- **Decision (`POST /tasks/{id}/approve` or `/reject`):** API validates ownership/state, records `pending_decision`, `approval_note`, and optional `approval_idempotency_key`, re-queues the task, and returns **`202 Accepted`**.
- **Resume (worker):** Worker resumes the exact existing checkpoint via `Command(resume={"decision": ..., "note": ...})` without restarting `plan` or `agent`.
- **Deterministic finalization (Phase 11B):** `route_after_approval` always routes directly to `respond_node` for **both** approved and rejected decisions. Approved responses render directly from authoritative checkpoint state (`approved`, `finalized`, `not sent`, `draft_id`, recipients, subject, optional note, body)—preventing LLM prose from contradicting PostgreSQL state or mentioning stale `pending_approval`.

---

## 7. Transactional Outbox, Audit History & Caching

- **Audit tables (migration `004`):**
  - `public.task_events` (`ON DELETE RESTRICT`): immutable business lifecycle events.
  - `public.task_retry_history` (`ON DELETE RESTRICT`): actual failed execution attempts only (`automatic` / `terminal`).
  - `public.outbox_events` (`ON DELETE RESTRICT`): durable outbox split by `destination` (`internal_draft_audit` vs. `event_bus`).
  - `public.task_execution_logs` (`ON DELETE CASCADE`): verbose worker diagnostics, prunable independently.
- **Worker atomic commit (`commit_task_transition` RPC):** Updates `public.tasks` (fenced by `lease_token`), increments `draft_audit_version`, appends `task_events` and optional `task_retry_history`, and writes self-contained `draft.audit_upsert` (`internal_draft_audit`) + `event_bus` outbox rows inside **one PostgreSQL transaction**.
- **Outbox delivery (`backend/app/tasks/outbox.py`):** `OutboxProcessor` claims **only** `destination = 'internal_draft_audit'` with its own lease token, applies `apply_draft_audit_outbox` guarded by monotonic `audit_version` (so out-of-order events cannot overwrite newer draft status), and moves exhausted failures to `dead_letter`. Because Kafka (Phase 6) is intentionally skipped, aged `event_bus` `pending` rows and aged `delivered` `internal_draft_audit` rows move to `public.outbox_events_archive` via `backend/scripts/maintain_outbox.py` (`--dry-run` default, `--apply` explicit).
- **Optional Redis caching:** Uses generation-based invalidation + DB-trigger monotonic `tasks.task_version` (migration `005`) so stale `GET` responses cannot repopulate Redis after a committed mutation. Circuit breaker fails open to PostgreSQL.

---

## 8. Vector Store Initialization (`seed_data.py`)

- **Docker reproducibility:** Neither `backend/Dockerfile` nor `backend/worker.Dockerfile` bakes `vector_store.json` into the image, and `.dockerignore` excludes it. The worker persists vectors in a dedicated named volume (`agentflow_vectors:/vectors`, separate from `agentflow_checkpoints:/data`); `api` mounts neither volume.
- **Independent seeding:** `backend/scripts/seed_data.py --vectors-only` embeds the 5 policy/FAQ documents using Ollama (`nomic-embed-text`) with **zero** Supabase requirement (`--vectors-only` rejects `--skip-vectors` and `--reset`). Use `--skip-vectors` to seed only DB tables, or `--reset` only when intentionally wiping and re-seeding `candidates` and `job_postings`.
- **Health probes:** `/healthz`, `/readyz`, and `/health` do **not** verify `vector_store.json` existence; missing vectors surface explicitly when `document_search` is called.

---

## 9. Step-by-Step Async Task Walkthrough

**Prompt:** *"Shortlist candidates with Python skills and CGPA above 8.5, then draft an email to them"*

1. **Submit (`POST /tasks`):** FastAPI authenticates JWT, checks `Idempotency-Key`, inserts `pending` → `queued`, and returns **`202 Accepted`**.
2. **Claim (worker):** `claim_next_task` atomically locks the row (`SKIP LOCKED`), sets `running`, issues `lease_token`, starts heartbeat thread.
3. **Execute graph:** `route_intent` (`lookup_and_email`) → `plan` → `agent` → `db_query` (returns matching synthetic candidates) → `agent` → `email_draft` (validates draft, no send) → `approval_gate` (`interrupt`).
4. **Pause commit:** Worker commits `awaiting_approval` + `task_events` + self-contained `draft.audit_upsert` outbox event atomically and drains `internal_draft_audit` into `public.email_drafts`.
5. **Human review:** React polling (`useTaskPolling`) observes `awaiting_approval` and renders the draft review card. Clicking **Approve** calls `POST /tasks/{id}/approve` → **`202 Accepted`** (`pending_decision='approved'`, `status='queued'`).
6. **Resume & finalize:** Worker claims the task again, resumes `thread_id = task_id` via `Command(resume=...)`, routes straight to deterministic `respond_node` (stating `approved`, `finalized`, **`not sent`**), commits `completed`, updates `email_drafts` via outbox, and invalidates Redis cache if enabled.

---

## 10. Key Interview Questions & Short Answers

1. **Why use a PostgreSQL transactional outbox instead of Kafka?**
   For a single-worker local workload, `FOR UPDATE SKIP LOCKED` + transactional outbox provides durable atomic event recording, retries, and dead-lettering without running a broker. `event_bus` rows preserve the clean seam if a dedicated relay/Kafka consumer is ever justified by real multi-consumer throughput.
2. **If PostgreSQL updates are fenced by `lease_token`, why build `FencedCheckpointer` for SQLite?**
   DB fencing only rejects stale Postgres writes; it cannot prevent a superseded worker thread from corrupting or advancing local SQLite checkpoints. `ExecutionGuard` + `FencedCheckpointer` block SQLite writes immediately upon abort detection.
3. **Why call `os._exit(1)` instead of `sys.exit(1)` on a stuck thread?**
   `sys.exit(1)` raises `SystemExit` only on the main thread and would still run `finally` cleanup (closing SQLite or releasing the lock underneath a live daemon thread). `os._exit(1)` terminates the process safely so the OS frees the lock before lease expiry triggers recovery.
4. **Is execution exactly-once?**
   No—explicitly **at-least-once** with fencing and idempotency. Crashes after checkpoint commit skip already-checkpointed work; crashes before commit can re-execute the in-flight LLM/tool step.
5. **How does `task_version` + generation invalidation prevent stale Redis cache fills?**
   A committed write invalidates the owner-scoped key and bumps a generation counter, while `trg_tasks_bump_version` atomically increments `tasks.task_version`. A slow `GET` reading pre-commit data cannot overwrite newer state or repopulate an invalidated generation.
6. **Why `ON DELETE RESTRICT` on `task_events`/`outbox_events`, `ON DELETE CASCADE` on `task_execution_logs` and `email_drafts`?**
   `email_drafts` keeps `ON DELETE CASCADE` for exact parity with the original Supabase schema. `task_events`, `task_retry_history`, and `outbox_events` use `RESTRICT` so deleting a task cannot silently wipe audit history or undelivered events, while high-volume `task_execution_logs` can be pruned independently.
7. **Why set `search_path = public, pg_temp` on `SECURITY DEFINER` RPCs?**
   Prevents search-path hijacking where an unprivileged caller could shadow built-in or table references inside a privileged function. Every RPC also revokes `EXECUTE` from `PUBLIC`, `anon`, and `authenticated`.
8. **How would you scale beyond one worker?**
   `SingleInstanceLock` only coordinates processes sharing a host/volume. Horizontal scaling requires migrating LangGraph checkpoints from `SqliteSaver` to PostgreSQL (`langgraph-checkpoint-postgres`) and enforcing rate limiting at an API gateway/reverse proxy.
9. **How do you prevent a 3B local model from hallucinating approval status?**
   `route_after_approval` skips the LLM entirely after `interrupt` resume and generates the final approval/rejection message deterministically from authoritative checkpoint state, while the UI renders badges strictly from API/DB status.
10. **How do clean Docker builds avoid requiring Ollama or committed vector data?**
    `vector_store.json` is `.dockerignore`d and never `COPY`'d into images. It lives on a dedicated `agentflow_vectors:/vectors` worker volume initialized explicitly via `seed_data.py --vectors-only` (Ollama only, no Supabase needed).
