"""Reading saved runs: where their files live, and which final answers the verifier
sent back in a trace, and why.

A trace lists each model turn's tool calls, then their results in the same order. The
results of the turn a run ends on never make it into the trace, so every
submit_design or report_infeasible call that has a result was rejected, and the run's
last final-tool call without one is the answer it ended on.

That makes a trace miss rejections in the last turn: a rejected answer sent alongside
the accepted one, or the turn a stalled run gave up on. New runs record rejections as
the agent makes them (evals.run); this is only for re-reading saved runs.
"""

import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.catalog import Catalog
from app.tools import FINAL_TOOLS, ToolOutcome, execute_tool
from evals.cases import Case


def results_path(run_dir: Path) -> Path:
    return run_dir / "results.jsonl"


def trace_path(run_dir: Path, case_id: str) -> Path:
    # Each case runs once; the "_rep0" suffix is part of the saved runs' layout.
    return run_dir / "traces" / f"{case_id}_rep0.json"


def load_results(run_dir: Path) -> list[dict[str, Any]]:
    """A saved run's graded rows, in the order the cases ran."""
    lines = results_path(run_dir).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def load_trace(run_dir: Path, case_id: str) -> list[dict[str, Any]]:
    trace: list[dict[str, Any]] = json.loads(trace_path(run_dir, case_id).read_text("utf-8"))
    return trace


# "- [power_wiring] a note ..." in a rejection message.
ISSUE_LINE = re.compile(r"^- \[(\w+)\] (.*)$", re.MULTILINE)


def checks_from_message(message: str) -> list[str]:
    """The verifier checks a rejection message names, one per error, in order. A
    rejection with no verifier errors (bad JSON, a schema problem) counts as
    'invalid_input'."""
    return [check for check, _ in ISSUE_LINE.findall(message)] or ["invalid_input"]


@dataclass
class Rejection:
    tool: str
    input: dict[str, Any] | str  # the call's input, or its raw text if it wasn't JSON
    message: str

    @property
    def checks(self) -> list[str]:
        return checks_from_message(self.message)


def _input(raw: str) -> dict[str, Any] | str:
    try:
        parsed: dict[str, Any] = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    return parsed


def _walk(trace: list[dict[str, Any]]) -> tuple[list[Rejection], list[tuple[str, str]]]:
    """The rejected final answers, and the last turn's calls that have no result."""
    out: list[Rejection] = []
    pending: list[tuple[str, str]] = []  # (tool name, input text) awaiting a result
    after_results = False
    for turn in trace:
        role = turn.get("role")
        if role == "tool_call":
            if after_results:
                # A new model turn's calls (text turns can sit between calls and results).
                pending = []
                after_results = False
            pending.append((str(turn.get("name", "")), str(turn.get("content", ""))))
        elif role == "tool_result" and pending:
            after_results = True
            name, raw = pending.pop(0)
            if name in FINAL_TOOLS:
                out.append(Rejection(name, _input(raw), str(turn.get("content", ""))))
    return out, [] if after_results else pending


def rejections(trace: list[dict[str, Any]]) -> list[Rejection]:
    return _walk(trace)[0]


def final_calls(trace: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any] | str]]:
    """The final-tool calls of the turn the run ended on, in order: (tool, input). The
    agent kept one of them (evals.replay picks it the same way); empty if the run ended
    without one (the iteration cap, a refusal)."""
    return [(name, _input(raw)) for name, raw in _walk(trace)[1] if name in FINAL_TOOLS]


def accepted_final_answers(
    case: Case, trace: list[dict[str, Any]], catalog: Catalog
) -> Iterator[ToolOutcome]:
    """Re-runs the last turn's final calls with the current code and yields each one it
    accepts, in call order. Which one counts is the caller's rule."""
    for tool, tool_input in final_calls(trace):
        if isinstance(tool_input, str):
            continue
        outcome = execute_tool(
            tool, tool_input, catalog, project=case.prompt, budget_usd=case.effective_budget
        )
        if outcome.design is not None or outcome.infeasible is not None:
            yield outcome


def rejection_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """First-try and rejection stats over graded rows that carry 'rejections'."""
    n = len(rows)
    first_try = [r for r in rows if r["grade"]["pass"] and not r["rejections"]]
    by_check: Counter[str] = Counter()
    for r in rows:
        for rej in r["rejections"]:
            by_check.update(set(rej["checks"]))
    return {
        "first_try_passed": len(first_try),
        "first_try_rate": round(len(first_try) / n, 4) if n else 0.0,
        "rejected_submissions": sum(len(r["rejections"]) for r in rows),
        # Rejected submissions that named each check (a submission counts once per check).
        "rejections_by_check": dict(sorted(by_check.items())),
        "retried_cases": [r["prompt_id"] for r in rows if r["rejections"]],
    }
