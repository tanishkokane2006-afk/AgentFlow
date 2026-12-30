# AgentFlow Database Migrations

All migrations are **manual-control**, additive, and paired with explicit rollback (`.down.sql`) scripts. **Never run them against production without reviewing and running a dry run first.**

## Apply Order (Up)

1. `001_async_task_statuses.up.sql` — Expands `tasks_status_check` (keeps `rejected`), adds `idempotency_key`, lifecycle timestamps, attempt counters, and FIFO partial index.
2. `002_worker_leases.up.sql` — Adds `worker_id`, `lease_token`, `lease_expires_at`, `heartbeat_at`, `next_retry_at`, `failure_type`, `last_error`, and claim/recovery indexes.
3. `002_worker_claim_rpc.up.sql` — Adds atomic `claim_next_task`, `renew_task_lease`, `release_task_lease`, and `recover_expired_leases` RPCs (`SECURITY DEFINER`, fixed `search_path`, `service_role`-only grants).
4. `003_approval_resume.up.sql` — Adds `pending_decision`, `approval_note`, `approval_decided_at`, `approval_decided_by`, `approval_idempotency_key`, and resume index.
5. `004_events_logs_outbox.up.sql` — Adds `task_events`, `task_execution_logs`, `task_retry_history`, `outbox_events`, `draft_audit_version` / `audit_version`, and deterministic pagination indexes.
6. `004_events_outbox_rpc.up.sql` — Adds atomic task lifecycle RPCs (`create_task_with_outbox`, `submit_task_approval_atomic`, `cancel_task_atomic`, `retry_task_atomic`, `commit_task_transition`) and destination-scoped, leased outbox RPCs (`claim_outbox_events`, `apply_draft_audit_outbox`, `fail_outbox_event`, `recover_expired_outbox_events`).
7. `005_task_version.up.sql` — Adds `tasks.task_version bigint NOT NULL DEFAULT 1` and `BEFORE UPDATE` trigger `trg_tasks_bump_version` so every task mutation increments a strictly monotonic version for Redis cache ordering.
8. `006_observability_and_retention.up.sql` — Adds `outbox_events_archive`, safe bounded `archive_outbox_events()` RPC (for aged `event_bus` pending rows and aged `delivered` `internal_draft_audit` rows), and `get_system_metrics()` aggregate RPC.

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

## Retention & Deletion Strategy

- **`task_events` (`ON DELETE RESTRICT`):** Immutable business lifecycle history. Deleting a row from `public.tasks` is blocked while events exist. Archive/delete intentionally when performing GDPR/user-data erasure.
- **`task_retry_history` (`ON DELETE RESTRICT`):** Strictly records actual failed execution attempts (`automatic` / `terminal`). Graceful shutdowns and lease releases never create retry history rows.
- **`outbox_events` (`ON DELETE RESTRICT`):** Prevents silently dropping undelivered or `dead_letter` events. Phase 4 only claims `destination = 'internal_draft_audit'`; since Phase 6 (Kafka) is skipped, `destination = 'event_bus'` rows remain `pending` until explicitly archived to `public.outbox_events_archive` via `backend/scripts/maintain_outbox.py` (default `--dry-run`).
- **`task_execution_logs` (`ON DELETE CASCADE`):** High-volume diagnostic logs separated from business events; can be pruned safely by `created_at` (e.g., 14–30 day retention) without affecting lifecycle audit history.

## PostgreSQL 17 Validation

Before applying to live Supabase, validate in a disposable `postgres:17` container or wrap the `.up.sql` bodies (without inner `BEGIN`/`COMMIT`) inside a single `BEGIN; ... ROLLBACK;` block in Supabase SQL Editor and run the `pg_proc` security audit query:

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
