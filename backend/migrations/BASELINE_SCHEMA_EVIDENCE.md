# AgentFlow — Baseline Schema Evidence Reconciliation

> **Status: RESOLVED / SUPERSEDED (Phase 12D)**
>
> The Phase 12B table below is preserved as a historical record of what was recoverable from **repository files alone**. In Phases 12C–12D, the missing baseline details were resolved from verbatim read-only Supabase PostgreSQL 17.12 metadata (`list_tables`, `pg_indexes`, `pg_constraint`, `pg_policies`, explicit table/sequence ACLs, and `START WITH 1 INCREMENT BY 1 NO CYCLE` identity definitions), enabling creation of:
> - [000_base_schema.up.sql](000_base_schema.up.sql) — Fresh-install baseline (pre-`001` state; do **not** run blindly on existing DBs).
> - [000_base_schema.down.sql](000_base_schema.down.sql) — Guarded reverse-order teardown (omits `CASCADE`).
> - [../scripts/init_local_pg_roles.sql](../scripts/init_local_pg_roles.sql) — Disposable local `postgres:17` role stubs only (never for live Supabase).
>
> **Disposable validation (Phase 12D):** `init_local_pg_roles.sql` → `000` → `001`–`006` (including both `002` and `004` RPC files) → `smoke_pg17.sql` → 15-RPC security audit → 9-table RLS audit → table/sequence ACL audit → `verify_worker_schema_ready()` against disposable PostgREST v12.2.3 → full reverse rollback `006`–`000` (`tables=0, funcs=0, triggers=0`) passed cleanly. **This does not establish live Supabase production readiness.**
>
> **Key resolutions vs. Phase 12B unknowns below:**
> - **Identities:** `candidates.id` and `job_postings.id` are `BIGINT GENERATED ALWAYS AS IDENTITY (START WITH 1 INCREMENT BY 1 NO CYCLE)`. `tasks` uses `PRIMARY KEY (task_id)` and `email_drafts` uses `PRIMARY KEY (draft_id)` (no surrogate `id` columns).
> - **Exact constraints:** Original `tasks` status check is literally named `tasks_status_check` (matches `001`'s `DROP CONSTRAINT IF EXISTS tasks_status_check;`). `tasks.user_id` has **no** FK to `auth.users(id)`. `email_drafts.task_id` has `FOREIGN KEY (task_id) REFERENCES public.tasks(task_id) ON DELETE CASCADE` (coexists with `004`'s `ON DELETE RESTRICT` on audit tables).
> - **Exact indexes:** All 18 original indexes (4 PK + 2 UNIQUE + 12 secondary, including 2 `DESC` indexes, 2 `GIN` indexes, and `idx_tasks_session_created`) are reproduced verbatim in `000_base_schema.up.sql`.
> - **ACLs & defaults:** All 4 tables and both identity sequences are owned by `postgres`, RLS enabled (`FORCE` disabled, 0 policies), `service_role` granted exact table (`SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER`) and sequence (`SELECT, UPDATE, USAGE`) privileges without grant option; `PUBLIC`, `anon`, and `authenticated` explicitly revoked. Supabase `public` default ACLs apply only to *future* objects and remain untouched.
> - **Extensions:** None of Supabase's pre-installed extensions (`pg_stat_statements`, `pgcrypto`, `supabase_vault`, `uuid-ossp`) are required; all UUIDs in `002`–`006` use core `pg_catalog.gen_random_uuid()`.
>
> ---
>
> **Historical Phase 12B Header:** Strictly read-only forensic reconciliation of the four pre-migration base tables (`public.candidates`, `public.job_postings`, `public.tasks`, `public.email_drafts`) using repository files and Git history only. Live Supabase was **not** accessed.
>
> **Status legend:**
> - **Verified** — Explicitly defined or enforced by committed SQL migrations, RPC casts/conflicts, or direct queries in repository code.
> - **Inferred** — Strongly suggested by runtime code or Python normalization, but exact PostgreSQL type/precision/constraint is not proven.
> - **Unknown** — Absent from repository files and Git history; must **not** be guessed.

---

## 1. Repository & Git History Search Findings

- `git log --all --stat -- "*.sql" "*schema*" "*supabase*"` shows **zero** baseline `CREATE TABLE` SQL files in any commit.
- `git grep -n -i "CREATE TABLE"` returns only Phase 4 and Phase 6 tables:
  - `public.task_events` (`backend/migrations/004_events_logs_outbox.up.sql:25`)
  - `public.task_execution_logs` (`backend/migrations/004_events_logs_outbox.up.sql:52`)
  - `public.task_retry_history` (`backend/migrations/004_events_logs_outbox.up.sql:77`)
  - `public.outbox_events` (`backend/migrations/004_events_logs_outbox.up.sql:103`)
  - `public.outbox_events_archive` (`backend/migrations/006_observability_and_retention.up.sql:18`)
- Historical README at `64cd741:README.md` (and `fc2c87b:README.md`) states the four `public` tables already existed in Supabase with RLS enabled and `anon`/`authenticated` revoked, without recording their `CREATE TABLE` DDL.
- Commit `4054349` (*"feat: migrate backend to Supabase Postgres and harden lifecycle handling"*) migrated the backend from MongoDB to Supabase Postgres without committing a schema SQL file.

---

## 2. Table: `public.candidates`

| Element | Definition / Evidence | Source | Status | Notes / Conflicts |
| --- | --- | --- | --- | --- |
| Table name | `public.candidates` | `backend/app/db.py:68`, `backend/scripts/seed_data.py:120` | **Verified** | — |
| Column `id` | Exists; queried by `ping_supabase()` and `seed_supabase()` | `backend/app/db.py:68`, `backend/scripts/seed_data.py:123` | **Verified (existence) / Unknown (type & default)** | Could be `bigint GENERATED ALWAYS AS IDENTITY`, `bigserial`, or `uuid`. `serialize_doc()` strips `"id"` (`backend/app/db.py:78`). |
| Column `name` | String values | `backend/app/tools/db_query.py:44,50`, `backend/scripts/seed_data.py:14-33` | **Inferred (`text`)** | Nullability / `CHECK` / max length **Unknown**. |
| Column `email` | String values; upsert conflict target (`on_conflict="email"`) | `backend/scripts/seed_data.py:14-33,120` | **Inferred (`text`) / Verified (`UNIQUE` or PK)** | Exact constraint name and nullability **Unknown**. |
| Column `skills` | Array of strings; queried via PostgREST `.contains()` and `.overlaps()` | `backend/app/tools/db_query.py:41,372,385`, `backend/scripts/seed_data.py:14-33` | **Inferred (`text[]`)** | Default (e.g., `'{}'::text[]`) and nullability **Unknown**. |
| Column `cgpa` | Decimal/numeric values (`6.9`–`9.2`); `db_query.py` converts `Decimal` → `float` | `backend/app/tools/db_query.py:296`, `backend/scripts/seed_data.py:14-33` | **Inferred (`numeric`)** | Exact precision/scale (e.g., `numeric(3,2)` vs `numeric`) and range `CHECK` **Unknown**. |
| Column `branch` | String values from `('CSE','IT','AI&DS','ECE','ME')` | `backend/app/tools/db_query.py:17,67`, `backend/scripts/seed_data.py:14-33` | **Inferred (`text`)** | DB-level `CHECK` constraint vs app-only validation **Unknown**. |
| Column `year` | Integer values (`2025`, `2026`) | `backend/app/tools/db_query.py:51`, `backend/scripts/seed_data.py:14-33` | **Inferred (`integer`)** | Nullability / `CHECK` **Unknown**. |
| Column `experience_months` | Integer values (`1`–`12`) | `backend/app/tools/db_query.py:51`, `backend/scripts/seed_data.py:14-33` | **Inferred (`integer`)** | Default / nullability / `CHECK` **Unknown**. |
| PK / FKs / Extra columns | E.g., `created_at`, `updated_at`, exact PK | Not referenced in repo | **Unknown** | Must not be guessed. |
| Indexes & triggers | E.g., GIN on `skills`, btree on `cgpa`/`branch` | Not referenced in repo | **Unknown** | Must not be guessed. |
| RLS / policies / grants | Docs state RLS enabled and `anon`/`authenticated` revoked | `64cd741:README.md` | **Inferred (policy absent from SQL)** | Exact `CREATE POLICY`, `REVOKE`, `GRANT`, and table owner statements are **Unknown**. |

---

## 3. Table: `public.job_postings`

| Element | Definition / Evidence | Source | Status | Notes / Conflicts |
| --- | --- | --- | --- | --- |
| Table name | `public.job_postings` | `backend/scripts/seed_data.py:121`, `backend/app/tools/db_query.py:29` | **Verified** | — |
| Column `id` | Exists; queried by `seed_supabase()` | `backend/scripts/seed_data.py:124` | **Verified (existence) / Unknown (type & default)** | Exact type (`bigint`/`bigserial`/`uuid`) **Unknown**. |
| Column `code` | String values (`"JOB-101"`..`"JOB-108"`); upsert conflict target (`on_conflict="code"`) | `backend/scripts/seed_data.py:36-45,121` | **Inferred (`text`) / Verified (`UNIQUE` or PK)** | Exact constraint name and nullability **Unknown**. |
| Column `title`, `department`, `location` | String values | `backend/app/tools/db_query.py:31-33,55`, `backend/scripts/seed_data.py:36-45` | **Inferred (`text`)** | Nullability / `CHECK` **Unknown**. |
| Column `employment_type` | String values `'Full-time'`, `'Internship'` | `backend/app/tools/db_query.py:16,66`, `backend/scripts/seed_data.py:36-45` | **Inferred (`text`)** | DB-level `CHECK` vs app-only validation **Unknown**. |
| Column `status` | String values `'open'`, `'closed'` | `backend/app/tools/db_query.py:15,65`, `backend/scripts/seed_data.py:36-45` | **Inferred (`text`)** | Default / DB-level `CHECK` **Unknown**. |
| Column `skills_required` | Array of strings; queried via `.contains()` and `.overlaps()` | `backend/app/tools/db_query.py:41,372,385`, `backend/scripts/seed_data.py:36-45` | **Inferred (`text[]`)** | Default / nullability **Unknown**. |
| Column `min_cgpa` | Decimal/numeric values (`7.0`–`8.0`); `Decimal` normalized to `float` | `backend/app/tools/db_query.py:296`, `backend/scripts/seed_data.py:36-45` | **Inferred (`numeric`)** | Precision/scale / range `CHECK` **Unknown**. |
| PK / FKs / Extra columns | E.g., `created_at`, `updated_at`, exact PK | Not referenced in repo | **Unknown** | Must not be guessed. |
| Indexes & triggers | E.g., GIN on `skills_required`, btree on `status` | Not referenced in repo | **Unknown** | Must not be guessed. |
| RLS / policies / grants | Docs state RLS enabled and `anon`/`authenticated` revoked | `64cd741:README.md` | **Inferred (policy absent from SQL)** | Exact DDL statements **Unknown**. |

---

## 4. Table: `public.tasks` (Pre-Migration `001`)

> Columns added by migrations `001`–`005` (`idempotency_key`, `attempt_count`, `max_attempts`, `queued_at`, `started_at`, `completed_at`, `cancelled_at`, `worker_id`, `lease_token`, `lease_expires_at`, `heartbeat_at`, `next_retry_at`, `failure_type`, `last_error`, `pending_decision`, `approval_note`, `approval_decided_at`, `approval_decided_by`, `approval_idempotency_key`, `draft_audit_version`, `task_version`) are already fully defined in committed migrations and excluded from the unknown baseline.

| Element | Definition / Evidence | Source | Status | Notes / Conflicts |
| --- | --- | --- | --- | --- |
| Table name | `public.tasks` | `001_async_task_statuses.up.sql:10` | **Verified** | — |
| Column `task_id` | `text`; referenced by FKs in `004_events_logs_outbox.up.sql` and upsert `on_conflict="task_id"` | `004_events_logs_outbox.up.sql:27,54,79,105`, `002_worker_claim_rpc.up.sql:30`, `runner.py:100` | **Verified (`text`, PK or `UNIQUE`)** | Whether `task_id` is the PK vs a separate surrogate `id` + `UNIQUE(task_id)` is **Unknown**. |
| Column `session_id` | `text` | `004_events_outbox_rpc.up.sql:16,50`, `runner.py:78` | **Verified (`text`)** | Nullability / default **Unknown**. |
| Column `user_id` | `uuid` (nullable at application boundary) | `004_events_outbox_rpc.up.sql:17,50`, `001_async_task_statuses.up.sql:48` (`WHERE user_id IS NOT NULL`), `schemas.py:130` | **Verified (`uuid`) / Unknown (FK & `NOT NULL`)** | **Historical conflict:** `64cd741` had no auth/login flow; `fc2c87b` added Supabase Auth `user_id`. Whether `user_id` has `REFERENCES auth.users(id)` (and `ON DELETE` rule) is **Unknown**. |
| Column `prompt` | `text` | `004_events_outbox_rpc.up.sql:18,50` | **Verified (`text`)** | Nullability / length `CHECK` **Unknown**. |
| Column `status` | `text` with `CHECK` constraint `tasks_status_check` | `001_async_task_statuses.up.sql:10-26`, `001_async_task_statuses.down.sql:23-35` | **Verified** | Pre-`001` allowed values: `('pending','running','awaiting_approval','completed','rejected','failed')`. Default value **Unknown**. |
| Column `plan` | `jsonb` | `004_events_outbox_rpc.up.sql:443` (`p_updates->'plan'`) | **Verified (`jsonb`)** | `NOT NULL` and `DEFAULT` (e.g., `'[]'::jsonb`) **Unknown** (note: `create_task_with_outbox` omits `plan` from `INSERT`, so it must be nullable or have a `DEFAULT`). |
| Column `steps` | `jsonb` | `004_events_outbox_rpc.up.sql:444` (`p_updates->'steps'`) | **Verified (`jsonb`)** | Same as `plan`: omitted from `create_task_with_outbox` `INSERT`, so nullable or has `DEFAULT`. |
| Column `tool_calls` | `jsonb` | `004_events_outbox_rpc.up.sql:445` (`p_updates->'tool_calls'`) | **Verified (`jsonb`)** | Same as `plan`: omitted from `create_task_with_outbox` `INSERT`, so nullable or has `DEFAULT`. |
| Column `pending_draft` | `jsonb` (nullable) | `004_events_outbox_rpc.up.sql:165,446`, `smoke_pg17.sql:85` (`"pending_draft":null`) | **Verified (`jsonb`, nullable)** | — |
| Column `result` | `text` (nullable) | `004_events_outbox_rpc.up.sql:447` (`p_updates->>'result'`) | **Verified (`text`, nullable)** | — |
| Column `error` | `text` (nullable) | `004_events_outbox_rpc.up.sql:448` (`p_updates->>'error'`) | **Verified (`text`, nullable)** | — |
| Column `step_count` | `integer` | `004_events_outbox_rpc.up.sql:449` (`::integer`) | **Verified (`integer`)** | Omitted from `create_task_with_outbox` `INSERT`, so must be nullable or have `DEFAULT 0`. Exact `DEFAULT` / `NOT NULL` **Unknown**. |
| Column `max_steps` | `integer` | `004_events_outbox_rpc.up.sql:19,51,56` | **Verified (`integer`)** | Exact `DEFAULT` / `NOT NULL` / `CHECK` **Unknown**. |
| Column `created_at` | `timestamptz` | `004_events_outbox_rpc.up.sql:52,59` | **Verified (`timestamptz`)** | Default (e.g., `now()`) and `NOT NULL` **Unknown**. |
| Column `updated_at` | `timestamptz` | `004_events_outbox_rpc.up.sql:52,59` | **Verified (`timestamptz`)** | Default / trigger (`moddatetime`?) **Unknown**. |
| Surrogate `id` | Possible column stripped by `serialize_doc()` | `backend/app/db.py:78` | **Unknown** | Cannot verify existence or type from repo. |
| Pre-`001` indexes & triggers | E.g., `idx_tasks_session_id`, `updated_at` trigger | Not referenced in repo | **Unknown** | Must not be guessed. |
| RLS / policies / grants | Docs state RLS enabled and `anon`/`authenticated` revoked | `64cd741:README.md` | **Inferred (policy absent from SQL)** | Exact DDL statements **Unknown**. |

---

## 5. Table: `public.email_drafts` (Pre-Migration `004`)

> Column `audit_version bigint NOT NULL DEFAULT 0` is added by `004_events_logs_outbox.up.sql:21` and is verified there.

| Element | Definition / Evidence | Source | Status | Notes / Conflicts |
| --- | --- | --- | --- | --- |
| Table name | `public.email_drafts` | `004_events_logs_outbox.up.sql:20`, `004_events_outbox_rpc.up.sql:640` | **Verified** | — |
| Column `draft_id` | `text` with **PK or `UNIQUE`** (`ON CONFLICT (draft_id)`) | `004_events_outbox_rpc.up.sql:644,655`, `runner.py:108`, `repository.py:129` | **Verified (`text`, PK or `UNIQUE`)** | Whether PK vs separate surrogate `id` is **Unknown**. |
| Column `task_id` | `text` | `004_events_outbox_rpc.up.sql:645` | **Verified (`text`) / Unknown (FK)** | Whether `REFERENCES public.tasks(task_id)` exists (and `ON DELETE` rule) is **Unknown**. |
| Column `recipients` | `text[]` (`COALESCE(v_recipients, ARRAY[]::text[])`) | `004_events_outbox_rpc.up.sql:646` | **Verified (`text[]`)** | Nullability / `DEFAULT` **Unknown**. |
| Column `subject` | `text` | `004_events_outbox_rpc.up.sql:647` | **Verified (`text`)** | Nullability / `CHECK` **Unknown**. |
| Column `body` | `text` | `004_events_outbox_rpc.up.sql:648` | **Verified (`text`)** | Nullability / `CHECK` **Unknown**. |
| Column `status` | `text` (`'pending_approval'`, `'approved'`, `'rejected'`) | `004_events_outbox_rpc.up.sql:649,664`, `repository.py:138`, `schemas.py:18` | **Verified (`text`)** | DB-level `CHECK` constraint name/definition **Unknown**. |
| Column `note` | `text` (nullable) | `004_events_outbox_rpc.up.sql:650,657`, `email_draft.py:80` | **Verified (`text`, nullable)** | — |
| Column `created_at` | `timestamptz` | `004_events_outbox_rpc.up.sql:652` | **Verified (`timestamptz`)** | Default / `NOT NULL` **Unknown**. |
| Column `updated_at` | `timestamptz` | `004_events_outbox_rpc.up.sql:653` | **Verified (`timestamptz`)** | Default / trigger **Unknown**. |
| Surrogate `id` | Possible column stripped by `serialize_doc()` | `backend/app/db.py:78` | **Unknown** | Cannot verify from repo. |
| Indexes & triggers | E.g., index on `task_id` or `status` | Not referenced in repo | **Unknown** | Must not be guessed. |
| RLS / policies / grants | Docs state RLS enabled and `anon`/`authenticated` revoked | `64cd741:README.md` | **Inferred (policy absent from SQL)** | Exact DDL statements **Unknown**. |

---

## 6. Supabase Platform Dependencies

1. **Roles:** `anon`, `authenticated`, and `service_role` are explicitly referenced in `002_worker_claim_rpc.up.sql`, `004_events_logs_outbox.up.sql`, `004_events_outbox_rpc.up.sql`, and `006_observability_and_retention.up.sql`. A fresh plain `postgres:17` image does **not** define these roles out of the box (they must exist before running `002`–`006`).
2. **Supabase Auth (`/auth/v1` & `auth.users`):** Required by `backend/app/auth.py:34` (`client.auth.get_user(token)`) and `backend/app/main.py:244-270` (`sign_up`, `sign_in_with_password`). PostgREST alone does not supply `/auth/v1`.
3. **Built-in UUID generation:** Migrations `002`–`006` use `pg_catalog.gen_random_uuid()`, which is built into PostgreSQL 13+ (no `pgcrypto` extension required on PG 17).
