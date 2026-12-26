from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

EVAL_DIR = Path(__file__).resolve().parent
PROMPTS_FILE = EVAL_DIR / "prompts.json"
DEFAULT_RESULTS_MD = EVAL_DIR / "results.md"


def _evaluate_case(case: dict[str, Any], task: dict[str, Any]) -> tuple[bool, str]:
    status = str(task.get("status") or "")
    tool_calls = task.get("tool_calls") or []
    called_tools = [str(tc.get("tool_name") or "") for tc in tool_calls]
    ok_tools = [
        str(tc.get("tool_name") or "")
        for tc in tool_calls
        if tc.get("status") in ("ok", "pending_approval", "approved")
    ]
    result_text = str(task.get("result") or "")
    result_low = result_text.lower()
    draft = task.get("pending_draft") or {}

    # Status check
    if "expect_status" in case and status != case["expect_status"]:
        return False, f"Expected status '{case['expect_status']}', got '{status}'"
    if "expect_status_in" in case and status not in case["expect_status_in"]:
        return False, f"Expected status in {case['expect_status_in']}, got '{status}'"

    # Forbidden tools
    for bad in case.get("forbid_tools") or []:
        if bad in called_tools:
            return False, f"Called forbidden tool '{bad}'"

    # Required tools (must have succeeded at least once)
    for req in case.get("expected_tools") or []:
        if req not in ok_tools:
            if req in called_tools:
                return False, f"Tool '{req}' was called but did not succeed"
            return False, f"Expected tool '{req}' was not called (called: {called_tools})"

    # For lookups, verify at least one query tool returned > 0 results
    if case.get("min_result_count"):
        found_nonempty = False
        for tc in tool_calls:
            if tc.get("tool_name") in ("mongo_query", "db_query") and tc.get("status") == "ok":
                preview = str(tc.get("result_preview") or "")
                if '"count": 0' not in preview and '"results": []' not in preview:
                    found_nonempty = True
                    break
        if not found_nonempty:
            return False, "query tool returned 0 results"

    # Special guard for open jobs lookup: make sure closed jobs aren't mixed in
    if case.get("check_open_jobs_not_closed"):
        if "job-107" in result_low or "job-108" in result_low:
            return False, "Returned closed job postings (JOB-107/JOB-108) for open-jobs query"

    # Expected text signals
    must_any = case.get("must_contain_any_in_result") or []
    if must_any and not any(tok.lower() in result_low for tok in must_any):
        return False, f"Response missing expected terms {must_any}; got: {result_text[:120]!r}"

    # Recipient checks for email drafts
    draft_recipients = [str(r).lower() for r in (draft.get("recipients") or [])]
    expected_rec = [str(r).lower() for r in (case.get("expected_recipients") or [])]
    if expected_rec:
        missing = [r for r in expected_rec if r not in draft_recipients]
        if missing:
            return False, f"Draft missing recipient(s) {missing}; got {draft_recipients}"

    expected_any = [str(r).lower() for r in (case.get("expected_recipients_any") or [])]
    if expected_any:
        matched = [r for r in expected_any if r in draft_recipients]
        min_rec = int(case.get("min_recipients") or 1)
        if len(matched) < min_rec:
            return False, f"Expected >= {min_rec} of {expected_any} in draft recipients; got {draft_recipients}"

    return True, "ok"


def _write_markdown(
    output_path: Path,
    model_name: str,
    label: str,
    rows: list[dict[str, Any]],
    total_ms: int,
    base_url: str,
    previous_summary: dict[str, Any] | None = None,
) -> None:
    passed = sum(1 for r in rows if r["passed"])
    total = len(rows)
    rate = (passed / total * 100.0) if total else 0.0
    avg_s = (total_ms / total / 1000.0) if total else 0.0
    ts = datetime.now(timezone.utc).isoformat()

    lines = [
        "# AgentFlow Eval Results",
        "",
        f"- **Run label:** `{label}`",
        f"- **Timestamp (UTC):** `{ts}`",
        f"- **Model:** `{model_name}`",
        f"- **API:** `{base_url}`",
        f"- **Success rate:** **{passed}/{total} ({rate:.1f}%)**",
        f"- **Total time:** {total_ms / 1000.0:.1f}s (avg {avg_s:.1f}s/task)",
    ]
    if previous_summary:
        prev_rate = previous_summary.get("success_rate_pct", 0.0)
        lines.append(
            f"- **Baseline ({previous_summary.get('label', 'baseline')}):** "
            f"{previous_summary.get('passed')}/{previous_summary.get('total')} ({prev_rate:.1f}%)"
        )
    lines.extend(
        [
            "",
            "| # | ID | Category | Expected Tool(s) | Actual Tool(s) | Status | Result | Time (s) | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for idx, r in enumerate(rows, start=1):
        exp = ", ".join(r["expected_tools"]) if r["expected_tools"] else "(none / refuse)"
        act = ", ".join(r["actual_tools"]) if r["actual_tools"] else "(none)"
        badge = "PASS" if r["passed"] else "FAIL"
        note = r["reason"].replace("|", "/").replace("\n", " ")[:120]
        lines.append(
            f"| {idx} | `{r['id']}` | {r['category']} | {exp} | {act} | `{r['status']}` | **{badge}** | {r['elapsed_ms'] / 1000.0:.1f} | {note} |"
        )

    failures = [r for r in rows if not r["passed"]]
    lines.extend(["", "## Failures", ""])
    if not failures:
        lines.append("None.")
    else:
        for r in failures:
            lines.append(f"- **`{r['id']}`**: {r['reason']} (called: `{r['actual_tools']}`, prompt: *\"{r['prompt']}\"* )")
            if r.get("result_snippet"):
                lines.append(f"  - Response: `{r['result_snippet']}`")

    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AgentFlow natural-prompt evals against the live API.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="AgentFlow FastAPI base URL.")
    parser.add_argument("--prompts", default=str(PROMPTS_FILE), help="Path to eval prompts JSON file.")
    parser.add_argument("--timeout", type=float, default=60.0, help="Per-request timeout in seconds (max 60).")
    parser.add_argument("--label", default="run", help="Label for this eval run (e.g. baseline, after-fixes).")
    parser.add_argument("--output-md", default=str(DEFAULT_RESULTS_MD), help="Path to write markdown report.")
    parser.add_argument("--output-json", default="", help="Optional path to save raw JSON summary.")
    parser.add_argument("--compare-json", default="", help="Optional baseline JSON path to cite in results.md.")
    parser.add_argument("--only", default="", help="Comma-separated case IDs to run (subset debugging).")
    args = parser.parse_args()

    timeout = min(float(args.timeout), 60.0)
    base_url = args.base_url.rstrip("/")

    # Quick health check
    try:
        health = httpx.get(f"{base_url}/health", timeout=10.0).json()
    except Exception as exc:
        print(f"ERROR: Could not reach {base_url}/health: {exc}")
        return 1

    model_name = health.get("ollama_model", "unknown")
    print(f"Running eval '{args.label}' against {base_url} (model={model_name}, status={health.get('status')})")

    cases = json.loads(Path(args.prompts).read_text(encoding="utf-8"))
    if args.only:
        want = {c.strip() for c in args.only.split(",") if c.strip()}
        cases = [c for c in cases if c["id"] in want]

    rows: list[dict[str, Any]] = []
    total_ms = 0
    for idx, case in enumerate(cases, start=1):
        t0 = time.perf_counter()
        sess_id = f"eval-{args.label}-{case['id']}"
        try:
            resp = httpx.post(
                f"{base_url}/tasks",
                json={"prompt": case["prompt"], "session_id": sess_id},
                timeout=timeout,
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            total_ms += elapsed_ms
            if resp.status_code != 201:
                passed, reason = False, f"HTTP {resp.status_code}: {resp.text[:160]}"
                actual_tools: list[str] = []
                status = f"http_{resp.status_code}"
                result_snippet = resp.text[:160]
                task_id = ""
            else:
                task = resp.json()
                task_id = task.get("task_id", "")
                status = str(task.get("status") or "")
                actual_tools = [
                    f"{tc.get('tool_name')}({tc.get('status')})"
                    for tc in (task.get("tool_calls") or [])
                ]
                passed, reason = _evaluate_case(case, task)
                result_snippet = (task.get("result") or task.get("error") or "").replace("\n", " ")[:180]
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            total_ms += elapsed_ms
            passed, reason = False, f"{type(exc).__name__}: {exc}"
            actual_tools = []
            status = "exception"
            result_snippet = str(exc)[:160]
            task_id = ""

        badge = "PASS" if passed else "FAIL"
        print(f"[{idx:02d}/{len(cases):02d}] {badge} {case['id']} ({elapsed_ms/1000:.1f}s) tools={actual_tools} :: {reason}")
        rows.append(
            {
                "id": case["id"],
                "category": case["category"],
                "prompt": case["prompt"],
                "expected_tools": case["expected_tools"],
                "actual_tools": actual_tools,
                "status": status,
                "passed": passed,
                "reason": reason,
                "elapsed_ms": elapsed_ms,
                "task_id": task_id,
                "result_snippet": result_snippet,
            }
        )

    passed_count = sum(1 for r in rows if r["passed"])
    rate = (passed_count / len(rows) * 100.0) if rows else 0.0
    print(f"\nSUMMARY [{args.label}]: {passed_count}/{len(rows)} ({rate:.1f}%) in {total_ms/1000:.1f}s")

    prev_summary = None
    if args.compare_json and Path(args.compare_json).exists():
        prev_summary = json.loads(Path(args.compare_json).read_text(encoding="utf-8"))

    out_md = Path(args.output_md)
    _write_markdown(out_md, model_name, args.label, rows, total_ms, base_url, prev_summary)
    print(f"Wrote markdown report to {out_md}")

    if args.output_json:
        summary = {
            "label": args.label,
            "model": model_name,
            "passed": passed_count,
            "total": len(rows),
            "success_rate_pct": round(rate, 1),
            "total_ms": total_ms,
            "rows": rows,
        }
        Path(args.output_json).write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"Wrote JSON report to {args.output_json}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
