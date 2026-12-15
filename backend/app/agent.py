"""Agent loop: LLM <-> tools.

Each iteration sends the conversation so far to the model. When the model asks for
tools, we run them against the catalog and send the results back. The run ends when
submit_design is accepted, or fails when it hits the iteration cap.

Phase 2 adds the verifier: an accepted submission gets checked, and failures go
back to the model the same way tool errors do.
"""

import logging
from typing import Any, Protocol, cast

import anthropic

from app.catalog import Catalog
from app.config import settings
from app.models import DesignRequest, DesignResult, RunStats
from app.tools import SUBMIT_DESIGN, TOOLS, execute_tool

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are PartScout, a hardware engineer who turns a maker's project description into a \
complete, buildable parts list.

Work in this order:
1. Break the project into subsystems (for example: control, power, actuation, sensing).
2. For each subsystem, search the catalog for candidates and pick parts. You may only use \
parts returned by the catalog tools; never invent parts or ids.
3. Check that the parts work together before submitting: every part's supply voltage is \
covered by a battery or regulator output that can deliver the peak current; 5V-only signals \
going into a 3.3V controller need a level shifter or divider; the controller (or a driver \
board) has enough PWM, GPIO, I2C, and other interfaces for everything attached; motors and \
servos are driven through a suitable driver, not straight from logic pins.
4. Respect the budget if one is given. Prefer cheaper parts when they meet the need.
5. Call submit_design once with subsystems, BOM lines, and notes. Notes should cover power \
routing, level shifting, and anything the builder must source outside the catalog (wire, \
fasteners, chassis, charger).

Be efficient: search with categories and short keywords, and call several tools at once when \
the calls are independent."""

NUDGE = "Please finish by calling submit_design with your parts list."


class AgentError(Exception):
    """The agent couldn't produce a design (iteration cap, refusal, truncated output)."""


class _Messages(Protocol):
    def create(self, **kwargs: Any) -> Any: ...


class LLMClient(Protocol):
    """The slice of the Anthropic client the loop uses. Tests pass a fake."""

    @property
    def messages(self) -> _Messages: ...


def default_client() -> LLMClient:
    # The key comes from .env via settings (pydantic-settings doesn't export it to the
    # process environment). If it's unset, the SDK falls back to its own credential lookup.
    return cast(LLMClient, anthropic.Anthropic(api_key=settings.anthropic_api_key or None))


def _user_prompt(request: DesignRequest) -> str:
    prompt = f"Project: {request.prompt}"
    if request.budget_usd is not None:
        prompt += f"\nBudget: ${request.budget_usd:.2f} total"
    return prompt


def run_design(
    request: DesignRequest, catalog: Catalog, client: LLMClient | None = None
) -> DesignResult:
    client = client or default_client()
    model = settings.anthropic_model
    messages: list[dict[str, Any]] = [{"role": "user", "content": _user_prompt(request)}]
    stats = RunStats(
        model=model,
        iterations=0,
        tool_calls=0,
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
        rejected_submissions=0,
    )

    for _ in range(settings.agent_max_iterations):
        response = client.messages.create(
            model=model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=messages,
            # Caches the conversation prefix, so each iteration pays full price only
            # for what's new since the last one.
            cache_control={"type": "ephemeral"},
        )
        stats.iterations += 1
        usage = response.usage
        stats.input_tokens += usage.input_tokens
        stats.output_tokens += usage.output_tokens
        stats.cache_read_tokens += usage.cache_read_input_tokens or 0
        stats.cache_write_tokens += usage.cache_creation_input_tokens or 0

        if response.stop_reason == "refusal":
            raise AgentError("the model declined this request")
        if response.stop_reason == "max_tokens":
            raise AgentError("the model's response was cut off (max_tokens)")

        messages.append({"role": "assistant", "content": response.content})
        tool_uses = [b for b in response.content if b.type == "tool_use"]
        if not tool_uses:
            # The model stopped without submitting; ask it to finish.
            messages.append({"role": "user", "content": NUDGE})
            continue

        results: list[dict[str, Any]] = []
        accepted = None
        for block in tool_uses:
            stats.tool_calls += 1
            outcome = execute_tool(block.name, block.input, catalog, project=request.prompt)
            log.info("tool %s(%s) -> error=%s", block.name, block.input, outcome.is_error)
            if block.name == SUBMIT_DESIGN:
                if outcome.design is not None:
                    accepted = outcome.design
                else:
                    stats.rejected_submissions += 1
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": outcome.content,
                    "is_error": outcome.is_error,
                }
            )

        if accepted is not None:
            log.info("design accepted: %s", stats.model_dump())
            return DesignResult(design=accepted, stats=stats)
        # All results go back in one message, which keeps parallel tool calls working.
        messages.append({"role": "user", "content": results})

    log.warning("agent hit iteration cap: %s", stats.model_dump())
    raise AgentError(
        f"no accepted design after {settings.agent_max_iterations} model calls; "
        "try a more specific description"
    )
