-- Migration 001 (UP): Asynchronous task statuses, lifecycle timestamps, and idempotency support
-- Safe & additive: preserves all existing rows and statuses (including 'rejected').
-- Target: public.tasks (Supabase Postgres 17)
-- Rollback: backend/migrations/001_async_task_statuses.down.sql

BEGIN;

-- 1. Expand allowed task statuses to include queued, retrying, and cancelled
--    while keeping all existing statuses (pending, running, awaiting_approval, completed, rejected, failed).
ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_status_check;

ALTER TABLE public.tasks
    ADD CONSTRAINT tasks_status_check
    CHECK (
        status = ANY (ARRAY[
            'pending'::text,
            'queued'::text,
            'running'::text,
            'awaiting_approval'::text,
            'completed'::text,
            'rejected'::text,
            'failed'::text,
            'retrying'::text,
            'cancelled'::text
        ])
    );

-- 2. Add idempotency key and lifecycle / retry metadata columns (all nullable or defaulted for zero-downtime rollout).
ALTER TABLE public.tasks
    ADD COLUMN IF NOT EXISTS idempotency_key text,
    ADD COLUMN IF NOT EXISTS attempt_count integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS max_attempts integer NOT NULL DEFAULT 3,
    ADD COLUMN IF NOT EXISTS queued_at timestamptz,
    ADD COLUMN IF NOT EXISTS started_at timestamptz,
    ADD COLUMN IF NOT EXISTS completed_at timestamptz,
    ADD COLUMN IF NOT EXISTS cancelled_at timestamptz;

ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_attempt_bounds_check;

ALTER TABLE public.tasks
    ADD CONSTRAINT tasks_attempt_bounds_check
    CHECK (attempt_count >= 0 AND max_attempts >= 1);

-- 3. Per-user idempotency uniqueness (only enforced when idempotency_key is supplied).
CREATE UNIQUE INDEX IF NOT EXISTS uq_tasks_user_idempotency
    ON public.tasks (user_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL AND user_id IS NOT NULL;

-- 4. Partial index supporting fast FIFO pickup of runnable tasks by workers (Phase 2).
CREATE INDEX IF NOT EXISTS idx_tasks_runnable_fifo
    ON public.tasks (created_at ASC)
    WHERE status IN ('pending', 'queued', 'retrying');

COMMIT;
