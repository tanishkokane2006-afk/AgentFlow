-- Migration 001 (DOWN): Revert asynchronous task statuses and lifecycle columns
-- WARNING: Will fail safely if any rows still have status IN ('queued', 'retrying', 'cancelled').
-- Resolve or delete those rows intentionally before rolling back.

BEGIN;

DROP INDEX IF EXISTS public.idx_tasks_runnable_fifo;
DROP INDEX IF EXISTS public.uq_tasks_user_idempotency;

ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_attempt_bounds_check;

ALTER TABLE public.tasks
    DROP COLUMN IF EXISTS cancelled_at,
    DROP COLUMN IF EXISTS completed_at,
    DROP COLUMN IF EXISTS started_at,
    DROP COLUMN IF EXISTS queued_at,
    DROP COLUMN IF EXISTS max_attempts,
    DROP COLUMN IF EXISTS attempt_count,
    DROP COLUMN IF EXISTS idempotency_key;

ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_status_check;

ALTER TABLE public.tasks
    ADD CONSTRAINT tasks_status_check
    CHECK (
        status = ANY (ARRAY[
            'pending'::text,
            'running'::text,
            'awaiting_approval'::text,
            'completed'::text,
            'rejected'::text,
            'failed'::text
        ])
    );

COMMIT;
