-- Migration 000 (DOWN): Drop baseline AgentFlow tables in reverse dependency order
--
-- WARNING: Destructive — drops public.email_drafts, public.tasks, public.job_postings,
-- and public.candidates along with all data and identity sequences.
-- Intentionally omits CASCADE so rollback fails safely if migrations 004..006 tables
-- (task_events, task_execution_logs, task_retry_history, outbox_events) are still present.
-- Run strictly AFTER rolling back 006 -> 005 -> 004_rpc -> 004 -> 003 -> 002_rpc -> 002 -> 001.

BEGIN;

DROP TABLE IF EXISTS public.email_drafts;
DROP TABLE IF EXISTS public.tasks;
DROP TABLE IF EXISTS public.job_postings;
DROP TABLE IF EXISTS public.candidates;

COMMIT;
