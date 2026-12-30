-- Migration 002 RPC (DOWN): Drop worker leasing RPC functions

BEGIN;

DROP FUNCTION IF EXISTS public.recover_expired_leases(integer);
DROP FUNCTION IF EXISTS public.release_task_lease(text, text, uuid, text);
DROP FUNCTION IF EXISTS public.renew_task_lease(text, text, uuid, integer);
DROP FUNCTION IF EXISTS public.claim_next_task(text, integer);

COMMIT;
