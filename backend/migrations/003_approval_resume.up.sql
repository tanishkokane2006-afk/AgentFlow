-- Migration 003 (UP): Async human approval decision metadata for worker-driven checkpoint resume
-- Safe & additive: preserves all existing rows, statuses, and drafts.
-- Depends on: 001_async_task_statuses.up.sql, 002_worker_leases.up.sql
-- Rollback: backend/migrations/003_approval_resume.down.sql

BEGIN;

ALTER TABLE public.tasks
    ADD COLUMN IF NOT EXISTS pending_decision text,
    ADD COLUMN IF NOT EXISTS approval_note text,
    ADD COLUMN IF NOT EXISTS approval_decided_at timestamptz,
    ADD COLUMN IF NOT EXISTS approval_decided_by uuid,
    ADD COLUMN IF NOT EXISTS approval_idempotency_key text;

ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_pending_decision_check;

ALTER TABLE public.tasks
    ADD CONSTRAINT tasks_pending_decision_check
    CHECK (
        pending_decision IS NULL
        OR pending_decision = ANY (ARRAY['approved'::text, 'rejected'::text])
    );

-- Fast inspection of queued/retrying approval resume tasks.
CREATE INDEX IF NOT EXISTS idx_tasks_pending_resumes
    ON public.tasks (approval_decided_at ASC)
    WHERE status IN ('queued', 'retrying') AND pending_decision IS NOT NULL;

COMMIT;
