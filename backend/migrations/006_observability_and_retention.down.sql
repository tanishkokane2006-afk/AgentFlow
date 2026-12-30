-- Migration 006 (DOWN): Drop observability metrics RPC, archival RPC, and outbox archive table
-- WARNING: Dropping public.outbox_events_archive removes archived outbox payloads.

BEGIN;

DROP FUNCTION IF EXISTS public.get_system_metrics();
DROP FUNCTION IF EXISTS public.archive_outbox_events(text, integer, integer);
DROP TABLE IF EXISTS public.outbox_events_archive;

COMMIT;
