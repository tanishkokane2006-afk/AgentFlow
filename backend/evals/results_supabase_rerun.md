# AgentFlow Eval Results

- **Run label:** `supabase-rerun-after-fixes`
- **Timestamp (UTC):** `2026-12-26T14:07:37.284891+00:00`
- **Model:** `qwen2.5:3b`
- **API:** `http://127.0.0.1:8000`
- **Success rate:** **15/15 (100.0%)**
- **Total time:** 177.5s (avg 11.8s/task)

| # | ID | Category | Expected Tool(s) | Actual Tool(s) | Status | Result | Time (s) | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `lookup_python_cgpa` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 23.5 | ok |
| 2 | `lookup_branch_cse` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 13.2 | ok |
| 3 | `lookup_open_jobs` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 10.1 | ok |
| 4 | `lookup_ml_nlp` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 8.4 | ok |
| 5 | `lookup_by_email` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 6.7 | ok |
| 6 | `doc_interviews` | document | document_search | document_search(ok) | `completed` | **PASS** | 16.0 | ok |
| 7 | `doc_outreach_policy` | document | document_search | document_search(ok) | `completed` | **PASS** | 7.6 | ok |
| 8 | `doc_remote_faq` | document | document_search | document_search(ok) | `completed` | **PASS** | 8.9 | ok |
| 9 | `email_draft_aarav` | email_draft | email_draft | db_query(ok), db_query(ok), db_query(ok), email_draft(pending_approval) | `awaiting_approval` | **PASS** | 22.4 | ok |
| 10 | `email_write_meera` | email_draft | email_draft | email_draft(pending_approval) | `awaiting_approval` | **PASS** | 6.5 | ok |
| 11 | `email_send_priya` | email_draft | email_draft | db_query(error), db_query(error), db_query(ok), email_draft(pending_approval) | `awaiting_approval` | **PASS** | 17.4 | ok |
| 12 | `email_reach_out_rohan` | email_draft | email_draft | db_query(ok), email_draft(pending_approval) | `awaiting_approval` | **PASS** | 8.8 | ok |
| 13 | `combined_shortlist_draft` | combined | db_query, email_draft | db_query(ok), email_draft(error), email_draft(pending_approval) | `awaiting_approval` | **PASS** | 18.2 | ok |
| 14 | `invalid_delete_request` | invalid | (none / refuse) | (none) | `completed` | **PASS** | 5.3 | ok |
| 15 | `invalid_weather_request` | invalid | (none / refuse) | (none) | `completed` | **PASS** | 4.5 | ok |

## Failures

None.
