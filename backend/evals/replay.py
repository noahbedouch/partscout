"""Re-check saved live runs against the current code, offline and free.

    uv run python -m evals.replay                 # every run in evals/results
    uv run python -m evals.replay <run dir> ...   # just these runs

For each run it prints two scores: the one recorded when the run happened, and the one
the current code gives the same final answers (re-verified and re-graded). It also
re-checks every final answer the verifier sent back, saying whether the current
verifier still rejects it (and with which checks) or would now accept it. A rejection
the current code accepts was either fixed on purpose (a false positive) or is a check
that got weaker, so read the "NOW ACCEPTED" lines.

Saved traces miss rejections in a run's last turn (see evals.traces), so the replayed
first-try count can be high for old runs; runs recorded since then store their own.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.catalog import Catalog, MemoryCatalog
from app.config import settings
from app.tools import execute_tool
from evals.cases import Case, load_cases
from evals.grade import grade
from evals.run import RESULTS_DIR
from evals.traces import (
    ISSUE_LINE,
    Rejection,
    checks_from_message,
    final_calls,
    rejection_summary,
    rejections,
)


def recheck(rej: Rejection, catalog: Catalog, prompt: str, budget: float | None) -> list[str]:
    """The checks the current code fails this rejected answer on ([] means accepted)."""
    if isinstance(rej.input, str):
        return ["invalid_input"]
    outcome = execute_tool(rej.tool, rej.input, catalog, project=prompt, budget_usd=budget)
    if outcome.design is not None or outcome.infeasible is not None:
        return []
    return checks_from_message(outcome.content)


def regrade(case: Case, trace: list[dict[str, Any]], catalog: Catalog) -> bool:
    """Does the run's last turn pass, judged by the current verifier and grader? Picks
    the answer the way app.agent.run_design does: an accepted design wins over an
    accepted infeasibility report, and the later of two accepted ones is kept."""
    design = report = None
    for tool, tool_input in final_calls(trace):
        if isinstance(tool_input, str):
            continue
        outcome = execute_tool(
            tool, tool_input, catalog, project=case.prompt, budget_usd=case.effective_budget
        )
        design = outcome.design or design
        report = outcome.infeasible or report
    if design is not None:
        report = None
    return grade(case, design, catalog, "rejected", report).passed


def replay_run(run_dir: Path, catalog: Catalog, echo: Any = print) -> dict[str, Any]:
    results = run_dir / "results.jsonl"
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines()]
    cases = {c.id: c for c in load_cases()}
    now_accepted = 0
    now_passed = 0
    gone: list[str] = []
    for row in rows:
        trace_path = run_dir / "traces" / f"{row['prompt_id']}_rep0.json"
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        if row.get("rejections") is not None:
            # Recorded during the run, so complete (traces miss the last turn's).
            found = [
                Rejection(r["tool"], r.get("input", ""), r["message"]) for r in row["rejections"]
            ]
        else:
            found = rejections(trace)
            row["rejections"] = [{"tool": r.tool, "checks": r.checks} for r in found]
        case = cases.get(row["prompt_id"])
        if case is None:
            gone.append(row["prompt_id"])
        else:
            now_passed += regrade(case, trace, catalog)
        for i, rej in enumerate(found, 1):
            budget = case.effective_budget if case else row.get("budget_usd")
            still = recheck(rej, catalog, row["prompt"], budget)
            now_accepted += not still
            first = ISSUE_LINE.search(rej.message)
            echo(
                f"  {row['prompt_id']} rejection {i} [{', '.join(sorted(set(rej.checks)))}]: "
                + (f"still rejected [{', '.join(sorted(set(still)))}]" if still else "NOW ACCEPTED")
            )
            if not still and first:
                echo(f"      was: {first.group(2)[:240]}")
    summary = rejection_summary(rows)
    recorded = sum(int(r["grade"]["pass"]) for r in rows)
    graded = len(rows) - len(gone)
    echo(
        f"{run_dir.name}: recorded {recorded}/{len(rows)} passed; current code "
        f"{now_passed}/{graded}"
        + (f" (cases no longer in cases.json: {', '.join(gone)})" if gone else "")
        + f"; first try {summary['first_try_passed']}/{len(rows)}, "
        f"{summary['rejected_submissions']} rejected, {now_accepted} of those now accepted"
    )
    return {**summary, "now_passed": now_passed, "now_accepted": now_accepted}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-check saved eval runs offline.")
    parser.add_argument("runs", nargs="*", type=Path, help="run directories (default: all)")
    args = parser.parse_args(argv)
    runs = args.runs or sorted(
        d for d in RESULTS_DIR.glob("*-live-*") if (d / "results.jsonl").exists()
    )
    if not runs:
        print("no saved live runs in evals/results")
        return 1
    catalog = MemoryCatalog.from_json(settings.catalog_path)
    for run in runs:
        replay_run(run, catalog)
    return 0


if __name__ == "__main__":
    sys.exit(main())
