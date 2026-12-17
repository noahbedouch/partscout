"""Run the eval suite.

    uv run python -m evals.run                    # offline oracle check (free)
    uv run python -m evals.run --mode null        # offline null check (free)
    uv run python -m evals.run --mode live --max-cost 0.25   # real API calls (costs money)

Each run writes evals/results/<run id>/ with results.jsonl (one graded row per case),
traces/<case>_rep0.json (the full conversation), errors.jsonl (attempts that failed
before producing a gradable outcome: API errors, or the spend guard stopping a case
partway), and summary.json. Live runs also append their summary to evals/history.jsonl,
which is committed, to track scores and cost over time.
"""

import argparse
import json
import logging
import math
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import anthropic

from app.agent import AgentError, LLMClient, run_design
from app.catalog import Catalog
from app.config import settings
from app.models import DesignRequest, DesignResult
from evals.cases import EVALS_DIR, Case, load_cases, load_reference
from evals.clients import BudgetExhausted, Ledger, RecordingClient, ScriptedClient, cost_usd
from evals.grade import grade
from evals.traces import Rejection, rejection_summary

# USD per million tokens (input, output), first-party API. Live runs refuse a model
# that isn't listed, since the spend guard can't work without a price.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
}

RESULTS_DIR = EVALS_DIR / "results"
HISTORY_PATH = EVALS_DIR / "history.jsonl"


def wilson_interval(passed: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% confidence interval for a pass rate; honest at small n, unlike +/- 2 sigma."""
    if n == 0:
        return (0.0, 0.0)
    p = passed / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (round(max(0.0, center - half), 4), round(min(1.0, center + half), 4))


@dataclass
class CaseOutcome:
    row: dict[str, Any] | None  # graded result, or None when the attempt errored
    error: dict[str, Any] | None  # why it couldn't be graded
    trace: list[dict[str, Any]]
    cost_usd: float


@dataclass
class SuiteResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    spent_usd: float = 0.0


def run_case(
    case: Case, client: LLMClient, catalog: Catalog, model: str, ledger: Ledger
) -> CaseOutcome:
    recorder = RecordingClient(client, ledger)
    request = DesignRequest(prompt=case.prompt, budget_usd=case.budget_usd)
    result: DesignResult | None = None
    failure: str | None = None
    # Recorded as the agent rejects them: the trace lacks the turn a run ends on.
    rejected: list[dict[str, Any]] = []

    def record(tool: str, tool_input: Any, message: str) -> None:
        checks = Rejection(tool, tool_input, message).checks
        # The input too, so evals.replay can re-check it against later code.
        rejected.append({"tool": tool, "checks": checks, "message": message, "input": tool_input})

    started = time.perf_counter()
    try:
        result = run_design(request, catalog, client=recorder, model=model, on_rejection=record)
    except AgentError as e:
        failure = e.kind
    except (anthropic.APIError, BudgetExhausted) as e:
        # Not the agent's doing (a serving failure, or our own spend guard), so it isn't
        # scored; errors.jsonl keeps it, with what it cost. After an API error the spend
        # of the failed call is unknown, so the run stops rather than carrying on.
        ledger.exhausted = True
        cost = cost_usd(recorder.usage, ledger.price)
        error = {
            "prompt_id": case.id,
            "failure_class": "budget_halt" if isinstance(e, BudgetExhausted) else "api_error",
            "error": f"{type(e).__name__}: {e}",
            "model": model,
            "iterations": recorder.calls,
            "usage": recorder.usage,
            "cost_usd": cost,
        }
        return CaseOutcome(None, error, recorder.trace(), cost)
    latency = round(time.perf_counter() - started, 2)

    design = result.design if result else None
    report = result.infeasible if result else None
    g = grade(case, design, catalog, failure, report)
    cost = cost_usd(recorder.usage, ledger.price)
    row: dict[str, Any] = {
        "prompt_id": case.id,
        "prompt": case.prompt,
        "tags": case.tags,
        "expect": case.expect,
        "status": "ok",
        "outcome": "design" if design else "infeasible" if report else "no_design",
        "failure_kind": failure,
        "grade": g.scores(),
        "details": g.details,
        "model": model,
        "iterations": recorder.calls,
        "tool_calls": result.stats.tool_calls if result else None,
        "rejected_submissions": len(rejected),
        # Passed on its first final answer, with no verifier rejection to recover from.
        "first_try": bool(g.passed and not rejected),
        "rejections": rejected,
        "usage": recorder.usage,
        "cost_usd": cost,
        "latency_s": latency,
        "bom_total_usd": design.total_cost_usd if design else None,
        # What bom_total_usd and the budget check include: priced catalog parts only.
        "budget_scope": "catalog_parts",
        "budget_usd": case.effective_budget,
        "warnings": len(design.warnings) if design else None,
        "infeasible": report.model_dump() if report else None,
    }
    return CaseOutcome(row, None, recorder.trace(), cost)


def _append(path: Path, record: dict[str, Any]) -> None:
    # newline="\n": text mode on Windows would otherwise write CRLF into a file git
    # stores as LF.
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(record) + "\n")


def run_suite(
    cases: list[Case],
    catalog: Catalog,
    make_client: Callable[[Case], LLMClient],
    *,
    model: str,
    ledger: Ledger,
    out_dir: Path,
    echo: Callable[[str], None] = print,
) -> SuiteResult:
    """Run cases one at a time, writing results as each finishes. Once the spend guard
    stops a call, or an API call fails, the remaining cases are skipped."""
    (out_dir / "traces").mkdir(parents=True)
    suite = SuiteResult()
    for case in cases:
        if ledger.exhausted:
            suite.skipped.append(case.id)
            continue
        outcome = run_case(case, make_client(case), catalog, model, ledger)
        (out_dir / "traces" / f"{case.id}_rep0.json").write_text(
            json.dumps(outcome.trace, indent=2), encoding="utf-8", newline="\n"
        )
        if outcome.error is not None:
            suite.errors.append(outcome.error)
            _append(out_dir / "errors.jsonl", outcome.error)
            echo(f"ERROR {case.id} ({outcome.error['failure_class']}): {outcome.error['error']}")
            continue
        row = outcome.row
        assert row is not None
        suite.rows.append(row)
        _append(out_dir / "results.jsonl", row)
        verdict = "PASS" if row["grade"]["pass"] else "FAIL"
        extra = f" ({row['failure_kind']})" if row["failure_kind"] else ""
        echo(
            f"{verdict} {case.id}{extra}: {row['iterations']} calls, API ${outcome.cost_usd:.4f}"
            + (f", {len(row['rejections'])} rejected" if row["rejections"] else "")
            + (f" - {row['details'][0]}" if row["details"] else "")
        )
    suite.spent_usd = ledger.spent_usd
    if suite.skipped:
        echo(f"run stopped early; skipped: {', '.join(suite.skipped)}")
    return suite


def summarize(suite: SuiteResult, *, run_id: str, mode: str, model: str) -> dict[str, Any]:
    rows = suite.rows
    n = len(rows)
    passed = sum(int(r["grade"]["pass"]) for r in rows)

    def tally(key: Callable[[dict[str, Any]], list[str]]) -> dict[str, str]:
        groups: dict[str, list[int]] = {}
        for r in rows:
            for k in key(r):
                groups.setdefault(k, []).append(int(r["grade"]["pass"]))
        return {k: f"{sum(v)}/{len(v)}" for k, v in sorted(groups.items())}

    failures: dict[str, int] = {}
    for r in rows:
        if r["failure_kind"]:
            failures[r["failure_kind"]] = failures.get(r["failure_kind"], 0) + 1
    usage_keys = ("input", "output", "cache_read", "cache_write")
    return {
        "run_id": run_id,
        "mode": mode,
        "model": model,
        "cases": n,
        "passed": passed,
        "pass_rate": round(passed / n, 4) if n else 0.0,
        "pass_rate_ci95": wilson_interval(passed, n),
        # Shown separately: solvable and impossible cases measure different skills.
        "by_expect": tally(lambda r: [r["expect"]]),
        "by_tag": tally(lambda r: r["tags"]),
        "failed_cases": [r["prompt_id"] for r in rows if not r["grade"]["pass"]],
        # With every case passing, this is what still varies run to run.
        **rejection_summary(rows),
        "failure_kinds": failures,
        "errors": len(suite.errors),
        "skipped": suite.skipped,
        # API spend on model calls (not parts), including errored attempts.
        "cost_usd": round(suite.spent_usd, 6),
        "usage": {k: sum(r["usage"][k] for r in rows) for k in usage_keys},
        "mean_iterations": round(sum(r["iterations"] for r in rows) / n, 2) if n else 0,
        "mean_latency_s": round(sum(r["latency_s"] for r in rows) / n, 2) if n else 0,
    }


def select_cases(cases: list[Case], ids: list[str], tags: list[str]) -> list[Case]:
    unknown = set(ids) - {c.id for c in cases}
    if unknown:
        raise SystemExit(f"unknown case ids: {', '.join(sorted(unknown))}")
    unknown_tags = set(tags) - {t for c in cases for t in c.tags}
    if unknown_tags:
        raise SystemExit(f"unknown tags: {', '.join(sorted(unknown_tags))}")
    if ids:
        cases = [c for c in cases if c.id in ids]
    if tags:
        cases = [c for c in cases if set(tags) & set(c.tags)]
    if not cases:
        raise SystemExit("no cases match those filters")
    return cases


def new_run_id(mode: str, model: str) -> str:
    # The random suffix keeps two runs in the same second from sharing a folder.
    return f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}-{mode}-{model}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the PartScout design-agent evals.")
    parser.add_argument("--mode", choices=["oracle", "null", "live"], default="oracle")
    parser.add_argument("--case", action="append", default=[], help="run only this case id")
    parser.add_argument("--tag", action="append", default=[], help="run only cases with a tag")
    parser.add_argument("--model", default=settings.anthropic_model)
    parser.add_argument(
        "--max-cost",
        type=float,
        default=0.25,
        help="live mode estimated spend guard in USD (see evals.clients.Ledger)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    # The agent warns on every iteration cap, which no_design cases hit on purpose.
    logging.getLogger("app.agent").setLevel(logging.ERROR)

    cases = select_cases(load_cases(), args.case, args.tag)
    catalog = Catalog.from_json(settings.catalog_path)
    make_client: Callable[[Case], LLMClient]
    if args.mode == "live":
        if args.model not in PRICES:
            raise SystemExit(f"no price for {args.model}; add it to PRICES to guard spend")
        try:
            ledger = Ledger(PRICES[args.model], args.max_cost)
        except ValueError as e:
            raise SystemExit(str(e)) from e
        # No SDK retries: a retried call would bypass the ledger's per-call check.
        live = cast(
            LLMClient,
            anthropic.Anthropic(
                api_key=settings.anthropic_api_key or None, timeout=120.0, max_retries=0
            ),
        )

        def make_client(case: Case) -> LLMClient:
            return live

        model = args.model
        print(
            f"live run: {len(cases)} cases on {model}, estimated spend guard ${args.max_cost:.2f}"
        )
    else:
        ledger = Ledger((0.0, 0.0))
        model = f"scripted-{args.mode}"
        oracle = args.mode == "oracle"

        def make_client(case: Case) -> LLMClient:
            return ScriptedClient(load_reference(case.id) if oracle else None)

    run_id = new_run_id(args.mode, model)
    out_dir = RESULTS_DIR / run_id
    suite = run_suite(cases, catalog, make_client, model=model, ledger=ledger, out_dir=out_dir)
    summary = summarize(suite, run_id=run_id, mode=args.mode, model=model)
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8", newline="\n"
    )
    if args.mode == "live":
        _append(HISTORY_PATH, summary)

    lo, hi = summary["pass_rate_ci95"]
    expect = summary["by_expect"]
    print(
        f"\n{summary['passed']}/{summary['cases']} passed "
        f"({summary['pass_rate']:.0%}, 95% CI {lo:.0%}-{hi:.0%}) "
        f"[design {expect.get('design', '0/0')}, no_design {expect.get('no_design', '0/0')}], "
        f"first try {summary['first_try_passed']}/{summary['cases']}, "
        f"API spend ${summary['cost_usd']:.4f}, {summary['errors']} errors -> {out_dir}"
    )
    # 2 = incomplete (errors or skipped cases), so scripts can tell it apart from a
    # finished run; failed cases alone are a score, not a run failure.
    return 2 if suite.errors or suite.skipped else 0


if __name__ == "__main__":
    sys.exit(main())
