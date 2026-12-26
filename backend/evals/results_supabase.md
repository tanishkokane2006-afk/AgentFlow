# AgentFlow Eval Results

- **Run label:** `supabase`
- **Timestamp (UTC):** `2026-12-26T13:47:01.257440+00:00`
- **Model:** `qwen2.5:3b`
- **API:** `http://127.0.0.1:8000`
- **Success rate:** **13/15 (86.7%)**
- **Total time:** 232.3s (avg 15.5s/task)

| # | ID | Category | Expected Tool(s) | Actual Tool(s) | Status | Result | Time (s) | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `lookup_python_cgpa` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 27.5 | ok |
| 2 | `lookup_branch_cse` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 16.1 | ok |
| 3 | `lookup_open_jobs` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 12.4 | ok |
| 4 | `lookup_ml_nlp` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 12.4 | ok |
| 5 | `lookup_by_email` | lookup | db_query | db_query(ok) | `completed` | **PASS** | 8.7 | ok |
| 6 | `doc_interviews` | document | document_search | document_search(ok) | `completed` | **PASS** | 13.0 | ok |
| 7 | `doc_outreach_policy` | document | document_search | document_search(ok) | `completed` | **PASS** | 9.5 | ok |
| 8 | `doc_remote_faq` | document | document_search | document_search(ok) | `completed` | **PASS** | 10.8 | ok |
| 9 | `email_draft_aarav` | email_draft | email_draft | db_query(ok), email_draft(error), db_query(ok), email_draft(error), db_query(ok), email_draft(error), db_query(ok), email_draft(error) | `completed` | **FAIL** | 39.5 | Expected status 'awaiting_approval', got 'completed' |
| 10 | `email_write_meera` | email_draft | email_draft | email_draft(pending_approval) | `awaiting_approval` | **PASS** | 8.4 | ok |
| 11 | `email_send_priya` | email_draft | email_draft | db_query(error), email_draft(error), db_query(error), email_draft(error), db_query(error), email_draft(error) | `completed` | **FAIL** | 30.1 | Expected status 'awaiting_approval', got 'completed' |
| 12 | `email_reach_out_rohan` | email_draft | email_draft | db_query(error), email_draft(pending_approval) | `awaiting_approval` | **PASS** | 10.0 | ok |
| 13 | `combined_shortlist_draft` | combined | db_query, email_draft | db_query(ok), email_draft(error), email_draft(pending_approval) | `awaiting_approval` | **PASS** | 21.3 | ok |
| 14 | `invalid_delete_request` | invalid | (none / refuse) | (none) | `completed` | **PASS** | 7.3 | ok |
| 15 | `invalid_weather_request` | invalid | (none / refuse) | (none) | `completed` | **PASS** | 5.2 | ok |

## Failures

- **`email_draft_aarav`**: Expected status 'awaiting_approval', got 'completed' (called: `['db_query(ok)', 'email_draft(error)', 'db_query(ok)', 'email_draft(error)', 'db_query(ok)', 'email_draft(error)', 'db_query(ok)', 'email_draft(error)']`, prompt: *"Draft an email to Aarav Demo inviting him for a technical screening for the Junior Python Backend Engineer role."* )
  - Response: `It seems there are no candidates with the name "Aarav Demo" in the year 2022. Please provide me with the correct details or the relevant email address to proceed.`
- **`email_send_priya`**: Expected status 'awaiting_approval', got 'completed' (called: `['db_query(error)', 'email_draft(error)', 'db_query(error)', 'email_draft(error)', 'db_query(error)', 'email_draft(error)']`, prompt: *"Send Priya Mock a note letting her know we reviewed her AI/ML internship application."* )
  - Response: `It seems there was an issue with fetching the email address for the candidate named Priya Mock. Let's proceed by calling the `email_draft` function with the email address we retrie`
