-- Migration 003 (DOWN): Revert async approval decision metadata columns

BEGIN;

DROP INDEX IF EXISTS public.idx_tasks_pending_resumes;

ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_pending_decision_check;

ALTER TABLE public.tasks
    DROP COLUMN IF EXISTS approval_idempotency_key,
    DROP COLUMN IF EXISTS approval_decided_by,
    DROP COLUMN IF EXISTS approval_decided_at,
    DROP COLUMN IF EXISTS approval_note,
    DROP COLUMN IF EXISTS pending_decision;

COMMIT;
