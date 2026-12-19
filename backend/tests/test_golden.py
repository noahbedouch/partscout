"""Everything the model sees and the API returns, pinned byte for byte.

The model's behaviour depends on the exact text it is sent: the system prompt, the tool
definitions, and every tool result (search listings, verifier errors, power checks).
Saved eval runs are replayed against that text, and the frontend renders the API's JSON.
So this test runs every eval case through the real agent loop with the oracle client,
plus the past rejections in evals/regressions/, a dry run of each reference design,
and a search and lookup across the catalog, and compares the lot with
tests/golden/model_io.json.

A deliberate change to any of that text: regenerate with
    $env:UPDATE_GOLDEN = "1"; uv run pytest tests/test_golden.py; Remove-Item Env:UPDATE_GOLDEN
and review the diff of the JSON file like any other change.
"""

import json
import os
from pathlib import Path
from typing import Any

from app.agent import NUDGE, SYSTEM_PROMPT, run_design
from app.catalog import MemoryCatalog
from app.models import Category, DesignRequest
from app.tools import CHECK_POWER, GET_PART, SEARCH_PARTS, SUBMIT_DESIGN, TOOLS, execute_tool
from evals.cases import EVALS_DIR, load_cases, load_reference
from evals.clients import ScriptedClient
from tests.designs import draft

GOLDEN = Path(__file__).parent / "golden" / "model_io.json"


class _Recorder:
    """Passes calls to a scripted client and keeps each request's messages."""

    def __init__(self, inner: ScriptedClient) -> None:
        self.inner = inner
        self.requests: list[Any] = []

    @property
    def messages(self) -> "_Recorder":
        return self

    def create(self, **kwargs: Any) -> Any:
        assert kwargs.pop("system") == SYSTEM_PROMPT
        assert kwargs.pop("tools") == TOOLS
        self.requests.append(json.loads(json.dumps(kwargs, default=_plain)))
        return self.inner.messages.create(**kwargs)


def _plain(obj: Any) -> Any:
    return obj.__dict__ if hasattr(obj, "__dict__") else str(obj)


def _outcome(
    name: str,
    tool_input: Any,
    catalog: MemoryCatalog,
    project: str = "",
    budget_usd: float | None = None,
) -> dict[str, Any]:
    out = execute_tool(name, tool_input, catalog, project=project, budget_usd=budget_usd)
    return {
        "content": out.content,
        "is_error": out.is_error,
        "verified": out.verified,
        "design": out.design.model_dump(mode="json") if out.design else None,
        "infeasible": out.infeasible.model_dump(mode="json") if out.infeasible else None,
    }


def snapshot(catalog: MemoryCatalog) -> dict[str, Any]:
    snap: dict[str, Any] = {"system_prompt": SYSTEM_PROMPT, "nudge": NUDGE, "tools": TOOLS}

    for case in load_cases():
        ref = load_reference(case.id)
        assert ref is not None, case.id
        tool, tool_input = ref
        recorder = _Recorder(ScriptedClient(ref))
        request = DesignRequest(prompt=case.prompt, budget_usd=case.budget_usd)
        result = run_design(request, catalog, recorder, model="golden")
        snap[f"case/{case.id}"] = {
            "requests": recorder.requests,
            # The accepted answer ends the run, so its tool result never reaches a request.
            "reference": _outcome(
                tool, tool_input, catalog, project=case.prompt, budget_usd=case.effective_budget
            ),
            "result": result.model_dump(mode="json"),
        }
        if tool == SUBMIT_DESIGN:
            snap[f"check_power/{case.id}"] = _outcome(
                CHECK_POWER, draft(tool_input), catalog, project=case.prompt
            )

    for path in sorted((EVALS_DIR / "regressions").glob("*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        snap[f"regression/{path.stem}"] = _outcome(
            rec["tool"], rec["input"], catalog, project=rec["prompt"], budget_usd=rec["budget_usd"]
        )

    for category in Category:
        snap[f"search/{category.value}"] = _outcome(
            SEARCH_PARTS, {"category": category.value, "limit": 25}, catalog
        )
    for part in catalog.all():
        snap[f"get_part/{part.id}"] = _outcome(GET_PART, {"part_id": part.id}, catalog)
    return snap


def test_model_io_matches_golden(catalog: MemoryCatalog) -> None:
    current = json.dumps(snapshot(catalog), indent=1, ensure_ascii=False) + "\n"
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(current, encoding="utf-8", newline="\n")
    expected = GOLDEN.read_text(encoding="utf-8")
    # Compared as text, not parsed JSON, so key order (which the API emits) counts too.
    assert current == expected, "model-facing text or API output changed; see module docstring"
