# AgentFlow Database Migrations

All migrations are **manual-control**, additive, and paired with explicit rollback (`.down.sql`) scripts. **Never run them against production without reviewing them and confirming the target database state first.**

> **Local validation disclaimer:** Successful execution and rollback against a disposable local `postgres:17` + `postgrest/postgrest:v12.2.3` environment (Phase 12D) verifies SQL syntax, ordering, compatibility, RPC security flags, and RLS configuration on a fresh container—it does **not** establish live Supabase production readiness or replace pre-rollout checks against the target project.

---

## Fresh vs. Existing Database Installations

Before applying anything, determine which state your target database is in using a **read-only** query:

```sql
-- Check which AgentFlow tables currently exist in public
SELECT table_name
  FROM information_schema.tables
 WHERE table_schema = 'public'
   AND table_name IN (
       'candidates', 'job_postings', 'tasks', 'email_drafts',
       'task_events', 'task_execution_logs', 'task_retry_history',
       'outbox_events', 'outbox_events_archive'
   )
 ORDER BY table_name;
```

- **Fresh / empty installation (0 of the 4 base tables exist):** Run `000_base_schema.up.sql` **first**, then `001`–`006` in order.
- **Existing installation (any of `candidates`, `job_postings`, `tasks`, `email_drafts` already exist):** **Do NOT blindly execute `000_base_schema.up.sql`.** Start at `001_async_task_statuses.up.sql` only after confirming which migrations (`001`–`006`) have not yet been applied (e.g., by checking `information_schema.columns` on `public.tasks` and `pg_proc` for the RPCs below).

### Disposable Local PostgreSQL Role Helper (`init_local_pg_roles.sql`)

Plain `postgres:17` containers do **not** include Supabase-managed roles (`anon`, `authenticated`, `service_role`). For **disposable local PostgreSQL testing only**, run:

```text
backend/scripts/init_local_pg_roles.sql
```

**before** `000_base_schema.up.sql`. It creates minimal `NOLOGIN` stub roles (`service_role` with `BYPASSRLS`) strictly so local migration and PostgREST tests match Supabase's role model.

> **Never run `init_local_pg_roles.sql` against live Supabase.** Supabase already owns and manages `anon`, `authenticated`, and `service_role`. Role creation is intentionally excluded from `000_base_schema.up.sql`.

---

## Apply Order (Up)

### Fresh PostgreSQL 17 Install (or Disposable Local Testing)

0. *(Disposable plain `postgres:17` only — skip on Supabase)* `../scripts/init_local_pg_roles.sql` — Creates local `anon`, `authenticated`, and `service_role` (`BYPASSRLS`) stub roles.
1. `000_base_schema.up.sql` — Creates the 4 original base tables (`candidates`, `job_postings`, `tasks`, `email_drafts`), both `BIGINT GENERATED ALWAYS AS IDENTITY` columns, all original constraints (including `tasks_status_check` and `email_drafts_task_id_fkey ON DELETE CASCADE`), all 18 original indexes, RLS (enabled, `FORCE` disabled, 0 policies), and explicit table/sequence ACLs. *(Contains no `CREATE EXTENSION`, no `CREATE ROLE`, no `auth.*`, and no `ALTER DEFAULT PRIVILEGES` changes.)*

### Incremental Migrations (Fresh Installs After `000`, and Existing Pre-`001` Supabase Installs)

2. `001_async_task_statuses.up.sql` — Replaces `tasks_status_check` (expanding to 9 statuses, keeping `rejected`), adds `idempotency_key`, lifecycle timestamps, attempt counters, and FIFO partial index.
3. `002_worker_leases.up.sql` — Adds `worker_id`, `lease_token`, `lease_expires_at`, `heartbeat_at`, `next_retry_at`, `failure_type`, `last_error`, and claim/recovery indexes.
4. `002_worker_claim_rpc.up.sql` — Adds atomic `claim_next_task`, `renew_task_lease`, `release_task_lease`, and `recover_expired_leases` RPCs (`SECURITY DEFINER`, fixed `search_path`, `service_role`-only grants).
5. `003_approval_resume.up.sql` — Adds `pending_decision`, `approval_note`, `approval_decided_at`, `approval_decided_by`, `approval_idempotency_key`, and resume index.
6. `004_events_logs_outbox.up.sql` — Adds `task_events`, `task_execution_logs`, `task_retry_history`, `outbox_events`, `draft_audit_version` / `audit_version`, identity sequence grants, and deterministic pagination indexes.
7. `004_events_outbox_rpc.up.sql` — Adds atomic task lifecycle RPCs (`create_task_with_outbox`, `submit_task_approval_atomic`, `cancel_task_atomic`, `retry_task_atomic`, `commit_task_transition`) and destination-scoped, leased outbox RPCs (`claim_outbox_events`, `apply_draft_audit_outbox`, `fail_outbox_event`, `recover_expired_outbox_events`).
8. `005_task_version.up.sql` — Adds `tasks.task_version bigint NOT NULL DEFAULT 1` and `BEFORE UPDATE` trigger `trg_tasks_bump_version` so every task mutation increments a strictly monotonic version for Redis cache ordering.
9. `006_observability_and_retention.up.sql` — Adds `outbox_events_archive`, safe bounded `archive_outbox_events()` RPC (for aged `event_bus` pending rows and aged `delivered` `internal_draft_audit` rows), and `get_system_metrics()` aggregate RPC.

---

## Rollback Order (Down)

Run strictly in reverse order:

1. `006_observability_and_retention.down.sql` *(archive `outbox_events_archive` first if needed)*
2. `005_task_version.down.sql`
3. `004_events_outbox_rpc.down.sql`
4. `004_events_logs_outbox.down.sql` *(archive audit/outbox rows first)*
5. `003_approval_resume.down.sql`
6. `002_worker_claim_rpc.down.sql`
7. `002_worker_leases.down.sql`
8. `001_async_task_statuses.down.sql` *(ensure no rows remain in `queued`, `retrying`, or `cancelled`)*
9. `000_base_schema.down.sql` — **Destructive; fresh/disposable teardowns only.** Drops `email_drafts`, `tasks`, `job_postings`, and `candidates` (intentionally omits `CASCADE` so it fails safely if `004`–`006` tables still exist).

---

## Retention & Deletion Strategy

- **`email_drafts.task_id` (`ON DELETE CASCADE`, from baseline `000`):** Preserved for exact parity with the original Supabase schema. Deleting a task that has no Phase 4 audit rows cascades to its `email_drafts` row.
- **`task_events` (`ON DELETE RESTRICT`):** Immutable business lifecycle history. Deleting a row from `public.tasks` is blocked while events exist (even when `email_drafts` uses `ON DELETE CASCADE`). Archive/delete intentionally when performing GDPR/user-data erasure.
- **`task_retry_history` (`ON DELETE RESTRICT`):** Strictly records actual failed execution attempts (`automatic` / `terminal`). Graceful shutdowns and lease releases never create retry history rows.
- **`outbox_events` (`ON DELETE RESTRICT`):** Prevents silently dropping undelivered or `dead_letter` events. Phase 4 only claims `destination = 'internal_draft_audit'`; since Phase 6 (Kafka) is skipped, `destination = 'event_bus'` rows remain `pending` until explicitly archived to `public.outbox_events_archive` via `backend/scripts/maintain_outbox.py` (default `--dry-run`).
- **`task_execution_logs` (`ON DELETE CASCADE`):** High-volume diagnostic logs separated from business events; can be pruned safely by `created_at` (e.g., 14–30 day retention) without affecting lifecycle audit history.

---

## PostgreSQL 17 Validation & Security Audit

Before applying to any persistent database, validate in a disposable `postgres:17` container (see `../scripts/smoke_pg17.sql`) or wrap migration bodies (without inner `BEGIN`/`COMMIT`) inside `BEGIN; ... ROLLBACK;`. Run this security audit query across all **15 RPCs**:

```sql
SELECT p.proname,
       pg_get_userbyid(p.proowner) AS owner,
       p.prosecdef AS is_security_definer,
       p.proconfig AS config,
       has_function_privilege('anon', p.oid, 'EXECUTE') AS anon_exec,
       has_function_privilege('authenticated', p.oid, 'EXECUTE') AS auth_exec,
       has_function_privilege('service_role', p.oid, 'EXECUTE') AS service_exec
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = 'public'
   AND p.proname IN (
       'claim_next_task', 'renew_task_lease', 'release_task_lease', 'recover_expired_leases',
       'create_task_with_outbox', 'submit_task_approval_atomic', 'cancel_task_atomic',
       'retry_task_atomic', 'commit_task_transition', 'claim_outbox_events',
       'apply_draft_audit_outbox', 'fail_outbox_event', 'recover_expired_outbox_events',
       'archive_outbox_events', 'get_system_metrics'
   )
 ORDER BY p.proname;
```

Expected: every RPC owned by `postgres`, `is_security_definer = true`, `config = {"search_path=public, pg_temp"}`, `anon_exec = false`, `auth_exec = false`, `service_exec = true`.

---

## Historical Provenance

- [BASELINE_SCHEMA_EVIDENCE.md](BASELINE_SCHEMA_EVIDENCE.md) — Phase 12B forensic reconciliation (superseded by recovered verbatim metadata & Phase 12D `000_base_schema.up.sql`).
- [BASELINE_SCHEMA_BLOCKERS.md](BASELINE_SCHEMA_BLOCKERS.md) — Phase 12B blocker record and validation plan (resolved in Phase 12D).
