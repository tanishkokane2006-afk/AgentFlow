# AgentFlow — Baseline Schema Blockers & Validation Plan

> **Status: RESOLVED / SUPERSEDED (Phase 12D)**
>
> All Phase 12B blockers listed below were resolved in Phases 12C–12D using verbatim read-only Supabase PostgreSQL 17.12 metadata and executed end-to-end on a disposable local `postgres:17` + `postgrest/postgrest:v12.2.3` environment:
> - **Created:** [000_base_schema.up.sql](000_base_schema.up.sql), [000_base_schema.down.sql](000_base_schema.down.sql), and disposable local helper [../scripts/init_local_pg_roles.sql](../scripts/init_local_pg_roles.sql).
> - **Resolved blockers:** exact columns/types/nullability/defaults, both `BIGINT GENERATED ALWAYS AS IDENTITY` sequences, exact `pg_constraint` names (including `tasks_status_check` and `email_drafts_task_id_fkey ON DELETE CASCADE`), all 18 verbatim `pg_indexes` definitions, RLS state (enabled, `FORCE` disabled, 0 policies), and explicit table/sequence ACLs.
> - **Executed validation (Phase 12D):** `000`–`006` up (`rc=0`), compatibility checks (`001` check replacement, `create_task_with_outbox` defaults, `CASCADE` vs `RESTRICT`, `46` total indexes / 0 duplicates), `smoke_pg17.sql`, 15-RPC security audit, 9-table RLS audit, ACL audit, `verify_worker_schema_ready()` against disposable PostgREST, full reverse rollback `006`–`000` (`tables=0, funcs=0, triggers=0`), and backend `pytest` (`207 passed`).
> - **Remaining non-blocking operational note:** Passing disposable local validation does **not** establish live Supabase readiness. Before any future live rollout, confirm the target Supabase project's exact current migration state using the read-only check in [README.md](README.md).
>
> The original Phase 12B blocker record, read-only export queries, and validation plan are preserved below for audit traceability.

---

## Original Phase 12B Decision Gate Result

**`000_base_schema.up.sql` and `000_base_schema.down.sql` were NOT created during Phase 12B.**

Per Phase 12B strict rules, an exact baseline migration must **not** be guessed when authoritative DDL evidence is missing from the repository. See [BASELINE_SCHEMA_EVIDENCE.md](BASELINE_SCHEMA_EVIDENCE.md) for the field-by-field reconciliation.

---

## 1. Exact Missing Evidence Blocking `000_base_schema.up.sql`

The following definitions for `public.candidates`, `public.job_postings`, `public.tasks`, and `public.email_drafts` are **not recoverable** from repository files or Git history:

1. **Primary keys & surrogate `id` columns:**
   - Exact data type, identity/serial/UUID default, and PK constraint name for `candidates.id` and `job_postings.id`.
   - Whether `tasks` and `email_drafts` have a surrogate `id` column or use `task_id` / `draft_id` directly as PK.
2. **Numeric precision & scale:**
   - Exact type of `candidates.cgpa` and `job_postings.min_cgpa` (e.g., `numeric(3,2)`, `numeric(4,2)`, `numeric`, or `double precision`).
3. **Nullability & column defaults:**
   - `NOT NULL` and `DEFAULT` expressions across all four tables—especially `tasks.plan`, `tasks.steps`, `tasks.tool_calls`, `tasks.step_count`, `tasks.max_steps`, `tasks.status`, `tasks.created_at`, `tasks.updated_at`, and `email_drafts.recipients`.
4. **Constraints:**
   - Exact `CHECK` constraints (and names) for `candidates.branch`, `candidates.cgpa`, `job_postings.status`, `job_postings.employment_type`, `job_postings.min_cgpa`, `email_drafts.status`, and any unique constraints beyond `candidates(email)`, `job_postings(code)`, `tasks(task_id)`, and `email_drafts(draft_id)`.
5. **Foreign keys & `ON DELETE` behavior:**
   - Whether `tasks.user_id` references `auth.users(id)` (and its `ON DELETE` action).
   - Whether `email_drafts.task_id` references `public.tasks(task_id)` (and its `ON DELETE` action—note `004` uses `ON DELETE RESTRICT` on audit tables).
6. **Pre-`001` indexes, triggers, and helper functions:**
   - Any btree/GIN indexes on `candidates`, `job_postings`, `tasks`, or `email_drafts`.
   - Any `updated_at` trigger (e.g., `moddatetime` or custom trigger function).
7. **Exact RLS policies, grants, and ownership:**
   - Exact `ENABLE ROW LEVEL SECURITY`, `CREATE POLICY` (if any), `REVOKE ALL`, `GRANT ALL`, and table owner statements for all four base tables.
   - Confirmation of exact Supabase role expectations (`anon`, `authenticated`, `service_role`) when bootstrapping outside Supabase.

---

## 2. Safest Authorized Way to Obtain the Exact Baseline DDL

Perform a **read-only, schema-only** export yourself from the authorized Supabase project (never run writes, never commit secrets or data, and **never** use `--data-only` or dump rows).

### Option 1 (Preferred) — `pg_dump --schema-only` via direct read-only DB connection

```powershell
# Use a direct (non-pooled) read-only Postgres URI held only in your shell session.
# Do NOT commit the URI or save it inside the repository.
pg_dump "$env:SUPABASE_READONLY_DB_URL" `
  --schema-only `
  --no-owner `
  --schema=public `
  --table=public.candidates `
  --table=public.job_postings `
  --table=public.tasks `
  --table=public.email_drafts `
  --file=baseline_export_raw.sql
```

Inspect `baseline_export_raw.sql` **before** placing anything in `backend/migrations/`:
- Verify zero data rows, zero credentials, and zero project-specific URLs are present.
- Strip any columns already added by migrations `001`–`006` (if the project already received any of them).
- Capture exact `ALTER TABLE ... ENABLE ROW LEVEL SECURITY`, `CREATE POLICY`, `REVOKE`, and `GRANT` lines (note: verify with `pg_dump` or the query in Option 2).

### Option 2 — Read-only SQL metadata query in Supabase SQL Editor

Run these read-only queries in the Supabase SQL Editor to inspect exact columns, constraints, indexes, triggers, policies, and grants:

```sql
-- 1. Columns, types, nullability, defaults
SELECT table_name, ordinal_position, column_name, data_type, udt_name,
       numeric_precision, numeric_scale, is_nullable, column_default
  FROM information_schema.columns
 WHERE table_schema = 'public'
   AND table_name IN ('candidates', 'job_postings', 'tasks', 'email_drafts')
 ORDER BY table_name, ordinal_position;

-- 2. Primary, unique, check, and foreign-key constraints
SELECT conrelid::regclass AS table_name, conname, contype, pg_get_constraintdef(oid) AS definition
  FROM pg_constraint
 WHERE conrelid IN (
     'public.candidates'::regclass,
     'public.job_postings'::regclass,
     'public.tasks'::regclass,
     'public.email_drafts'::regclass
 )
 ORDER BY table_name, contype, conname;

-- 3. Indexes
SELECT tablename, indexname, indexdef
  FROM pg_indexes
 WHERE schemaname = 'public'
   AND tablename IN ('candidates', 'job_postings', 'tasks', 'email_drafts')
 ORDER BY tablename, indexname;

-- 4. Triggers
SELECT event_object_table AS table_name, trigger_name, action_timing, event_manipulation, action_statement
  FROM information_schema.triggers
 WHERE event_object_schema = 'public'
   AND event_object_table IN ('candidates', 'job_postings', 'tasks', 'email_drafts')
 ORDER BY event_object_table, trigger_name;

-- 5. RLS enabled status & policies
SELECT relname AS table_name, relrowsecurity AS rls_enabled, relforcerowsecurity AS rls_forced
  FROM pg_class
 WHERE relnamespace = 'public'::regnamespace
   AND relname IN ('candidates', 'job_postings', 'tasks', 'email_drafts')
 ORDER BY relname;

SELECT tablename, policyname, cmd, roles, qual, with_check
  FROM pg_policies
 WHERE schemaname = 'public'
   AND tablename IN ('candidates', 'job_postings', 'tasks', 'email_drafts')
 ORDER BY tablename, policyname;

-- 6. Table grants
SELECT table_name, grantee, privilege_type
  FROM information_schema.role_table_grants
 WHERE table_schema = 'public'
   AND table_name IN ('candidates', 'job_postings', 'tasks', 'email_drafts')
 ORDER BY table_name, grantee, privilege_type;
```

Once exported and reviewed, author `backend/migrations/000_base_schema.up.sql` (using `CREATE TABLE IF NOT EXISTS` so existing Supabase installs remain safe if inspected) and a guarded `000_base_schema.down.sql`, keeping `001`–`006` unchanged.

---

## 3. Disposable PostgreSQL 17 Validation Plan (Run After `000` Is Recovered)

> **Safety rule:** Execute strictly against a **disposable local `postgres:17` container** bound to `127.0.0.1` only. Never point at live Supabase or use production credentials.

1. **Empty database initialization:**
   - Start a fresh `postgres:17` container on localhost (`-p 127.0.0.1:54329:5432`).
   - Create disposable Supabase-compatible stub roles required by grants (`anon`, `authenticated`, `service_role`) and stub `auth.users` only if the exported `000` declares an FK to `auth.users(id)`.
2. **Baseline migration application:**
   - Apply `000_base_schema.up.sql` with `psql -v ON_ERROR_STOP=1`.
   - Verify all 4 base tables, PKs, FKs, uniques, checks, indexes, triggers, RLS flags, and role grants match the exported DDL.
3. **Apply migrations `001`–`006` strictly in documented order:**
   1. `001_async_task_statuses.up.sql`
   2. `002_worker_leases.up.sql`
   3. `002_worker_claim_rpc.up.sql`
   4. `003_approval_resume.up.sql`
   5. `004_events_logs_outbox.up.sql`
   6. `004_events_outbox_rpc.up.sql`
   7. `005_task_version.up.sql`
   8. `006_observability_and_retention.up.sql`
   - Require zero errors with `ON_ERROR_STOP=1`.
4. **Verify RPCs, functions, triggers, RLS, and constraints:**
   - Execute [smoke_pg17.sql](../scripts/smoke_pg17.sql) (validates `001`–`005` + 13 RPCs + `task_version` trigger + monotonic draft audit reconstruction + `ON DELETE RESTRICT`).
   - Execute the `pg_proc` security audit query in [README.md](README.md) across all **15 RPCs** (including `006`'s `archive_outbox_events` and `get_system_metrics`): confirm `prosecdef = true`, fixed `search_path = public, pg_temp`, `anon`/`authenticated` `EXECUTE = false`, `service_role` `EXECUTE = true`.
   - Verify `pg_class.relrowsecurity = true` on all 9 `public` tables (`candidates`, `job_postings`, `tasks`, `email_drafts`, `task_events`, `task_execution_logs`, `task_retry_history`, `outbox_events`, `outbox_events_archive`).
   - Verify identity sequence grants (`task_execution_logs_log_id_seq`, `task_retry_history_retry_id_seq`).
5. **Test safe rollback behavior:**
   - Apply all `.down.sql` files strictly in reverse order (`006` → `005` → `004_rpc` → `004` → `003` → `002_rpc` → `002` → `001`) on the disposable DB and confirm zero leftover Phase 1–6 objects.
   - Re-apply `001`–`006` up, or test `000_base_schema.down.sql` separately on an empty disposable DB (confirming safety warnings if rows exist).
6. **Verify seed & backend compatibility:**
   - Run synthetic `seed_data.py` checks (or direct PostgREST upserts with `on_conflict=email` and `on_conflict=code`) against the disposable PostgREST container.
   - Run `verify_worker_schema_ready()` read-only against the disposable PostgREST container and confirm it passes with zero mutations.
   - Run `backend\.venv\Scripts\python.exe -m pytest backend -v` and confirm existing suite passes (`207` tests).
7. **Cleanup:**
   - Remove disposable container and volumes; preserve command logs only.
