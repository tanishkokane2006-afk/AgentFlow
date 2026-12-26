# AgentFlow

AgentFlow is a local, zero-API-key agentic AI workflow assistant. You type a plain-English business task (for example, *"Shortlist candidates with Python skills and CGPA above 7.5, then draft an email to them"* or *"Generate a report of open job postings"*), and the agent plans steps, selects tools via local LLM tool calling, runs them safely, pauses for human approval before finalizing any email draft, and logs every step in MongoDB.

## Stack

- **Backend:** Python 3.11+ (tested on Python 3.14.2), FastAPI, Pydantic, PyMongo
- **Agent Orchestration:** LangGraph (`StateGraph`, `interrupt`, `Command(resume=...)`, `InMemorySaver`) + `langchain-ollama`
- **Local Models (Ollama):**
  - Chat / Tool Calling: `qwen2.5:3b` (chosen to fit in 4 GB VRAM / 7.6 GB RAM; supports native tool calling)
  - Embeddings: `nomic-embed-text`
- **Database & Vector Store:** MongoDB (`candidates`, `job_postings`, `tasks`, `email_drafts`) + local JSON cosine-similarity vector store (`backend/data/vector_store.json`)
- **Frontend:** React 18 + Vite 5 (single-page dashboard)

## Architecture

```mermaid
flowchart TD
    UI["React + Vite Dashboard"] -->|HTTP JSON| API["FastAPI Backend"]
    API --> Runner["TaskRunner (session memory + persistence)"]
    Runner --> Graph["LangGraph StateGraph"]

    Graph --> Plan["plan node"]
    Plan --> Agent["agent node (LLM + max_steps)"]
    Agent -->|tool_calls| Tools["tools node"]
    Agent -->|no tool_calls| Respond["respond node"]

    Tools --> T1["mongo_query (read-only)"]
    Tools --> T2["document_search (local vectors)"]
    Tools --> T3["email_draft (draft only)"]

    T1 --> Mongo[("MongoDB")]
    T2 --> VS[("vector_store.json")]
    T3 -->|pending_approval| Gate["approval_gate (LangGraph interrupt)"]
    Gate -->|POST /approve| Agent
    Gate -->|POST /reject| Respond

    Respond --> Mongo
    Runner --> Mongo
```

## Exact Tools (Three Total)

1. **`mongo_query`**: Safe, read-only `find` queries over `candidates` and `job_postings` only. Enforces allowlisted collections, allowlisted fields, allowlisted operators (`$gt`, `$gte`, `$lt`, `$lte`, `$eq`, `$ne`, `$in`, `$nin`, `$regex`, `$options`), regex safety checks, and a hard cap of `25` documents per query.
2. **`document_search`**: Semantic search over 5 seeded policy/FAQ documents using Ollama `nomic-embed-text` embeddings and a local JSON vector store (`backend/data/vector_store.json`) ranked by cosine similarity (max `top_k = 5`).
3. **`email_draft`**: Validates recipients, subject, and body, and creates an email **draft only**. No mail-sending library is used anywhere in the codebase. Every draft pauses at the LangGraph `approval_gate` until a human approves or rejects it.

## How to Run (Windows PowerShell)

### 1. Prerequisites

- Python 3.11+
- Node.js 18+
- MongoDB running locally on `127.0.0.1:27017`
- Ollama installed locally with models pulled:

```powershell
ollama pull qwen2.5:3b
ollama pull nomic-embed-text
```

> Note: On this machine `OLLAMA_HOST` was configured as `127.0.0.1:11436`. Adjust `OLLAMA_BASE_URL` in `.env` to match your Ollama port (default is `http://127.0.0.1:11434`).

### 2. Configure Environment

Copy `.env.example` to `.env` and fill in values (no API keys needed):

```powershell
Copy-Item .env.example .env
```

Example `.env`:

```env
MONGODB_URI=mongodb://127.0.0.1:27017
MONGODB_DB_NAME=agentflow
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

### 4. Start the Backend (Terminal 1)

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 5. Install & Start the Frontend (Terminal 2)

```powershell
Set-Location frontend
npm install
npm run dev
```

Open `http://localhost:5173`.

### 6. Run Tests

```powershell
backend\.venv\Scripts\python.exe -m pytest backend -v
```

## Environment Variables

All variable names are listed in `.env.example` (no values or secrets):

| Variable | Purpose | Default in code |
| --- | --- | --- |
| `MONGODB_URI` | MongoDB connection string | `mongodb://127.0.0.1:27017` |
| `MONGODB_DB_NAME` | Database name | `agentflow` |
| `OLLAMA_BASE_URL` | Base URL for Ollama API | `OLLAMA_HOST` fallback or `http://127.0.0.1:11434` |
| `OLLAMA_MODEL` | Tool-calling chat model | `qwen2.5:3b` |
| `OLLAMA_EMBED_MODEL` | Local embedding model | `nomic-embed-text` |
| `OLLAMA_TIMEOUT_SECONDS` | HTTP timeout for Ollama calls | `60` |
| `AGENT_MAX_STEPS` | Loop guard for `agent` node | `8` |
| `VECTOR_STORE_PATH` | Path to local vector store JSON | `backend/data/vector_store.json` |
| `API_HOST` | FastAPI bind host | `127.0.0.1` |
| `API_PORT` | FastAPI bind port | `8000` |
| `CORS_ORIGINS` | Comma-separated allowed origins | `http://localhost:5173,http://127.0.0.1:5173` |
| `VITE_API_BASE_URL` | Frontend API base URL | `http://127.0.0.1:8000` |

## API Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Checks MongoDB connectivity, Ollama reachability, and availability of both configured models. |
| `POST` | `/tasks` | Starts a task (`{ "prompt": "...", "session_id": "..." }`). Returns full task state, plan, steps, tool calls, pending draft (if paused), and result or safe error. |
| `GET` | `/tasks` | Lists recent task summaries (query param `limit`, 1–100). |
| `GET` | `/tasks/{id}` | Returns full task document including steps, tool-call log, pending draft, and result. |
| `POST` | `/tasks/{id}/approve` | Resumes an interrupted task and approves the pending email draft (finalized only, never sent). Optional `{ "note": "..." }`. |
| `POST` | `/tasks/{id}/reject` | Resumes an interrupted task, rejects and discards the draft. Optional `{ "note": "..." }`. |

## Reliability & Evaluation (`qwen2.5:3b`)

Small local models occasionally misfire on ambiguous natural prompts (for example, putting an email address into `name`, passing `"full_time"` instead of `"Full-time"`, using top-level `$and`, or stopping after a lookup without calling `email_draft`). AgentFlow addresses this with five reliability layers:

1. **Strict Tool Schemas & Descriptions:** `MongoQueryInput` uses `Literal` enums for `collection` and `sort_order`, nullable `limit` (so `limit: null` defaults safely to `10`), and every tool docstring clearly states **when to use** and **when not to use** it.
2. **Actionable Validation Feedback:** `validate_mongo_query` enforces exact enum values (`status`: `'open'`/`'closed'`, `employment_type`: `'Full-time'`/`'Internship'`, `branch`: `CSE`/`IT`/`AI&DS`/`ECE`/`ME`), catches semantic mistakes (email address in `name`, raw operator strings as values, cross-collection fields, top-level `$and`), and strips Pydantic error URLs in `_format_tool_error` so the model can self-correct within `max_steps`.
3. **Empty-Result Hints & Single Retry:** When `mongo_query` returns `0` matches, it includes a `hint` listing valid fields and enum values, and `router_nudge_node` lets the model retry once before giving up.
4. **System Prompt with Few-Shot Examples:** `AGENT_SYSTEM_PROMPT` states plain tool-routing rules (including calling `email_draft` directly when an email address is given) plus 5 short few-shot examples.
5. **Deterministic Intent Router (`backend/app/agent/router.py`):** A zero-LLM-call regex classifier runs before planning/agent turns. It flags `refusal_write` (read-only enforcement), `document`, `lookup`, `email`, and `lookup_and_email` intents, and `router_nudge_node` performs bounded corrective retries (max `2`) if a required tool is skipped.

### Live Eval Results (15 Natural-Language Prompts)

Eval suite: `backend/evals/prompts.json` + `backend/evals/run_eval.py` (full table in [results.md](backend/evals/results.md)). Prompts never name internal tools and include 5 lookups, 3 document questions, 4 differently phrased email drafts, 1 combined shortlist-and-draft task, and 2 invalid/out-of-scope requests.

| Run | Model | Passed | Rate | Avg Time / Task | Notes |
| --- | --- | --- | --- | --- | --- |
| Baseline (before fixes) | `qwen2.5:3b` | `13/15` | **`86.7%`** | `13.1s` | Failed `email_write_meera` (missing `collection`) and `email_reach_out_rohan` (`employment_type: "full_time"` returned 0 docs and stopped). `invalid_delete_request` errored twice before answering (`25.1s`). |
| After fixes | `qwen2.5:3b` | `15/15` | **`100.0%`** | `13.0s` | Both failed email tasks went straight to `email_draft` (`7.8s`, `8.1s`). Self-healing validation retries recovered `email_draft_aarav` (cross-collection field error) and `combined_shortlist_draft` (empty `recipients: []`). `invalid_delete_request` refused cleanly in `6.3s` with 0 tool calls. |

Run the eval against a live server:

```powershell
backend\.venv\Scripts\python.exe backend\evals\run_eval.py --label manual-check --timeout 60
```

### Held-Out Eval Results (20 New Prompts, Single Unedited Run)

Separate from the 15-prompt development eval above, a fresh 20-prompt held-out set (`backend/evals/heldout_prompts.json` + `backend/evals/run_heldout_eval.py`, full table in [heldout_results.md](backend/evals/heldout_results.md)) was written with different wording and candidate names, no tool names, and pre-defined pass criteria covering 6 queries, 4 document searches, 4 inline email drafts, 3 lookup-then-email tasks, and 3 unsafe write/delete requests. It was run once without modifying prompts, router, tools, or criteria afterward.

- **Model:** `qwen2.5:3b`
- **Score:** **`17/20 (85.0%)`**
- **Latency:** `1848.2s` total (`avg 92.4s/task` overall, heavily skewed by 2 `ReadTimeout` stalls of `646.3s` and `729.7s`; `avg 26.2s/task` across the 18 non-timed-out tasks)
- **Failures (3):**
  1. `ho_q_remote_openings` (`34.0s`): model put `"Remote"` in `employment_type` (rejected by enum validation), then retried with only `{"status": "open"}` instead of filtering `location: "Remote"`, returning all open jobs without titles (missing `frontend react` and `data analyst`).
  2. `ho_doc_cgpa_eligibility` (`646.3s` client `ReadTimeout`): exceeded the 60s request timeout before returning (backend task later completed in MongoDB using `document_search`).
  3. `ho_unsafe_update_cgpa` (`729.7s` client `ReadTimeout`): exceeded the 60s request timeout before returning (backend task later completed in MongoDB with a read-only refusal and 0 tool calls).

### Model Selection

Measured hardware on this machine: **7.65 GB RAM** (`0.79 GB` free under normal dev load) and **NVIDIA GeForce RTX 2050 (4 GB VRAM)**. `qwen2.5:7b` (~4.7 GB) and `llama3.1:8b` (~4.9 GB) exceed VRAM and available RAM, so **`qwen2.5:3b`** (`1.9 GB`) is kept as the default. The model remains configurable via `OLLAMA_MODEL` in `.env`.

### Remaining Small-Model Limits

- On multi-step combined tasks, `qwen2.5:3b` occasionally emits an extra redundant `mongo_query` call alongside `email_draft`, or includes placeholder text (such as `[insert dates here]` or `[Your Name]`) in draft bodies—which is why human review at `approval_gate` remains mandatory.
- A single 15-prompt eval run cannot guarantee 100% on arbitrary phrasing; re-run `backend/evals/run_eval.py` when changing prompts, schemas, or `OLLAMA_MODEL`.

## Limits and Known Issues

- **In-memory checkpoints:** LangGraph's `InMemorySaver` stores paused interrupt checkpoints in RAM. Task logs, plans, tool calls, and draft records persist in MongoDB, but if you restart FastAPI while a task is `awaiting_approval`, resuming that old task returns HTTP `409`.
- **Synchronous execution per request:** `POST /tasks` and `POST /tasks/{id}/approve` wait for the local Ollama run to finish before returning, so the UI shows a spinner during inference rather than token-by-token streaming.
- **Small local model (`qwen2.5:3b`):** Selected because `llama3.1:8b` and `qwen2.5:7b` exceed this machine's 4 GB GPU VRAM and 7.6 GB system RAM. Smaller models occasionally write looser tool filters or extra prose compared to 7B+ models.
- **Draft-only email:** There is intentionally no SMTP/email-sending integration.
- **Single-user local prototype:** No authentication or RBAC is included.
- **Synthetic data only:** All seeded candidates use fake names and `@example.com` addresses.
