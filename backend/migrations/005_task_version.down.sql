-- Migration 005 (DOWN): Remove monotonic task_version trigger, function, and column

BEGIN;

DROP TRIGGER IF EXISTS trg_tasks_bump_version ON public.tasks;
DROP FUNCTION IF EXISTS public.bump_task_version();

ALTER TABLE public.tasks
    DROP CONSTRAINT IF EXISTS tasks_task_version_check;

ALTER TABLE public.tasks
    DROP COLUMN IF EXISTS task_version;

COMMIT;
