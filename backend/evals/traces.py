"""Reading saved traces: which final answers the verifier sent back, and why.

A trace lists each model turn's tool calls, then their results in the same order. The
run ends on an accepted final answer, whose result never makes it into the trace, so
every submit_design or report_infeasible call that has a result was rejected.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from app.tools import FINAL_TOOLS

# "- [power_wiring] a note ..." in a rejection message.
ISSUE_LINE = re.compile(r"^- \[(\w+)\] (.*)$", re.MULTILINE)


@dataclass
class Rejection:
    tool: str
    input: dict[str, Any] | str  # the call's input, or its raw text if it wasn't JSON
    message: str

    @property
    def checks(self) -> list[str]:
        """The verifier checks named in the message, one per error. A rejection with no
        verifier errors (bad JSON, a schema problem) counts as 'invalid_input'."""
        found = ISSUE_LINE.findall(self.message)
        return [check for check, _ in found] or ["invalid_input"]


def rejections(trace: list[dict[str, Any]]) -> list[Rejection]:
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
                try:
                    parsed: dict[str, Any] | str = json.loads(raw)
                except json.JSONDecodeError:
                    parsed = raw
                out.append(Rejection(name, parsed, str(turn.get("content", ""))))
    return out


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
