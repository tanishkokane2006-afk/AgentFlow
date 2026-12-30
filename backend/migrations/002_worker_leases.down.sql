-- Migration 002 (DOWN): Revert worker lease and retry scheduling columns

BEGIN;

DROP INDEX IF EXISTS public.idx_tasks_expired_leases;
DROP INDEX IF EXISTS public.idx_tasks_claim_ready;

ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_failure_type_check;

ALTER TABLE public.tasks
    DROP COLUMN IF EXISTS last_error,
    DROP COLUMN IF EXISTS failure_type,
    DROP COLUMN IF EXISTS next_retry_at,
    DROP COLUMN IF EXISTS heartbeat_at,
    DROP COLUMN IF EXISTS lease_expires_at,
    DROP COLUMN IF EXISTS lease_token,
    DROP COLUMN IF EXISTS worker_id;

COMMIT;
