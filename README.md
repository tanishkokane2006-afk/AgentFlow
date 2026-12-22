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

## Limits and Known Issues

- **In-memory checkpoints:** LangGraph's `InMemorySaver` stores paused interrupt checkpoints in RAM. Task logs, plans, tool calls, and draft records persist in MongoDB, but if you restart FastAPI while a task is `awaiting_approval`, resuming that old task returns HTTP `409`.
- **Synchronous execution per request:** `POST /tasks` and `POST /tasks/{id}/approve` wait for the local Ollama run to finish before returning, so the UI shows a spinner during inference rather than token-by-token streaming.
- **Small local model (`qwen2.5:3b`):** Selected because `llama3.1:8b` and `qwen2.5:7b` exceed this machine's 4 GB GPU VRAM and 7.6 GB system RAM. Smaller models occasionally write looser tool filters or extra prose compared to 7B+ models.
- **Draft-only email:** There is intentionally no SMTP/email-sending integration.
- **Single-user local prototype:** No authentication or RBAC is included.
- **Synthetic data only:** All seeded candidates use fake names and `@example.com` addresses.
