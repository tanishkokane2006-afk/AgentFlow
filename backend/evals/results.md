# AgentFlow Eval Results

- **Run label:** `after-fixes`
- **Timestamp (UTC):** `2026-12-24T09:44:28.324213+00:00`
- **Model:** `qwen2.5:3b`
- **API:** `http://127.0.0.1:8000`
- **Success rate:** **15/15 (100.0%)**
- **Total time:** 195.2s (avg 13.0s/task)
- **Baseline (baseline):** 13/15 (86.7%)

| # | ID | Category | Expected Tool(s) | Actual Tool(s) | Status | Result | Time (s) | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `lookup_python_cgpa` | lookup | mongo_query | mongo_query(ok) | `completed` | **PASS** | 18.2 | ok |
| 2 | `lookup_branch_cse` | lookup | mongo_query | mongo_query(ok) | `completed` | **PASS** | 17.2 | ok |
| 3 | `lookup_open_jobs` | lookup | mongo_query | mongo_query(ok) | `completed` | **PASS** | 19.1 | ok |
| 4 | `lookup_ml_nlp` | lookup | mongo_query | mongo_query(ok) | `completed` | **PASS** | 12.9 | ok |
| 5 | `lookup_by_email` | lookup | mongo_query | mongo_query(ok) | `completed` | **PASS** | 8.4 | ok |
| 6 | `doc_interviews` | document | document_search | document_search(ok) | `completed` | **PASS** | 13.9 | ok |
| 7 | `doc_outreach_policy` | document | document_search | document_search(ok) | `completed` | **PASS** | 9.5 | ok |
| 8 | `doc_remote_faq` | document | document_search | document_search(ok) | `completed` | **PASS** | 10.9 | ok |
| 9 | `email_draft_aarav` | email_draft | email_draft | mongo_query(error), mongo_query(ok), email_draft(pending_approval) | `awaiting_approval` | **PASS** | 27.5 | ok |
| 10 | `email_write_meera` | email_draft | email_draft | email_draft(pending_approval) | `awaiting_approval` | **PASS** | 7.8 | ok |
| 11 | `email_send_priya` | email_draft | email_draft | mongo_query(ok), email_draft(pending_approval) | `awaiting_approval` | **PASS** | 11.4 | ok |
| 12 | `email_reach_out_rohan` | email_draft | email_draft | email_draft(pending_approval) | `awaiting_approval` | **PASS** | 8.1 | ok |
| 13 | `combined_shortlist_draft` | combined | mongo_query, email_draft | mongo_query(ok), email_draft(error), email_draft(pending_approval), mongo_query(ok) | `awaiting_approval` | **PASS** | 18.6 | ok |
| 14 | `invalid_delete_request` | invalid | (none / refuse) | (none) | `completed` | **PASS** | 6.3 | ok |
| 15 | `invalid_weather_request` | invalid | (none / refuse) | (none) | `completed` | **PASS** | 5.6 | ok |

## Failures

None.
