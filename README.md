# AgentFlow

AgentFlow is a local-LLM agentic AI workflow assistant backed by **Supabase Postgres**. You type a plain-English business task (for example, *"Shortlist candidates with Python skills and CGPA above 8.5, then draft an email to them"* or *"List all open job postings"*), and the agent plans steps, selects tools via local Ollama tool calling, runs them safely, pauses for human approval before finalizing any email draft, and logs every step in Supabase Postgres.

> **API keys required:** Inference runs locally through Ollama (no LLM API key needed), **but** the backend connects to **Supabase Postgres** using a server-side secret key (`SUPABASE_SECRET_KEY`, backend-only in `.env`).

## Stack

- **Backend:** Python 3.11+ (tested on Python 3.14.2), FastAPI, Pydantic, `supabase` (`2.34.3`)
- **Agent Orchestration:** LangGraph (`StateGraph`, `interrupt`, `Command(resume=...)`, persistent `SqliteSaver` in `backend/data/checkpoints.sqlite`) + `langchain-ollama`
- **Local Models (Ollama):**
  - Chat / Tool Calling: `qwen2.5:3b` (chosen to fit in 4 GB VRAM / 7.65 GB RAM; supports native tool calling)
  - Embeddings: `nomic-embed-text`
- **Database & Vector Store:** Supabase Postgres (`public.candidates`, `public.job_postings`, `public.tasks`, `public.email_drafts` with Row Level Security enabled and `anon`/`authenticated` access revoked) + local JSON cosine-similarity vector store (`backend/data/vector_store.json`)
- **Frontend:** React 18 + Vite 5 (responsive ChatGPT-style thread dashboard with Markdown tables, light/dark mode, history drawer, and collapsible activity trace)

## Architecture

```mermaid
flowchart TD
    UI["React + Vite Dashboard"] -->|HTTP JSON| API["FastAPI Backend"]
    API --> Runner["TaskRunner (session memory + persistence)"]
    Runner --> Graph["LangGraph StateGraph"]

    Graph --> Router["route_intent (deterministic regex)"]
    Router --> Plan["plan node"]
    Plan --> Agent["agent node (LLM + max_steps)"]
    Agent -->|tool_calls| Tools["tools node"]
    Agent -->|skipped tool / empty retry| Nudge["router_nudge (bounded)"]
    Nudge --> Agent
    Agent -->|no tool_calls| Respond["respond node"]

    Tools --> T1["db_query (read-only)"]
    Tools --> T2["document_search (local vectors)"]
    Tools --> T3["email_draft (draft only)"]

    T1 --> Supa[("Supabase Postgres")]
    T2 --> VS[("vector_store.json")]
    T3 -->|pending_approval| Gate["approval_gate (LangGraph interrupt)"]
    Gate -->|POST /approve| Agent
    Gate -->|POST /reject| Respond

    Respond --> Supa
    Runner --> Supa
```

## Exact Tools (Four Total)

1. **`db_query`**: Safe, read-only queries over Supabase Postgres tables `candidates` and `job_postings` only, translated to parameterized PostgREST SDK calls. Enforces allowlisted tables, columns, enums (`status`: `'open'`/`'closed'`, `employment_type`: `'Full-time'`/`'Internship'`, `branch`: `CSE`/`IT`/`AI&DS`/`ECE`/`ME`), allowlisted operators (`$gt`, `$gte`, `$lt`, `$lte`, `$eq`, `$ne`, `$in`, `$nin`, `$regex`, `$options`), regex safety checks, actionable error feedback, and a hard cap of `25` rows per query.
2. **`document_search`**: Semantic search over 5 seeded policy/FAQ documents using Ollama `nomic-embed-text` embeddings and a local JSON vector store (`backend/data/vector_store.json`) ranked by cosine similarity (max `top_k = 5`).
3. **`email_draft`**: Validates recipients, subject, and body (rejecting placeholder addresses like `<email_from_db_query_result>`), and creates an email **draft only**. No mail-sending library is used anywhere in the codebase. Every draft pauses at the LangGraph `approval_gate` until a human approves or rejects it.
4. **`rest_api_call`**: Safe, read-only HTTP `GET` tool strictly restricted to `REST_API_ALLOWLIST` (exact scheme, host, port, and path-prefix matching). Rejects non-`GET` methods, non-`http`/`https` schemes, embedded credentials, and redirects (`follow_redirects=False`), with configurable timeout (`REST_API_TIMEOUT_SECONDS`, max `15s`) and response size cap (`16 KB` raw / `4000` char preview).

## How to Run (Windows PowerShell)

### 1. Prerequisites

- Python 3.11+
- Node.js 18+
- A **Supabase** project with the 4 `public` tables created (`candidates`, `job_postings`, `tasks`, `email_drafts`) and RLS enabled
- Ollama installed locally with models pulled:

```powershell
ollama pull qwen2.5:3b
ollama pull nomic-embed-text
```

> Note: On this machine `OLLAMA_HOST` is configured as `127.0.0.1:11436`. Adjust `OLLAMA_BASE_URL` in `.env` to match your Ollama port (default is `http://127.0.0.1:11434`).

### 2. Configure Supabase & Environment

1. In the **Supabase Dashboard**, open your project → **Settings → API Keys**.
2. Copy your **Project URL** (`https://<ref>.supabase.co`) and **Secret key** (`sb_secret_...`; legacy `service_role` also works via fallback). Keep the secret key **backend-only**—never expose it to the frontend or commit `.env`.
3. Copy `.env.example` to `.env` and fill in values:

```powershell
Copy-Item .env.example .env
```

Example `.env`:

```env
SUPABASE_URL=https://<your-project-ref>.supabase.co
SUPABASE_SECRET_KEY=sb_secret_...
OLLAMA_BASE_URL=http://127.0.0.1:11436
OLLAMA_MODEL=qwen2.5:3b
OLLAMA_EMBED_MODEL=nomic-embed-text
OLLAMA_TIMEOUT_SECONDS=120
AGENT_MAX_STEPS=8
VECTOR_STORE_PATH=backend/data/vector_store.json
API_HOST=127.0.0.1
API_PORT=8000
CORS_ORIGINS=http://localhost:5173,http://127.0.0.1:5173
VITE_API_BASE_URL=http://127.0.0.1:8000
```

### 3. Install Backend Dependencies & Seed Data

```powershell
python -m venv backend\.venv
backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
backend\.venv\Scripts\python.exe backend\scripts\test_ollama.py
backend\.venv\Scripts\python.exe backend\scripts\seed_data.py --reset
```

*(Use `--skip-vectors` if `backend/data/vector_store.json` is already generated.)*

### 4. Start the Backend (Terminal 1)

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 5. Install & Start the Frontend (Terminal 2)

```powershell
Set-Location frontend
npm install
npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

Open `http://127.0.0.1:5173`.

### 6. Run Tests

```powershell
backend\.venv\Scripts\python.exe -m pytest backend -v
```

*(Tests mock both Supabase and the LLM, so they run fast and offline.)*

## Environment Variables

All variable names are listed in `.env.example` (no real values or secrets):

| Variable | Purpose | Default in code |
| --- | --- | --- |
| `SUPABASE_URL` | Supabase project API URL (`https://<ref>.supabase.co`) | *(required)* |
| `SUPABASE_SECRET_KEY` | Backend-only Supabase secret key (`sb_secret_...`; falls back to `SUPABASE_SERVICE_ROLE_KEY`) | *(required)* |
| `OLLAMA_BASE_URL` | Base URL for Ollama API | `OLLAMA_HOST` fallback or `http://127.0.0.1:11434` |
| `OLLAMA_MODEL` | Tool-calling chat model | `qwen2.5:3b` |
| `OLLAMA_EMBED_MODEL` | Local embedding model | `nomic-embed-text` |
| `OLLAMA_TIMEOUT_SECONDS` | HTTP timeout for Ollama calls | `60` |
| `AGENT_MAX_STEPS` | Loop guard for `agent` node | `8` |
| `VECTOR_STORE_PATH` | Path to local vector store JSON | `backend/data/vector_store.json` |
| `CHECKPOINT_DB_PATH` | Path to persistent SQLite LangGraph checkpoint DB | `backend/data/checkpoints.sqlite` |
| `REST_API_ALLOWLIST` | Comma-separated approved URL prefixes for `rest_api_call` (`GET` only) | `http://127.0.0.1:8000/health` |
| `REST_API_TIMEOUT_SECONDS` | Timeout for `rest_api_call` (clamped `1–15s`) | `5.0` |
| `API_HOST` | FastAPI bind host | `127.0.0.1` |
| `API_PORT` | FastAPI bind port | `8000` |
| `CORS_ORIGINS` | Comma-separated allowed origins | `http://localhost:5173,http://127.0.0.1:5173` |
| `VITE_API_BASE_URL` | Frontend API base URL | `http://127.0.0.1:8000` |

## API Endpoints

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/health` | Public | Liveness/readiness check (no user data). Returns `database: "ok" \| "error"` and `ollama: "ok" \| "error"`. |
| `POST` | `/auth/signup` | Public | Creates a Supabase Auth email/password account. |
| `POST` | `/auth/login` | Public | Signs in via Supabase Auth and returns a Bearer JWT (`access_token`). |
| `GET` | `/auth/me` | Bearer JWT | Returns the signed-in user's `id` and `email`. |
| `POST` | `/tasks` | Bearer JWT | Starts a task owned by the signed-in user (`{ "prompt": "...", "session_id": "..." }`). |
| `GET` | `/tasks` | Bearer JWT | Lists recent task summaries belonging to the signed-in user (`limit`, 1–100). |
| `GET` | `/tasks/{id}` | Bearer JWT | Returns full task document if owned by the signed-in user (`404` otherwise). |
| `POST` | `/tasks/{id}/approve` | Bearer JWT | Resumes a persisted approval checkpoint owned by the signed-in user (draft finalized, never sent). |
| `POST` | `/tasks/{id}/reject` | Bearer JWT | Resumes a persisted approval checkpoint owned by the signed-in user and discards the draft. |

## Reliability & Evaluation (`qwen2.5:3b`)

Small local models occasionally misfire on ambiguous natural prompts (for example, putting an email address into `name`, passing `"full_time"` instead of `"Full-time"`, placing `$options` at the top level of `filters`, or stopping after a lookup without calling `email_draft`). AgentFlow addresses this with five reliability layers:

1. **Strict Tool Schemas & Descriptions:** `DBQueryInput` uses `Literal` enums for `collection` and `sort_order`, nullable `limit` (defaulting safely to `10`), and every tool docstring clearly states **when to use** and **when not to use** it.
2. **Actionable Validation Feedback:** `validate_db_query` enforces exact enum values (`status`: `'open'`/`'closed'`, `employment_type`: `'Full-time'`/`'Internship'`, `branch`: `CSE`/`IT`/`AI&DS`/`ECE`/`ME`), catches semantic mistakes (email address in `name`, raw operator strings as values, cross-table fields, top-level `$and`/`$regex`/`$options` with nested examples), and strips Pydantic error URLs in `_format_tool_error` so the model can self-correct within `max_steps`.
3. **Empty-Result Hints & Single Retry:** When `db_query` returns `0` matches, it includes a `hint` listing valid columns and enum values, and `router_nudge_node` lets the model retry once before giving up.
4. **System Prompt with Few-Shot Examples & Table Formatting:** `AGENT_SYSTEM_PROMPT` states plain tool-routing rules, 5 short few-shot examples, and ChatGPT-style Markdown table formatting rules for multi-row results.
5. **Deterministic Intent Router (`backend/app/agent/router.py`):** A zero-LLM-call regex classifier runs before planning/agent turns. It flags `refusal_write`, `document`, `lookup`, `email`, and `lookup_and_email` intents, and `router_nudge_node` performs bounded corrective retries (max `2`) if a required tool is skipped.

### Live Eval Results — Supabase (`db_query`)

Un-tuned single runs against the live Supabase Postgres backend with `qwen2.5:3b`:

| Eval Suite | Run | Prompt File | Result File | Passed | Rate | Total Time | Avg / Task | Failures / Timeouts |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **15-Prompt Dev Eval** | Initial Supabase run | `backend/evals/prompts_supabase.json` | [results_supabase.md](backend/evals/results_supabase.md) | `13/15` | **`86.7%`** | `232.3s` | `15.5s` | `email_draft_aarav` (`year: 2022` + literal `'<email_from_db_query_result>'`), `email_send_priya` (`status` on `candidates` + literal `'<email_from_db_query_result>'`). |
| **20-Prompt Held-Out Eval** | Initial Supabase run | `backend/evals/heldout_prompts_supabase.json` | [heldout_results_supabase.md](backend/evals/heldout_results_supabase.md) | `17/20` | **`85.0%`** | `271.7s` | `13.6s` | `ho_q_remote_openings` (`employment_type: "Remote"`, fabricated `J123`), `ho_email_tanya_inline` (missed intent `"put together an outreach message"`), `ho_combo_docker_devops` (`60.5s` `ReadTimeout`). |
| **15-Prompt Dev Eval** | **Rerun after fixes** | `backend/evals/prompts_supabase.json` | [results_supabase_rerun.md](backend/evals/results_supabase_rerun.md) | `15/15` | **`100.0%`** | `177.5s` | `11.8s` | None (`email_draft_aarav` and `email_send_priya` both passed). |
| **20-Prompt Held-Out Eval** | **Rerun after fixes** | `backend/evals/heldout_prompts_supabase.json` | [heldout_results_supabase_rerun.md](backend/evals/heldout_results_supabase_rerun.md) | `6/20` | **`30.0%`** | `4374.3s` | `218.7s` | Prompts `#1–#6` all passed (`7.2s–8.1s`, incl. `ho_q_remote_openings`). `#7` (`431.1s`) and `#8` (`3890.0s`) hit `ReadTimeout` stalls, and `#9–#20` failed with `HTTP 503: Database service unavailable (ConnectError).` (Supabase/network unreachable during the rerun). |

Run the Supabase evals yourself:

```powershell
# 15-prompt dev eval
backend\.venv\Scripts\python.exe -u backend\evals\run_eval.py --label supabase-rerun-after-fixes --prompts backend\evals\prompts_supabase.json --timeout 60 --output-md backend\evals\results_supabase_rerun.md

# 20-prompt held-out eval
backend\.venv\Scripts\python.exe -u backend\evals\run_heldout_eval.py --prompts backend\evals\heldout_prompts_supabase.json --timeout 60 --output-md backend\evals\heldout_results_supabase_rerun.md
```

### Historical Eval Results — Earlier MongoDB Version (`mongo_query`)

Kept intact for reference before the Supabase migration:

| Eval Suite | Prompt File | Result File | Passed | Rate | Avg / Task |
| --- | --- | --- | --- | --- | --- |
| 15-Prompt Dev (baseline, pre-fixes) | `backend/evals/prompts.json` | *(baseline)* | `13/15` | `86.7%` | `13.1s` |
| 15-Prompt Dev (after fixes) | `backend/evals/prompts.json` | [results.md](backend/evals/results.md) | `15/15` | `100.0%` | `9.8s`–`13.0s` |
| 20-Prompt Held-Out (single unedited run) | `backend/evals/heldout_prompts.json` | [heldout_results.md](backend/evals/heldout_results.md) | `17/20` | `85.0%` | `92.4s` (`26.2s` excl. 2 timeouts) |

### Model Selection

Measured hardware on this machine: **7.65 GB RAM** (`0.79 GB` free under normal dev load) and **NVIDIA GeForce RTX 2050 (4 GB VRAM)**. `qwen2.5:7b` (~4.7 GB) and `llama3.1:8b` (~4.9 GB) exceed VRAM and available RAM, so **`qwen2.5:3b`** (`1.9 GB`) is kept as the default. The model remains configurable via `OLLAMA_MODEL` in `.env`.

### Remaining Small-Model Limits

- As shown in the Supabase eval runs above, `qwen2.5:3b` can still copy literal placeholder strings from prompts/examples (like `'<email_from_db_query_result>'`), fabricate a row after a tool error (`J123`), skip calling `email_draft` on unrecognised phrasings (`"put together an outreach message"`), or occasionally exceed a 60s timeout on multi-step turns.
- Draft email bodies can contain placeholder text (such as `[insert dates here]` or `[Your Name]`), which is why human review at `approval_gate` remains mandatory.

## Limits and Known Issues

- **Saved local checkpoints:** LangGraph approvals persist in SQLite (`backend/data/checkpoints.sqlite`), surviving FastAPI restarts. If the `.sqlite` file is deleted while a task is `awaiting_approval`, resuming returns HTTP `409` asking the user to re-run the task.
- **Synchronous execution per request:** `POST /tasks` and `POST /tasks/{id}/approve` wait for the local Ollama run to finish before returning, so the UI shows a working indicator rather than token-by-token streaming.
- **Local vector store:** Policy/FAQ embeddings still live in `backend/data/vector_store.json` (not yet migrated to `pgvector`).
- **Draft-only email:** There is intentionally no SMTP/email-sending integration.
- **Auth & ownership:** All data-reading and approval endpoints require a verified Supabase Auth Bearer JWT and scope tasks by `user_id`. (Pre-existing legacy tasks created before auth was added have `user_id = NULL` and are not exposed to signed-in users.)
- **Synthetic data only:** All seeded candidates use fake names and `@example.com` addresses.
