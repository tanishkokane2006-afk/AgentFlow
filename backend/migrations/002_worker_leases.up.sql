-- Migration 002 (UP): Worker lease, heartbeat, fencing token, and retry scheduling columns
-- Safe & additive: preserves all existing rows and statuses.
-- Depends on: 001_async_task_statuses.up.sql
-- Rollback: backend/migrations/002_worker_leases.down.sql

BEGIN;

ALTER TABLE public.tasks
    ADD COLUMN IF NOT EXISTS worker_id text,
    ADD COLUMN IF NOT EXISTS lease_token uuid,
    ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz,
    ADD COLUMN IF NOT EXISTS heartbeat_at timestamptz,
    ADD COLUMN IF NOT EXISTS next_retry_at timestamptz,
    ADD COLUMN IF NOT EXISTS failure_type text,
    ADD COLUMN IF NOT EXISTS last_error text;

ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_failure_type_check;

ALTER TABLE public.tasks
    ADD CONSTRAINT tasks_failure_type_check
    CHECK (
        failure_type IS NULL
        OR failure_type = ANY (ARRAY['transient'::text, 'timeout'::text, 'permanent'::text])
    );

-- Fast pickup for queued/retrying tasks ready to run.
CREATE INDEX IF NOT EXISTS idx_tasks_claim_ready
    ON public.tasks (next_retry_at ASC NULLS FIRST, created_at ASC)
    WHERE status IN ('queued', 'retrying');

-- Fast detection of expired running leases for crash recovery.
CREATE INDEX IF NOT EXISTS idx_tasks_expired_leases
    ON public.tasks (lease_expires_at ASC)
    WHERE status = 'running' AND lease_expires_at IS NOT NULL;

COMMIT;
