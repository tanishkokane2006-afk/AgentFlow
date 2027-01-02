# AgentFlow

AgentFlow is an asynchronous, local-LLM agentic AI workflow platform built with **FastAPI**, **LangGraph**, **Ollama**, **Supabase PostgreSQL**, optional **Redis**, and **React 18 + Vite**.

Submit a plain-English business task (for example, *"Shortlist candidates with Python skills and CGPA above 8.5, then draft an email to them"*), and AgentFlow returns **`HTTP 202 Accepted`**, persists the task in PostgreSQL, and hands execution off to an **independent durable background worker**. The worker plans steps, calls allowlisted tools, pauses at a persisted LangGraph checkpoint for **human approval** before finalizing any email draft, writes lifecycle events through a **transactional outbox**, and exposes structured JSON logs and Prometheus metrics.

> **No Kafka required:** AgentFlow intentionally uses a **PostgreSQL transactional outbox** (`internal_draft_audit` delivered by the worker; `event_bus` retained and safely archived via `maintain_outbox.py`) instead of operating a Kafka broker for single-worker local deployments.
>
> **API keys required:** LLM inference runs locally via Ollama (no LLM API key needed). The backend connects to **Supabase PostgreSQL** using a backend-only secret key (`SUPABASE_SECRET_KEY` in `.env`).

---

## Architecture

```mermaid
flowchart TD
    UI["React 18 + Vite Dashboard (127.0.0.1)"] -->|"Bearer JWT / HTTP JSON"| API["FastAPI API Process (stateless, no SQLite)"]
    API -->|"202 Accepted (pending -> queued)"| PG[("Supabase PostgreSQL 17\n+ RLS + Atomic RPCs\n+ Transactional Outbox")]
    API -.->|"Optional cache (fail-open, gen+task_version)"| Redis[("Redis 7 (optional)")]

    Worker["Independent Background Worker\n(SingleInstanceLock + heartbeat + fencing)"] -->|"claim_next_task\n(FOR UPDATE SKIP LOCKED)"| PG
    Worker -->|"commit_task_transition\n+ draft.audit_upsert outbox"| PG
    Worker -->|"OutboxProcessor\n(internal_draft_audit only)"| PG
    Worker -.->|"Advisory lock (never authoritative)"| Redis

    Worker --> Runner["TaskRunner + ExecutionGuard"]
    Runner --> Graph["LangGraph StateGraph"]
    Runner <-->|"Sole owner (FencedCheckpointer)"| SQLite[("checkpoints.sqlite\n(named volume /data)")]

    Graph --> Router["route_intent (regex)"] --> Plan["plan"] --> Agent["agent (Ollama qwen2.5:3b)"]
    Agent -->|tool_calls| Tools["tools (4 allowlisted tools)"]
    Tools --> T1["db_query (read-only PG)"]
    Tools --> T2["document_search (local vectors)"]
    Tools --> T3["email_draft (draft only)"]
    Tools --> T4["rest_api_call (GET allowlist)"]
    T3 -->|interrupt| Gate["approval_gate"]
    Gate -->|"POST /approve or /reject (202)\nCommand(resume=...)"| Worker
    Agent -->|done| Respond["respond"]
```

### Core Engineering Guarantees

- **Independent API & Worker Processes:** `api` never opens or mounts `checkpoints.sqlite` (`API_ENABLE_CHECKPOINTER=false`). Only the single `worker` owns SQLite, guarded by an OS-level `SingleInstanceLock` (`fcntl.flock` / `msvcrt.locking`).
- **Atomic Claiming & Fencing (At-Least-Once):** Tasks are claimed via `FOR UPDATE SKIP LOCKED` RPCs with UUID `lease_token`s, heartbeat renewal, bounded exponential retries, and `attempt_count < max_attempts` enforcement. `ExecutionGuard` + `FencedCheckpointer` block stale workers from writing to SQLite after lease loss, cancellation, timeout, or shutdown. If an execution thread remains stuck past `WORKER_DRAIN_SECONDS`, the worker exits immediately via `os._exit(1)` rather than releasing the lease underneath a live thread.
- **Human Approval & Checkpoint Resume:** `email_draft` never sends email. Execution pauses at LangGraph `interrupt`; `POST /tasks/{id}/approve` and `/reject` return `202 Accepted` and record `pending_decision`, and the worker resumes the exact `thread_id = task_id` checkpoint via `Command(resume=...)`. Both approved and rejected resumes finalize deterministically from authoritative checkpoint state (no extra LLM call can contradict DB/draft status). Cancelled tasks with an existing `pending_decision` block ordinary manual retry (`HTTP 409`) so old decisions are never silently resumed.
- **Transactional Outbox & Audit History:** Worker commits task transitions, `task_events`, `task_retry_history`, and self-contained `draft.audit_upsert` outbox events atomically in one PostgreSQL transaction (`use_atomic_commit=True`, fail-fast startup check, **zero** REST fallback). Audit tables (`task_events`, `task_retry_history`, `outbox_events`) use `ON DELETE RESTRICT`. Aged `event_bus` `pending` rows and aged `delivered` `internal_draft_audit` rows move cleanly to `outbox_events_archive` via `backend/scripts/maintain_outbox.py` (`--dry-run` default).
- **Optional Redis (Disabled by Default):** Generation-based cache invalidation + DB trigger monotonic `task_version` prevent stale cache repopulation. Redis locks are strictly advisory; PostgreSQL lease fencing and OS SQLite locking remain authoritative. Failures fail open to PostgreSQL without marking `/health` or `/readyz` unhealthy.
- **Observability:** Structured JSON logs (`request_id`, `task_id`, `worker_id`, secret redaction, `httpx`/`httpcore` quieted to `WARNING` unless `LOG_LEVEL=DEBUG`), `/healthz`, `/readyz`, `/metrics` (Prometheus text), `/metrics/summary` (compact aggregate RPC, zero PII), and worker `/healthz` + `/metrics` server.

---

## Exact Tools (Four Total)

1. **`db_query`**: Read-only queries over `candidates` and `job_postings` via parameterized PostgREST SDK calls. Allowlisted tables, columns, enums (`status`, `employment_type`, `branch`), and operators (`$gt`, `$gte`, `$lt`, `$lte`, `$eq`, `$ne`, `$in`, `$nin`, `$regex`, `$options`), hard cap `25` rows.
2. **`document_search`**: Semantic search over 5 seeded policy/FAQ documents via Ollama `nomic-embed-text` embeddings and local JSON vector store (`backend/data/vector_store.json`, max `top_k = 5`). Validates embedding model metadata (when present), dimensions, and finite numeric values (rejecting `NaN`/`Inf`).
3. **`email_draft`**: Validates recipients, subject, and body (rejecting placeholders) and stores a **draft only**. No mail-sending library exists anywhere in the repo. Always triggers human approval.
4. **`rest_api_call`**: Read-only HTTP `GET` strictly restricted to `REST_API_ALLOWLIST` (exact scheme, host, port, path-prefix match; blocks embedded credentials and redirects; timeout clamped `1–15s`; `16 KB` cap).

---

## Stack

- **Backend:** Python 3.11+ (tested on Python 3.14.2), FastAPI, Pydantic, `supabase==2.34.3`, optional `redis>=5.0.0`
- **Orchestration & Models:** LangGraph (`StateGraph`, `interrupt`, `Command(resume=...)`, `SqliteSaver`), Ollama `qwen2.5:3b` (chat/tools) + `nomic-embed-text` (embeddings)
- **Database:** Supabase PostgreSQL 17 (RLS enabled, `anon`/`authenticated` revoked, `service_role`-only `SECURITY DEFINER` RPCs with fixed `search_path = public, pg_temp`)
- **Frontend:** React 18 + Vite 5 (bound explicitly to `127.0.0.1`), Vitest 2 + React Testing Library
- **Containers:** Non-root `python:3.12-slim` Dockerfiles + Compose (`api` `512m`, `worker` `768m`, optional `redis` `128m` and `local-db` profiles)

---

## Database Migrations & Prerequisites

All migrations in [backend/migrations/README.md](backend/migrations/README.md) are **manual-control**, additive, and paired with `.down.sql` rollbacks. Docker startup does **not** automatically apply migrations.

- **Fresh PostgreSQL 17 install (empty DB):** Run `000_base_schema.up.sql` first, then `001`–`006` in order (including both separately named `002` and `004` RPC files). For plain disposable `postgres:17` containers only, run `backend/scripts/init_local_pg_roles.sql` before `000` (never on live Supabase).
- **Existing Supabase installation (base tables already exist):** **Do not blindly run `000`.** Start at `001_async_task_statuses.up.sql` after checking current state with the read-only query in [backend/migrations/README.md](backend/migrations/README.md).
- **See full apply order, rollback order, retention strategy, and `pg_proc` security audit query in [backend/migrations/README.md](backend/migrations/README.md).**

> **Operational Requirement:** `python -m app.worker` requires migrations **`001`–`006`** and runs a **read-only fail-fast startup check** (`verify_worker_schema_ready()`). If required columns or `get_system_metrics()` are missing, the worker aborts with exit code **`3`** instead of falling back to non-atomic REST writes. `API_USE_ATOMIC_RPCS` defaults to `false` for backward compatibility and should only be set to `true` after migrations `001`–`006` are applied.

**Outbox retention CLI (manual / scheduled):**
```powershell
# Read-only inspection (default)
backend\.venv\Scripts\python.exe backend\scripts\maintain_outbox.py --destination event_bus --older-than-days 14

# Explicitly archive eligible rows into public.outbox_events_archive
backend\.venv\Scripts\python.exe backend\scripts\maintain_outbox.py --destination event_bus --older-than-days 14 --apply
```

---

## How to Run Locally (Windows PowerShell)

### Option A — Local Python + Vite (with migrated Supabase + Ollama)

1. Pull local Ollama models (default port **`11434`**):
```powershell
ollama pull qwen2.5:3b
ollama pull nomic-embed-text
```

2. Configure `.env` from `.env.example` (never commit `.env` or expose `SUPABASE_SECRET_KEY` to the frontend):
```powershell
Copy-Item .env.example .env
```

3. Install dependencies and seed data (generates `backend/data/vector_store.json`):
```powershell
python -m venv backend\.venv
backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
# Run from the repository root.
# Prerequisites: .env configured (SUPABASE_URL, SUPABASE_SECRET_KEY, OLLAMA_BASE_URL),
# Supabase tables candidates & job_postings created, and Ollama running with nomic-embed-text pulled.
backend\.venv\Scripts\python.exe backend\scripts\seed_data.py

# Or initialize ONLY the local vector store (requires Ollama only, no Supabase needed):
backend\.venv\Scripts\python.exe backend\scripts\seed_data.py --vectors-only
```

*(Pass `--skip-vectors` when seeding only database tables. Pass `--reset` only when you intentionally want to wipe and re-seed `candidates` and `job_postings`.)*

4. Run API (Terminal 1), Worker (Terminal 2), and Frontend (Terminal 3):
```powershell
# Terminal 1 — API
Set-Location backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# Terminal 2 — Background worker (requires migrations 001..006)
Set-Location backend
.\.venv\Scripts\python.exe -m app.worker
# Windows graceful stop: press Ctrl+C / Ctrl+Break interactively.
# For scripts/tests on Windows, start with CREATE_NEW_PROCESS_GROUP and send
# signal.CTRL_BREAK_EVENT (avoid Popen.terminate(), which invokes TerminateProcess).

# Terminal 3 — React UI (binds strictly to 127.0.0.1:5173)
Set-Location frontend
npm install
npm run dev
```

### Option B — Docker Compose

Both images build cleanly from a fresh checkout **without** `backend/data/vector_store.json` and **without** Ollama running at build time. The worker persists vectors in a dedicated named volume (`agentflow_vectors:/vectors`, separate from `agentflow_checkpoints:/data`); neither volume is mounted into `api`.

```powershell
# 1. Build and start the default stack against Supabase (loads .env)
docker compose up --build -d

# 2. Initialize the vector store (explicit step; requires host Ollama with nomic-embed-text; no Supabase needed)
#    Health checks (/healthz, /readyz, /health) do NOT check vector_store.json:
#    until initialized, startup succeeds and document_search returns an actionable error.
docker compose run --rm worker python scripts/seed_data.py --vectors-only
# Local Python alternative (outside Docker):
#   backend\.venv\Scripts\python.exe backend\scripts\seed_data.py --vectors-only

# Include optional Redis 7 (also set REDIS_ENABLED=true and INSTALL_REDIS=true)
docker compose --profile redis up --build

# Isolated local PostgreSQL 17 + PostgREST (clears env_file so .env is NOT loaded)
Copy-Item .env.local-db.example .env.local-db
docker compose -f docker-compose.yml -f docker-compose.local-db.yml --env-file .env.local-db --profile local-db up --build
```

> Note: Docker does **not** run migrations automatically, and `postgrest` alone does not include Supabase Auth (`/auth/v1`). For `local-db`, apply `init_local_pg_roles.sql` and `000`–`006` manually to the local DB (see [backend/migrations/README.md](backend/migrations/README.md)), and point `LOCAL_SUPABASE_URL` at a local auth/PostgREST gateway (e.g., Supabase CLI / GoTrue) for end-to-end login testing.

### Python Dependencies & Lockfile

- `backend/requirements.txt` is the human-maintained dependency source.
- `backend/requirements.lock` is a hashed lockfile generated for **Linux / Python 3.12** via `pip-tools` and is used by GitHub Actions CI and both Docker images (`backend/Dockerfile` and `backend/worker.Dockerfile`) with `pip install --require-hashes -r requirements.lock` (using pinned `pip==26.3.1`).
- **Windows limitation:** `backend/requirements.lock` is **not** currently compatible with Windows `pip install --require-hashes` because it is compiled on Linux and omits Windows-only conditional dependencies such as `colorama` (required by `pytest`). Windows developers should install from `backend/requirements.txt`:

```powershell
backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
```

- **Updating dependencies:** Dependabot monitors `backend/requirements.txt`, but does **not** automatically regenerate `backend/requirements.lock`. Whenever `backend/requirements.txt` changes, regenerate the lockfile inside a disposable Python 3.12 Linux Docker container, then audit it with `pip-audit` and run the backend test suite:

```powershell
# 1. Regenerate hashed lockfile for Linux / Python 3.12
docker run --rm -v "${PWD}\backend:/work" -w /work python:3.12-slim sh -c "pip install --no-cache-dir pip==26.3.1 pip-tools==7.7.0 && pip-compile --generate-hashes --no-emit-index-url --strip-extras --output-file=requirements.lock requirements.txt"

# 2. Audit the lockfile with pip-audit (no advisories suppressed)
docker run --rm -v "${PWD}\backend:/work:ro" -w /work python:3.12-slim sh -c "pip install --no-cache-dir pip==26.3.1 pip-audit==2.10.1 && pip-audit -r requirements.lock --strict --disable-pip"

# 3. Verify clean install + backend tests against the lockfile
docker run --rm -v "${PWD}:/repo-src:ro" python:3.12-slim sh -c "set -e; mkdir -p /work; tar -C /repo-src --exclude='.git' --exclude='node_modules' --exclude='.venv' --exclude='frontend/dist' --exclude='__pycache__' -cf - . | tar -C /work -xf -; cd /work/backend && pip install --no-cache-dir pip==26.3.1 && pip install --no-cache-dir --require-hashes -r requirements.lock && pip check && pytest -q"
```

### Run Tests & Build

```powershell
# Backend tests (offline / mocked Supabase & LLM)
backend\.venv\Scripts\python.exe -m pytest backend -q

# Frontend tests & production build
npm --prefix frontend test
npm --prefix frontend run build
npm --prefix frontend audit --omit=dev
```

---

## API Endpoints

| Method | Path | Auth | Status | Description |
| --- | --- | --- | --- | --- |
| `GET` | `/healthz` | Public | `200` | Fast liveness probe (no external calls). |
| `GET` | `/readyz` | Public | `200`/`503` | Readiness probe (DB + Ollama required; Redis advisory). |
| `GET` | `/health` | Public | `200` | Detailed dependency health (`database`, `ollama`, `redis`). |
| `GET` | `/metrics` | Optional Bearer* | `200`/`401`/`503` | Prometheus text metrics. |
| `GET` | `/metrics/summary` | Optional Bearer* | `200`/`401`/`503` | JSON in-process metrics + DB aggregate RPC (no PII). |
| `POST` | `/auth/signup` | Public | `201` | Create Supabase Auth account. |
| `POST` | `/auth/login` | Public | `200` | Sign in and receive Bearer JWT. |
| `GET` | `/auth/me` | Bearer JWT | `200` | Current authenticated user (`id`, `email`). |
| `POST` | `/tasks` | Bearer JWT | **`202`** | Queue task (`Idempotency-Key` supported; `X-Idempotent-Replay: true`). |
| `GET` | `/tasks` | Bearer JWT | `200` | Backward-compatible list + `X-Next-Cursor`, `X-Has-More` headers. |
| `GET` | `/tasks/page` | Bearer JWT | `200` | Keyset-paginated envelope `{items, next_cursor, has_more}` with optional single `status`. |
| `GET` | `/tasks/{id}` | Bearer JWT | `200`/`404` | Full task document (owner-scoped; supports `Cache-Control: no-cache`). |
| `POST` | `/tasks/{id}/cancel` | Bearer JWT | `200`/`409` | Cancel active/waiting task (fenced cooperative abort). |
| `POST` | `/tasks/{id}/retry` | Bearer JWT | **`202`**/`409` | Retry `failed` or non-approval `cancelled` task. |
| `POST` | `/tasks/{id}/approve` | Bearer JWT | **`202`**/`409` | Queue checkpoint resume with `approved` decision (draft only). |
| `POST` | `/tasks/{id}/reject` | Bearer JWT | **`202`**/`409` | Queue checkpoint resume with `rejected` decision (discards draft). |
| `GET` | `/tasks/{id}/events` | Bearer JWT | `200`/`404` | Paginated business lifecycle events (owner-scoped). |
| `GET` | `/tasks/{id}/logs` | Bearer JWT | `200`/`404` | Paginated worker diagnostic logs (owner-scoped). |
| `GET` | `/tasks/{id}/retries` | Bearer JWT | `200`/`404` | Paginated failed-attempt retry history (owner-scoped). |

\* When `APP_ENV=production` or `METRICS_REQUIRE_AUTH=true`, `/metrics` and `/metrics/summary` **fail closed (`503`)** if `METRICS_AUTH_TOKEN` is unset, and compare Bearer tokens in constant time via `hmac.compare_digest`.

---

## Configuration Defaults

All variables are listed in `.env.example`:

| Variable | Default in Code | Notes |
| --- | --- | --- |
| `SUPABASE_URL`, `SUPABASE_SECRET_KEY` | *(required)* | Backend-only (`SUPABASE_SERVICE_ROLE_KEY` legacy fallback); never expose to frontend. |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | Falls back to `OLLAMA_HOST` if set. |
| `OLLAMA_MODEL` / `OLLAMA_EMBED_MODEL` | `qwen2.5:3b` / `nomic-embed-text` | Fits 4 GB VRAM / 7.65 GB RAM. |
| `OLLAMA_TIMEOUT_SECONDS` | `60` | Per-request timeout. |
| `AGENT_MAX_STEPS` | `8` | LangGraph loop guard. |
| `VECTOR_STORE_PATH` | `backend/data/vector_store.json` | Local JSON store (`/vectors/vector_store.json` in Docker). |
| `CHECKPOINT_DB_PATH` | `backend/data/checkpoints.sqlite` | Worker-only (`/data/checkpoints.sqlite` in Docker). |
| `REST_API_ALLOWLIST` / `REST_API_TIMEOUT_SECONDS` | `http://127.0.0.1:8000/health` / `5.0` | Clamped `1–15s`, `GET` only. |
| `API_HOST` / `API_PORT` | `127.0.0.1` / `8000` | Local API bind. |
| `API_ENABLE_CHECKPOINTER` | `false` | Must remain `false` so API never opens SQLite. |
| `API_USE_ATOMIC_RPCS` | `false` | Enable only after migrations `001`–`006` are applied. |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Exposes `X-Idempotent-Replay`, `X-Next-Cursor`, `X-Has-More`, `X-Request-ID`. |
| `WORKER_ID` | `worker-<host>-<pid>-<hex6>` | Optional explicit worker identifier. |
| `WORKER_POLL_INTERVAL_SECONDS` / `WORKER_LEASE_SECONDS` | `2.0` / `60` | Lease clamped `10–600s`. |
| `WORKER_HEARTBEAT_INTERVAL_SECONDS` / `WORKER_TASK_TIMEOUT_SECONDS` | `15.0` / `120.0` | Cooperative fencing + timeout. |
| `WORKER_SHUTDOWN_GRACE_SECONDS` / `WORKER_DRAIN_SECONDS` | `30.0` / `10.0` | Graceful release before `os._exit(1)`. |
| `WORKER_RETRY_BASE_SECONDS` / `WORKER_RETRY_MAX_SECONDS` / `WORKER_MAX_ATTEMPTS` | `5.0` / `300.0` / `3` | Bounded exponential backoff + jitter. |
| `REDIS_ENABLED` / `REDIS_URL` | `false` / `""` | Optional advisory cache & locks. |
| `REDIS_CACHE_TTL_ACTIVE_SECONDS` / `REDIS_CACHE_TTL_TERMINAL_SECONDS` | `15` / `300` | `failed`/`cancelled` use short TTL. |
| `REDIS_CONNECT_TIMEOUT_SECONDS` / `REDIS_SOCKET_TIMEOUT_SECONDS` | `0.5` / `0.5` | Bounded fail-open client timeouts. |
| `REDIS_CIRCUIT_BREAKER_THRESHOLD` / `REDIS_CIRCUIT_BREAKER_COOLDOWN_SECONDS` | `3` / `15.0` | Fail-open outage protection. |
| `APP_ENV` / `LOG_LEVEL` / `LOG_FORMAT` | `development` / `INFO` / `text` | Compose overrides `LOG_FORMAT=json`. |
| `METRICS_AUTH_TOKEN` / `METRICS_REQUIRE_AUTH` | `""` / `false` | Fail-closed when `APP_ENV=production`. |
| `WORKER_HEALTH_HOST` / `WORKER_HEALTH_PORT` / `WORKER_STALE_LOOP_SECONDS` | `127.0.0.1` / `0` / `180.0` | Compose sets port `8001` (aligned default `180`). |
| `VITE_API_BASE_URL` | `http://127.0.0.1:8000` | Frontend API URL. |

---

## Security & Rate Limiting Requirements

- **Application-level protections included:** Supabase JWT verification on every task/audit endpoint, strict owner scoping (`user_id`), strict pagination cursor validation (regex `^[A-Za-z0-9_-]{1,128}$` for `task_id`, canonical UUID for `event_id`, UTC ISO-8601 timestamp normalization) before PostgREST `.or_(...)` filters, baseline security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, `Permissions-Policy`), constant-time `hmac.compare_digest` metrics token verification, non-root containers, and `127.0.0.1`-bound Vite dev/preview servers.
- **Reverse-proxy / API-gateway rate limiting required for public deployments:** AgentFlow intentionally does **not** include an in-memory application-level rate limiter (in-memory state does not synchronize across replicas, resets on restarts, and is bypassed behind multi-process servers). Before exposing this API beyond localhost, enforce rate limiting at your reverse proxy or API gateway (for example, Nginx `limit_req_zone`, Caddy, Cloudflare, or Kong) on:
  - `POST /auth/login` and `POST /auth/signup` (strict per-IP limits against brute force)
  - `POST /tasks`, `/approve`, `/reject`, `/retry` (per-user/IP limits to protect LLM and worker capacity)
  - `/metrics` and `/metrics/summary` (restrict to internal scraper network + set `METRICS_AUTH_TOKEN` + `APP_ENV=production`)

---

## Validation Status (Disposable vs. Live)

| Validation Scope | Environment | Result |
| --- | --- | --- |
| Backend unit/integration suite | Offline / mocked | **Passed** (`208` pytest tests) |
| Frontend Vitest + RTL + `vite build` | jsdom / Vite 5 | **Passed** (`21` tests, `0` prod `npm audit` vulnerabilities) |
| Migrations `000`–`006`, `init_local_pg_roles.sql`, 15 RPCs, 9-table RLS, ACLs, rollback | Disposable **PostgreSQL 17.12** + **PostgREST v12.2.3** | **Passed** (Phase 12D; `tables=0, funcs=0, triggers=0` after rollback) |
| Redis Lua scripts, gen invalidation, advisory lock fencing | Disposable **Redis 7.4.12** | **Passed** |
| Clean Docker build, `agentflow_vectors` volume, `--vectors-only`, persistence across worker recreate | Disposable local stack (fake `/api/embeddings`) | **Passed** (Phase 12E-B2; `api` mounts `[]`) |
| **Real `qwen2.5:3b` LLM** on async worker (5 scenarios incl. restart/approval/rejection) | Disposable PG 17 + PostgREST + local Ollama `0.34.4` | **Passed** (`5/5` in Phase 10; disposable harness) |
| **Real `nomic-embed-text`** smoke test (`768`-dim finite vectors, relevance ranking) | Local Ollama `0.34.4` | **Passed** (Phase 11B; direct Python smoke test) |
| Windows graceful shutdown (`CREATE_NEW_PROCESS_GROUP` + `CTRL_BREAK_EVENT`) | Isolated subprocess (all DB/network stubbed, `0` outbound calls) | **Passed** (exit `0`, SQLite clean, lock reacquired) |
| Real-browser async UI (`13/13` single-user checks) | Chrome + disposable local stack (fake Ollama) | **Passed** |
| Cross-account HTTP isolation (`alice` vs `bob`) | Live HTTP + disposable local stack | **Passed** (`8/8` `HTTP 404`) |
| **Live Supabase** migrations `001`–`006` | Production DB | **Not yet applied** (manual-control gate) |
| **Real-browser** cross-account isolation & switch race | Chrome | Not yet completed in Chrome (verified via HTTP + Vitest) |

---

## Historical Live Eval Results — `qwen2.5:3b` (Pre-Async Baseline)

Un-tuned single runs executed against live Supabase Postgres with `qwen2.5:3b`:

| Eval Suite | Run | Result File | Passed | Rate | Total Time | Avg / Task |
| --- | --- | --- | --- | --- | --- | --- |
| 15-Prompt Dev Eval | Initial | [results_supabase.md](backend/evals/results_supabase.md) | `13/15` | `86.7%` | `232.3s` | `15.5s` |
| 20-Prompt Held-Out Eval | Initial | [heldout_results_supabase.md](backend/evals/heldout_results_supabase.md) | `17/20` | `85.0%` | `271.7s` | `13.6s` |
| 15-Prompt Dev Eval | Rerun after fixes | [results_supabase_rerun.md](backend/evals/results_supabase_rerun.md) | `15/15` | **`100.0%`** | `177.5s` | `11.8s` |
| 20-Prompt Held-Out Eval | Rerun after fixes | [heldout_results_supabase_rerun.md](backend/evals/heldout_results_supabase_rerun.md) | `6/20` | `30.0%` | `4374.3s` | `218.7s` (timeouts + network `ConnectError` on `#9–#20`) |

Legacy pre-Supabase MongoDB eval files remain in [backend/evals/results.md](backend/evals/results.md) and [backend/evals/heldout_results.md](backend/evals/heldout_results.md) for historical reference.

---

## Known Limitations

- **Single-worker SQLite checkpoints:** `SingleInstanceLock` only coordinates processes sharing the same host/volume. Horizontal multi-worker scaling requires migrating checkpoints to PostgreSQL (`langgraph-checkpoint-postgres`).
- **Local JSON vector store & explicit init:** `backend/data/vector_store.json` is not yet migrated to `pgvector`, and health checks do not verify whether vectors have been seeded.
- **No automatic migrations yet:** Database migrations are applied manually.
- **In-process metrics:** API and worker expose separate Prometheus endpoints (no bundled Prometheus/Grafana stack to fit 7.65 GB RAM hosts).
- **Dev-only npm advisories:** 8 advisories exist strictly in `devDependencies` (`vite`, `vitest`, `jsdom` major bumps); production runtime (`npm audit --omit=dev`) reports `0`.
- **Draft-only email & synthetic data:** No SMTP/email sending exists; seeded candidates use fake `@example.com` addresses.
