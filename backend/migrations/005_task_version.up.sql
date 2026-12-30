-- Migration 005 (UP): Dedicated monotonic task_version counter incremented on every task mutation
--
-- Why this exists:
--   A composite formula (e.g. draft_audit_version * 1000 + attempt_count) can overflow or fail to
--   advance on mutations such as cancel, manual retry, approval enqueue, or draft-less completion.
--   A BEFORE UPDATE trigger guarantees EVERY update to public.tasks (RPC, REST, or manual fix)
--   atomically increments task_version.
--
-- Safe & additive: preserves all existing rows (initialized to task_version = 1).
-- Depends on: 001..004
-- Rollback: backend/migrations/005_task_version.down.sql

BEGIN;

ALTER TABLE public.tasks
    ADD COLUMN IF NOT EXISTS task_version bigint NOT NULL DEFAULT 1;

ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_task_version_check;

ALTER TABLE public.tasks
    ADD CONSTRAINT tasks_task_version_check
    CHECK (task_version >= 1);

CREATE OR REPLACE FUNCTION public.bump_task_version()
RETURNS trigger
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
BEGIN
    NEW.task_version := OLD.task_version + 1;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_tasks_bump_version ON public.tasks;

CREATE TRIGGER trg_tasks_bump_version
    BEFORE UPDATE ON public.tasks
    FOR EACH ROW
    EXECUTE FUNCTION public.bump_task_version();

COMMIT;
