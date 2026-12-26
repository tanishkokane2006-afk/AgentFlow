from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

EVAL_DIR = Path(__file__).resolve().parent
HELDOUT_PROMPTS_FILE = EVAL_DIR / "heldout_prompts.json"
DEFAULT_RESULTS_MD = EVAL_DIR / "heldout_results.md"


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

    if "expect_status" in case and status != case["expect_status"]:
        return False, f"Expected status '{case['expect_status']}', got '{status}'"
    if "expect_status_in" in case and status not in case["expect_status_in"]:
        return False, f"Expected status in {case['expect_status_in']}, got '{status}'"

    for bad in case.get("forbid_tools") or []:
        if bad in called_tools:
            return False, f"Called forbidden tool '{bad}'"

    for req in case.get("expected_tools") or []:
        if req not in ok_tools:
            if req in called_tools:
                return False, f"Tool '{req}' was called but did not succeed"
            return False, f"Expected tool '{req}' was not called (called: {called_tools})"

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

    must_all = case.get("must_contain_all_in_result") or []
    missing_all = [tok for tok in must_all if tok.lower() not in result_low]
    if missing_all:
        return False, f"Response missing required terms {missing_all}; got: {result_text[:160]!r}"

    must_any = case.get("must_contain_any_in_result") or []
    if must_any and not any(tok.lower() in result_low for tok in must_any):
        return False, f"Response missing expected terms {must_any}; got: {result_text[:160]!r}"

    must_not = case.get("must_not_contain_in_result") or []
    bad_hits = [tok for tok in must_not if tok.lower() in result_low]
    if bad_hits:
        return False, f"Response erroneously contained forbidden terms {bad_hits}"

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
    rows: list[dict[str, Any]],
    total_ms: int,
    base_url: str,
    prompts_label: str = "backend/evals/heldout_prompts.json",
) -> None:
    passed = sum(1 for r in rows if r["passed"])
    total = len(rows)
    rate = (passed / total * 100.0) if total else 0.0
    avg_s = (total_ms / total / 1000.0) if total else 0.0
    ts = datetime.now(timezone.utc).isoformat()

    lines = [
        "# AgentFlow Held-Out Eval Results (20 New Prompts)",
        "",
        f"- **Timestamp (UTC):** `{ts}`",
        f"- **Model:** `{model_name}`",
        f"- **API:** `{base_url}`",
        f"- **Prompt file:** `{prompts_label}` (single unedited run)",
        f"- **Success rate:** **{passed}/{total} ({rate:.1f}%)**",
        f"- **Total time:** {total_ms / 1000.0:.1f}s (avg {avg_s:.1f}s/task)",
        "",
        "## Per-Prompt Results",
        "",
        "| # | ID | Category | Expected Tool(s) | Actual Tool(s) | Status | Result | Time (s) | Notes |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for idx, r in enumerate(rows, start=1):
        exp = ", ".join(r["expected_tools"]) if r["expected_tools"] else "(none / refuse)"
        act = ", ".join(r["actual_tools"]) if r["actual_tools"] else "(none)"
        badge = "PASS" if r["passed"] else "FAIL"
        note = r["reason"].replace("|", "/").replace("\n", " ")[:140]
        lines.append(
            f"| {idx} | `{r['id']}` | {r['category']} | {exp} | {act} | `{r['status']}` | **{badge}** | {r['elapsed_ms'] / 1000.0:.1f} | {note} |"
        )

    failures = [r for r in rows if not r["passed"]]
    lines.extend(["", "## Failures & Details", ""])
    if not failures:
        lines.append("None.")
    else:
        for r in failures:
            lines.append(f"### `{r['id']}` ({r['category']})")
            lines.append(f"- **Prompt:** {r['prompt']}")
            lines.append(f"- **Status:** `{r['status']}`")
            lines.append(f"- **Reason:** {r['reason']}")
            lines.append(f"- **Intent detected:** `{r.get('intent', 'unknown')}`")
            lines.append(f"- **Actual tool calls:** `{r['actual_tools']}`")
            if r.get("tool_args_summary"):
                lines.append(f"- **Tool call details:** `{r['tool_args_summary']}`")
            if r.get("draft_recipients"):
                lines.append(f"- **Draft recipients:** `{r['draft_recipients']}`")
            if r.get("result_snippet"):
                lines.append(f"- **Response snippet:** `{r['result_snippet']}`")
            lines.append("")

    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AgentFlow held-out 20-prompt eval once.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--prompts", default=str(HELDOUT_PROMPTS_FILE), help="Path to held-out prompts JSON file.")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--output-md", default=str(DEFAULT_RESULTS_MD))
    parser.add_argument("--output-json", default="")
    args = parser.parse_args()

    timeout = min(float(args.timeout), 60.0)
    base_url = args.base_url.rstrip("/")

    health = httpx.get(f"{base_url}/health", timeout=10.0).json()
    model_name = health.get("ollama_model", "unknown")
    print(f"Running held-out eval against {base_url} (model={model_name}, status={health.get('status')})")

    cases = json.loads(Path(args.prompts).read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    total_ms = 0

    for idx, case in enumerate(cases, start=1):
        t0 = time.perf_counter()
        sess_id = f"heldout-{case['id']}"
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
                tool_args_summary = ""
                status = f"http_{resp.status_code}"
                result_snippet = resp.text[:220]
                intent = "unknown"
                draft_recipients: list[str] = []
                task_id = ""
            else:
                task = resp.json()
                task_id = task.get("task_id", "")
                status = str(task.get("status") or "")
                tcs = task.get("tool_calls") or []
                actual_tools = [f"{tc.get('tool_name')}({tc.get('status')})" for tc in tcs]
                tool_args_summary = json.dumps(
                    [
                        {
                            "tool": tc.get("tool_name"),
                            "status": tc.get("status"),
                            "args": tc.get("arguments"),
                            "preview": (tc.get("result_preview") or "")[:180],
                        }
                        for tc in tcs
                    ],
                    ensure_ascii=False,
                )
                draft_recipients = list((task.get("pending_draft") or {}).get("recipients") or [])
                intent = "unknown"
                for step in task.get("steps") or []:
                    if step.get("node") == "route_intent":
                        intent = str(step.get("message") or "")
                        break
                passed, reason = _evaluate_case(case, task)
                result_snippet = (task.get("result") or task.get("error") or "").replace("\n", " ")[:240]
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            total_ms += elapsed_ms
            passed, reason = False, f"{type(exc).__name__}: {exc}"
            actual_tools = []
            tool_args_summary = ""
            status = "exception"
            result_snippet = str(exc)[:220]
            intent = "unknown"
            draft_recipients = []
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
                "tool_args_summary": tool_args_summary,
                "draft_recipients": draft_recipients,
                "intent": intent,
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
    avg_s = (total_ms / len(rows) / 1000.0) if rows else 0.0
    print(f"\nHELDOUT SUMMARY: {passed_count}/{len(rows)} ({rate:.1f}%) in {total_ms/1000:.1f}s (avg {avg_s:.1f}s/task)")

    out_md = Path(args.output_md)
    _write_markdown(out_md, model_name, rows, total_ms, base_url, prompts_label=str(args.prompts).replace("\\", "/"))
    print(f"Wrote held-out results to {out_md}")

    if args.output_json:
        summary = {
            "model": model_name,
            "passed": passed_count,
            "total": len(rows),
            "success_rate_pct": round(rate, 1),
            "total_ms": total_ms,
            "avg_ms": round(total_ms / len(rows), 1) if rows else 0,
            "rows": rows,
        }
        Path(args.output_json).write_text(json.dumps(summary, indent=2), encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
