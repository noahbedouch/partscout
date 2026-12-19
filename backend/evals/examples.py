"""Build the demo's saved examples from a live eval run, offline and free.

    uv run python -m evals.examples <live run dir>

Each example is a real answer the agent gave in that run, re-verified with the current
code (so its warnings and generated power wiring are current), plus the run's stats.
The result goes to frontend/src/examples.json with the catalog parts it uses, so the
page can show the examples before the API (which sleeps on the free host) wakes up.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.catalog import Catalog, MemoryCatalog
from app.config import REPO_ROOT, settings
from app.models import DesignResult, RunStats
from app.tools import execute_tool
from evals.cases import load_cases
from evals.traces import final_calls

OUT_PATH = REPO_ROOT / "frontend" / "src" / "examples.json"

# (case id, button label), in display order.
EXAMPLES = [
    ("robot-arm-4dof", "4-servo robot arm"),
    ("quadruped-12-servo", "12-servo quadruped"),
    ("camera-slider", "Camera slider"),
    ("esp32-ultrasonic-array", "ESP32 + 4 ultrasonic sensors"),
    ("wifi-logger-under-32", "WiFi logger under $32"),
    ("robot-arm-6dof-under-70", "Over budget"),
    ("oled-desk-clock", "Missing part"),
]


def build(run_dir: Path, catalog: Catalog) -> dict[str, Any]:
    rows = {
        r["prompt_id"]: r
        for r in map(json.loads, (run_dir / "results.jsonl").read_text("utf-8").splitlines())
    }
    cases = {c.id: c for c in load_cases()}
    examples = []
    used: set[str] = set()
    for case_id, label in EXAMPLES:
        case, row = cases[case_id], rows[case_id]
        trace = json.loads((run_dir / "traces" / f"{case_id}_rep0.json").read_text("utf-8"))
        result = None
        for tool, tool_input in final_calls(trace):
            if isinstance(tool_input, str):
                continue
            outcome = execute_tool(
                tool, tool_input, catalog, project=case.prompt, budget_usd=case.effective_budget
            )
            if outcome.design is not None or outcome.infeasible is not None:
                usage = row["usage"]
                stats = RunStats(
                    model=row["model"],
                    iterations=row["iterations"],
                    tool_calls=row["tool_calls"],
                    input_tokens=usage["input"],
                    output_tokens=usage["output"],
                    cache_read_tokens=usage["cache_read"],
                    cache_write_tokens=usage["cache_write"],
                    rejected_submissions=row["rejected_submissions"],
                    verification_rounds=row["rejected_submissions"] + 1,
                )
                result = DesignResult(
                    design=outcome.design, infeasible=outcome.infeasible, stats=stats
                )
        if result is None:
            raise SystemExit(f"{case_id}: the current code no longer accepts its saved answer")
        if result.design:
            used |= {b.part_id for b in result.design.bom_lines}
        if result.infeasible:
            used |= {p.part_id for p in result.infeasible.minimum_parts}
        dumped = result.model_dump(mode="json")
        examples.append({"id": case_id, "label": label, "prompt": case.prompt, "result": dumped})
    found = [p for pid in sorted(used) if (p := catalog.get(pid)) is not None]
    parts = [p.model_dump(mode="json") for p in found]
    return {"source_run": run_dir.name, "examples": examples, "parts": parts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the demo's saved examples.")
    parser.add_argument("run", type=Path, help="a live eval run directory")
    args = parser.parse_args(argv)
    data = build(args.run, MemoryCatalog.from_json(settings.catalog_path))
    OUT_PATH.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {len(data['examples'])} examples to {OUT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
