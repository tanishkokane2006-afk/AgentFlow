# How AgentFlow Works

This guide explains every part of AgentFlow in plain English, points to the exact files and functions, walks through one full task step by step, and includes 15 likely interview questions with short answers.

---

## 1. The Big Picture

AgentFlow turns a plain-English request into a controlled multi-step workflow:

1. FastAPI validates the request with Pydantic (`backend/app/schemas.py`, `backend/app/main.py`).
2. `TaskRunner` (`backend/app/agent/runner.py`) creates a task row in **Supabase Postgres**, loads recent memory for that `session_id`, and invokes the compiled LangGraph graph.
3. The LangGraph graph (`backend/app/agent/graph.py`) moves through stateful nodes: `route_intent` → `plan` → `agent` → `tools` → `approval_gate` (only for email drafts) → `respond`, with a bounded `router_nudge` loop back to `agent` when a required tool is skipped or a `db_query` returns 0 rows.
4. Every step, tool call, argument, result preview, timing, and approval decision is persisted in Supabase Postgres (`public.tasks` and `public.email_drafts`).
5. The React dashboard (`frontend/src/App.jsx`) renders a responsive ChatGPT-style thread with clean Markdown tables (plus auto-table conversion for legacy key-value bullet walls), light/dark theme toggle, a single status popover, mobile history drawer, approval cards, and a collapsible **Activity & Details** drawer.

---

## 2. The Graph & State

- **State schema:** `AgentState` in `backend/app/agent/state.py`. It is a `TypedDict` holding:
  - `task_id`, `session_id`, `user_prompt`
  - `intent`, `required_tools`, `inline_emails`: set by `route_intent_node` using `classify_intent` (`backend/app/agent/router.py`)
  - `router_retries`, `empty_result_retries`: counters bounding automatic retry nudges
  - `plan`: list of short step strings produced by `plan_node`
  - `messages`: conversation message list using LangGraph's `add_messages` reducer so every node appends rather than overwrites
  - `step_count` and `max_steps`: loop protection
  - `steps`: ordered execution trace (`step`, `node`, `message`, `timestamp`)
  - `tool_calls`: structured tool-call log (`call_id`, `tool_name`, `arguments`, `status`, `result_preview`, `duration_ms`, `timestamp`)
  - `pending_draft`, `approval_decision`, `approval_note`
  - `final_response`, `error`, `status`
- **Graph builder:** `build_agent_graph` in `backend/app/agent/graph.py`.
  - `START` → `route_intent` → `plan`
  - `plan` → `agent` (or `respond` if planning failed)
  - `agent` → `tools` if the LLM returned `tool_calls`, `router_nudge` if a required tool was skipped or `db_query` returned 0 results (bounded by `MAX_ROUTER_RETRIES = 2`, `MAX_EMPTY_RESULT_RETRIES = 1`, and `max_steps`), otherwise `respond`
  - `router_nudge` → `agent`
  - `tools` → `approval_gate` if `email_draft` created a `pending_approval` draft, otherwise back to `agent`
  - `approval_gate` → `agent` on approve (to produce a clean final summary), or `respond` on reject (draft discarded)
  - `respond` → `END`

### 2b. Intent Router, Validation Feedback & Retry Loop

- **Deterministic intent router (`classify_intent` in `backend/app/agent/router.py`):** Runs in `route_intent_node` with zero extra LLM calls. Simple regex rules detect `email`, `lookup_and_email`, `lookup`, `document`, `refusal_write` (delete/modify requests), and `general`. Policy questions about emails (e.g., *"What is our policy on automated outreach emails?"*) are explicitly routed to `document_search` instead of `email_draft`.
- **Schema validation with actionable feedback (`validate_db_query` in `backend/app/tools/db_query.py`, `_format_tool_error` in `backend/app/agent/graph.py`):** When the LLM supplies a wrong column (e.g., `title` on `candidates`), bad enum casing (e.g., `"full_time"` instead of `"Full-time"`), an email address inside `name`, a raw operator string as a value (e.g., `{"skills": "$eq"}`), top-level `$and`, top-level `$regex`/`$options` (returns nested example), or a missing required argument, AgentFlow returns a short error naming the exact allowed columns/values (stripping Pydantic docs URLs) so the model can self-correct on its next turn.
- **Empty-result retry (`execute_db_query` + `router_nudge_node`):** If `db_query` returns `0` matches, the response includes a `hint` with valid columns and enum values. If the model tries to give up immediately, `route_after_agent` routes through `router_nudge_node` once (`MAX_EMPTY_RESULT_RETRIES = 1`) to let it retry with corrected filters.
- **Required-tool enforcement (`router_nudge_node`):** If the LLM stops without calling a tool required by the intent router (such as `email_draft` on a draft/write/send/email request), `router_nudge_node` appends a short corrective `HumanMessage` (including any inline or previously queried email addresses) up to `MAX_ROUTER_RETRIES = 2` times before finishing.

---

## 3. Supabase Postgres Layer & LLM Tool Calling

- **Database client (`backend/app/db.py`):** Initializes a singleton backend-only Supabase client using `SUPABASE_URL` and `SUPABASE_SECRET_KEY` (with fallback to legacy `SUPABASE_SERVICE_ROLE_KEY`). `ping_supabase()` checks connectivity via a lightweight `candidates` select for `/health`.
- **Security:** All 4 tables (`candidates`, `job_postings`, `tasks`, `email_drafts`) have **Row Level Security (RLS) enabled** and all privileges revoked from `anon` and `authenticated`. Only the FastAPI backend accesses Supabase using its secret key—never the browser.
- **Chat model (`create_chat_model` in `backend/app/agent/llm.py`):** Creates a `ChatOllama` instance with `temperature=0` and binds all three tools via `.bind_tools(ALL_TOOLS)`.
- **The three tools registered in `ALL_TOOLS` (`backend/app/agent/graph.py`):**
  - `db_query_tool` (`backend/app/tools/db_query.py`): validates table, columns, enums, operators, regex safety, and row cap (`MAX_QUERY_LIMIT = 25`), then translates the validated filter dictionary into parameterized Supabase PostgREST SDK calls (`.eq`, `.neq`, `.gt`, `.gte`, `.lt`, `.lte`, `.in_`, `.overlaps`, `.contains`, `.ilike`, `.like`, `.order`, `.limit`).
  - `document_search_tool` (`backend/app/tools/document_search.py`): embeds the query with Ollama `nomic-embed-text` (`ollama_embed_text`), loads `backend/data/vector_store.json`, computes `cosine_similarity`, and returns the top matches (max 5).
  - `email_draft_tool` (`backend/app/tools/email_draft.py`): validates recipients, subject, and body (`validate_email_draft`) and returns a draft object with `status: "pending_approval"`. It never sends emails.

---

## 4. Conversation Memory (Per `session_id`)

- Memory is handled by `TaskRunner._build_session_memory_context` in `backend/app/agent/runner.py`.
- Before starting a new task, it queries Supabase's `tasks` table for the latest 3 completed/rejected tasks sharing the same `session_id`.
- It appends a compact summary of those turns to `AGENT_SYSTEM_PROMPT` so follow-up questions in the same session retain context (without blowing up the context window of a 3B local model).

---

## 5. Human-in-the-Loop Approval (`interrupt`)

- After `tools_node` executes `email_draft` successfully, it stores the draft in `state["pending_draft"]` with `status: "pending_approval"`.
- `route_after_tools` sends execution to `approval_gate_node` (`backend/app/agent/graph.py`).
- `approval_gate_node` calls LangGraph's `interrupt(...)`, which pauses graph execution and saves the checkpoint in `InMemorySaver` under `thread_id = task_id`.
- `TaskRunner.start_task` checks `bool(self.graph.get_state(config).next)` to detect the pause, marks the task `awaiting_approval`, upserts the task and draft to Supabase Postgres, and returns it to the frontend.
- When the user clicks **Approve Draft** or **Reject & Discard**, FastAPI calls `TaskRunner.resolve_approval`, which invokes `self.graph.invoke(Command(resume={"decision": ..., "note": ...}), config=config)`:
  - **Approved:** updates draft status to `approved`, updates the tool-call log status, and routes back to `agent` → `respond` to confirm the draft is finalized (and **not** sent).
  - **Rejected:** discards the draft (`pending_draft = None`), records the draft as `rejected` in `public.email_drafts` for audit, sets task status to `rejected`, and routes straight to `respond`.
  - **Server restarted while paused:** returns distinct outcome `"checkpoint_missing"` → HTTP `409` telling the user the draft's session expired after a restart and to re-run the task.

---

## 6. Error Handling & Safety

- **LLM / Ollama failures:** `format_llm_error` in `backend/app/agent/llm.py` maps connection refused, timeouts, missing model (404), and unsupported-tool errors to clean user-facing messages.
- **Loop guard:** `agent_node` checks `step_count > max_steps` (default `8`) and stops gracefully with a clear error message.
- **Tool safety:**
  - `validate_db_query` rejects non-allowlisted tables, columns, enums, `$where`/`$function`, top-level operators, unsafe regexes, invalid `sort_order`, and caps `limit` at 25. Zero raw SQL string interpolation is used.
  - `execute_document_search` validates query length, caps `top_k` at 5, and returns a clear hint if `seed_data.py` has not generated the vector store yet.
  - `tools_node` rejects unknown tool names and catches exceptions, formatting Pydantic `ValidationError` cleanly without URLs and returning JSON `{"ok": false, "error": "..."}` instead of crashing.
- **API safety:** `create_app` in `backend/app/main.py` registers handlers for `RequestValidationError` (422), `DatabaseError` / `APIError` / `httpx.HTTPError` (503), and generic `Exception` (500) so stack traces are never returned to clients.
- **Draft persistence logging:** `_persist_draft` in `runner.py` logs a warning if Supabase upsert fails rather than silently ignoring errors.

---

## 7. Step-by-Step Walkthrough of an Example Task

**Prompt:** *"Shortlist candidates with Python skills and CGPA above 8.5, then draft an email to them"*

1. **Submit (`POST /tasks`):** FastAPI validates `prompt` and `session_id` via `TaskCreateRequest` (`backend/app/schemas.py`).
2. **Initialize (`TaskRunner.start_task`):** Generates `task_id`, upserts a `running` row into `public.tasks`, and loads any prior turns for `session_id`.
3. **Route (`route_intent_node`):** `classify_intent` labels this `lookup_and_email` (`required_tools = ["db_query", "email_draft"]`).
4. **Plan (`plan_node`):** Calls `qwen2.5:3b` (no tools bound) to generate a short numbered plan and logs it to `steps`.
5. **First Agent Turn (`agent_node`):** Calls `qwen2.5:3b` with all 3 tools bound. Model emits a `db_query` call on `candidates` with `skills: {"$in": ["Python"]}` and `cgpa: {"$gt": 8.5}`.
6. **Tool Execution (`tools_node`):** `validate_db_query` approves the query, PostgREST returns the 4 matching synthetic candidates, and `tools_node` logs duration and preview.
7. **Second Agent Turn (`agent_node`):** Model reads the `ToolMessage` with candidate emails and emits an `email_draft` call containing those emails, a subject, and body.
8. **Pause (`approval_gate_node`):** `route_after_tools` detects `pending_approval` and hits `interrupt(...)`. FastAPI returns HTTP `201` with `status: "awaiting_approval"` and the draft preview.
9. **Human Review (`POST /tasks/{id}/approve` or `/reject`):** The React dashboard shows the **Review Email Draft** card. Clicking Approve calls `Command(resume={"decision": "approved"})`.
10. **Finalize (`agent_node` → `respond_node`):** The agent summarizes the finalized draft (explicitly noting it was **not sent**). `TaskRunner` persists the final task and draft status to Supabase Postgres, and the UI displays the completed thread.

---

## 8. 15 Likely Interview Questions & Short Answers

1. **What problem does AgentFlow solve?**
   It demonstrates a safe, local-LLM agentic workflow assistant backed by Supabase Postgres that turns plain-English requests into audited tool calls with human approval before risky actions (email drafts).

2. **Why did you use LangGraph instead of a simple while-loop?**
   LangGraph gives explicit typed state, conditional routing, built-in `interrupt()` / `Command(resume=...)` pause-and-resume for human approval, and easy graph visualization.

3. **Why did you choose `qwen2.5:3b` instead of `llama3.1:8b` or `qwen2.5:7b`?**
   This laptop has 7.65 GB RAM and a 4 GB RTX 2050 GPU. 7B/8B models (~4.7–4.9 GB) exceed VRAM and swap heavily; `qwen2.5:3b` (~1.9 GB) fits in VRAM and supports native Ollama tool calling.

4. **How do you prevent the LLM from executing arbitrary SQL or modifying records?**
   `validate_db_query` enforces strict allowlists for tables (`candidates`, `job_postings`), columns, enums, and operators, rejects top-level operators and unsafe regexes, forces read-only PostgREST SDK calls (no raw SQL strings), and caps results at 25 rows.

5. **How is Supabase secured if there is no user login yet?**
   All 4 tables have Row Level Security (RLS) enabled and privileges revoked from `anon` and `authenticated`. Only FastAPI accesses Supabase using the server-side `SUPABASE_SECRET_KEY` kept in `.env` (never sent to the browser).

6. **How does `document_search` work without Pinecone or paid embedding APIs?**
   `seed_data.py` embeds the 5 documents locally using Ollama's `nomic-embed-text` and stores vectors in `backend/data/vector_store.json`. Queries are embedded the same way and ranked by pure-Python cosine similarity.

7. **How does human-in-the-loop approval actually pause the workflow?**
   `approval_gate_node` calls LangGraph's `interrupt(...)`, which saves state in `InMemorySaver` keyed by `thread_id = task_id`. Later, `POST /tasks/{id}/approve` or `/reject` resumes that exact checkpoint with `Command(resume=...)`.

8. **What happens if FastAPI restarts while a draft is awaiting approval?**
   Because `InMemorySaver` lives in RAM, `resolve_approval` detects the missing checkpoint and returns `"checkpoint_missing"` → HTTP `409` with a clear message telling the user to re-run the task.

9. **Can the agent ever send an email by mistake?**
   No. `email_draft.py` only constructs a JSON draft dictionary with validation—no SMTP or mail-sending library is imported anywhere in the project.

10. **How did you improve tool-calling reliability for a 3B model?**
    Strict `Literal`/enum schemas, `WHEN TO USE` / `WHEN NOT TO USE` docstrings, actionable validation error feedback (stripping Pydantic URLs), a deterministic regex intent router (`route_intent`), bounded `router_nudge` retries, and few-shot prompt examples.

11. **How did you measure reliability honestly?**
    With two live eval suites: a 15-prompt dev eval (`prompts_supabase.json`: `13/15 = 86.7%` on Supabase) and a 20-prompt held-out eval (`heldout_prompts_supabase.json`: `17/20 = 85.0%` on Supabase), plus earlier MongoDB baselines kept untouched for comparison.

12. **How do you prevent infinite tool-calling loops?**
    `agent_node` increments `step_count` on every LLM call and stops cleanly once it exceeds `max_steps` (default `8`), while `router_nudge` is capped at `MAX_ROUTER_RETRIES = 2` and `MAX_EMPTY_RESULT_RETRIES = 1`.

13. **How does conversation memory work?**
    `TaskRunner._build_session_memory_context` loads the last 3 completed/rejected tasks for the same `session_id` from Supabase Postgres and injects a compact summary into the system prompt.

14. **How did you test the backend offline without hitting Supabase or Ollama?**
    The 46 `pytest` tests inject a scripted `MockLLM` via `TaskRunner(llm_factory=...)` and in-memory fake Supabase query builders, testing real FastAPI routes, LangGraph interrupts, validation feedback, retries, `409` checkpoint-missing, and `503` DB errors.

15. **What would you improve next for production?**
    Replace `InMemorySaver` with a Postgres checkpointer so paused approvals survive restarts, add SSE streaming so users see live progress, add Supabase Auth with per-user RLS policies, and optionally move `vector_store.json` into Supabase `pgvector`.
