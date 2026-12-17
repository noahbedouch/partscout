"""Re-check saved live runs against the current code, offline and free.

    uv run python -m evals.replay                 # every run in evals/results
    uv run python -m evals.replay <run dir> ...   # just these runs

For each run it prints first-try passes and, for every final answer the verifier sent
back, whether the current verifier still rejects it (and with which checks) or would
now accept it. A rejection the current code accepts was either fixed on purpose (a
false positive) or is a check that got weaker, so read the "now accepted" lines.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.catalog import Catalog
from app.config import settings
from app.tools import execute_tool
from evals.cases import load_cases
from evals.run import RESULTS_DIR
from evals.traces import ISSUE_LINE, Rejection, rejection_summary, rejections


def recheck(rej: Rejection, catalog: Catalog, prompt: str, budget: float | None) -> list[str]:
    """The checks the current code fails this rejected answer on ([] means accepted)."""
    if isinstance(rej.input, str):
        return ["invalid_input"]
    outcome = execute_tool(rej.tool, rej.input, catalog, project=prompt, budget_usd=budget)
    if outcome.design is not None or outcome.infeasible is not None:
        return []
    return [check for check, _ in ISSUE_LINE.findall(outcome.content)] or ["invalid_input"]


def replay_run(run_dir: Path, catalog: Catalog, echo: Any = print) -> dict[str, Any]:
    results = run_dir / "results.jsonl"
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines()]
    cases = {c.id: c for c in load_cases()}
    now_accepted = 0
    for row in rows:
        trace_path = run_dir / "traces" / f"{row['prompt_id']}_rep0.json"
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        found = rejections(trace)
        row["rejections"] = [{"tool": r.tool, "checks": r.checks} for r in found]
        case = cases.get(row["prompt_id"])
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
    passed = sum(int(r["grade"]["pass"]) for r in rows)
    echo(
        f"{run_dir.name}: {passed}/{len(rows)} passed, first try "
        f"{summary['first_try_passed']}/{len(rows)}, {summary['rejected_submissions']} "
        f"rejected, {now_accepted} of those now accepted"
    )
    return {**summary, "now_accepted": now_accepted}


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
    catalog = Catalog.from_json(settings.catalog_path)
    for run in runs:
        replay_run(run, catalog)
    return 0


if __name__ == "__main__":
    sys.exit(main())
