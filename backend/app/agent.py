"""Agent loop: LLM <-> tools.

Each iteration sends the conversation so far to the model. When the model asks for
tools, we run them against the catalog and send the results back. The run ends when
the model's final answer is accepted: a design from submit_design, or a report from
report_infeasible that the catalog can't meet the request. It fails at the iteration
cap or when the model keeps making the same rejected answer.

submit_design runs the verifier (app.verify) and report_infeasible checks its own
evidence; either way, errors go back to the model as a tool error, so it revises and
tries again inside the same loop.
"""

import logging
from collections.abc import Callable
from typing import Any, Protocol, cast

import anthropic

from app.catalog import Catalog
from app.config import settings
from app.models import DesignRequest, DesignResult, RunStats
from app.tools import CHECK_POWER, FINAL_TOOLS, TOOLS, execute_tool
from app.verify import infer_budget

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are PartScout, a hardware engineer who turns a maker's project description into a \
complete, buildable parts list.

Work in this order:
1. Break the project into subsystems (for example: control, power, actuation, sensing).
2. For each subsystem, search the catalog for candidates and pick parts. You may only use \
parts returned by the catalog tools; never invent parts or ids.
3. Plan the wiring. Power: every power input is fed by a battery, wall supply, regulator, \
or board power pin whose voltage fits the input and whose current covers the PEAK draw of \
everything it feeds (servos and motors stall at several times their running current). \
Signals: every interface a part requires comes from a part that provides it, without \
exceeding its count; 5V-only and 3.3V-only parts can't share signals without a level \
shifter; servos and motors run through driver boards, not straight from logic pins. \
A signal connection's quantity counts units of the consumer, never pins: each unit \
automatically gets the pin count it requires (one A4988 needing 2 gpio is quantity 1, or \
omit it; two HC-SR04s are quantity 2). \
With more than one unit of a supply (e.g. 2 regulators), set source_unit on each of its \
power connections; each unit has its own current limit and one load unit can't draw from two. \
Servos plugged into a servo driver's headers draw from its shared V+ rail: connect them to \
the driver's rail output and feed its V+ input from exactly one supply (use one driver board \
per supply to split servos), or wire their power straight from a supply instead. Before \
connecting servos or motors to any one output (a servo rail, a regulator unit, a battery, \
a wall supply), add up the peak (stall) currents of everything on it and compare the total \
with that output's max_current_ma; if it's over, spread the loads across more units, \
boards, or supplies.
4. Call check_power with your draft's parts, power_connections, output_settings, and \
the driver -> motor signal_connections (motor current is counted through them). It runs \
the verifier's power checks and lists each supply output's peak load against its limit. \
Fix every error it reports and check again before you submit.
5. Respect the budget if one is given; it covers the catalog parts on the BOM. Prefer \
cheaper parts when they meet the need. Don't state a total build cost in the notes: \
items bought elsewhere aren't priced.
6. Call submit_design with subsystems, BOM lines, power_connections, signal_connections, \
output_settings, and notes. Use the exact power input/output names from the catalog. Every \
adjustable regulator output that feeds something needs an entry in output_settings; that \
voltage is what gets checked and shown to the builder, so don't put voltage-setting \
instructions in the notes. Power wiring instructions are generated from your \
power_connections, so the notes shouldn't describe power routing either (and must never \
tell the builder to join supply outputs together). Notes cover \
anything the builder must source outside the catalog (wire, fasteners, chassis, charger) \
and assembly tips.

If the catalog can't meet the request, call report_infeasible instead of submitting a \
design that drops or substitutes something the user asked for (e.g. cheaper servos than \
the ones they named). For a budget that's too small, list the parts the request can't do \
without, at the quantities it needs.

A verifier checks the submission against catalog specs. If it reports errors, fix every \
one (swap parts, add parts, rewire) and resubmit the complete design.

Be efficient: search with categories and short keywords, and call several tools at once when \
the calls are independent."""

NUDGE = (
    "Please finish by calling submit_design with your parts list, or report_infeasible if "
    "the catalog can't meet the request."
)


class AgentError(Exception):
    """The agent couldn't produce a design (iteration cap, refusal, truncated output).

    `kind` names the failure for callers that count them (the eval runner): refusal,
    max_tokens, stalled, or iteration_cap.
    """

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


class _Messages(Protocol):
    def create(self, **kwargs: Any) -> Any: ...


class LLMClient(Protocol):
    """The slice of the Anthropic client the loop uses. Tests pass a fake."""

    @property
    def messages(self) -> _Messages: ...


def default_client(max_retries: int = 2) -> LLMClient:
    # The key comes from .env via settings (pydantic-settings doesn't export it to the
    # process environment). If it's unset, the SDK falls back to its own credential lookup.
    return cast(
        LLMClient,
        anthropic.Anthropic(api_key=settings.anthropic_api_key or None, max_retries=max_retries),
    )


def _user_prompt(request: DesignRequest, budget_usd: float | None) -> str:
    prompt = f"Project: {request.prompt}"
    if budget_usd is not None:
        prompt += f"\nBudget: ${budget_usd:.2f} for the catalog parts"
    return prompt


def run_design(
    request: DesignRequest,
    catalog: Catalog,
    client: LLMClient | None = None,
    model: str | None = None,
    on_rejection: Callable[[str, Any, str], None] | None = None,
) -> DesignResult:
    """on_rejection(tool, input, message) is called for every final answer the verifier
    sends back, as it happens, including in the turn a run ends on (the eval runner
    counts them)."""
    client = client or default_client()
    model = model or settings.anthropic_model
    budget = request.budget_usd or infer_budget(request.prompt)
    messages: list[dict[str, Any]] = [{"role": "user", "content": _user_prompt(request, budget)}]
    stats = RunStats(
        model=model,
        iterations=0,
        tool_calls=0,
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
        rejected_submissions=0,
        verification_rounds=0,
    )

    # Rejection messages the model saw after its last failed submit (for stall detection).
    previous_rejections: set[str] = set()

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
            raise AgentError("the model declined this request", "refusal")
        if response.stop_reason == "max_tokens":
            raise AgentError("the model's response was cut off (max_tokens)", "max_tokens")

        messages.append({"role": "assistant", "content": response.content})
        tool_uses = [b for b in response.content if b.type == "tool_use"]
        if not tool_uses:
            # The model stopped without submitting; ask it to finish.
            messages.append({"role": "user", "content": NUDGE})
            continue

        results: list[dict[str, Any]] = []
        accepted = None
        infeasible = None
        turn_rejections: set[str] = set()
        for block in tool_uses:
            stats.tool_calls += 1
            stats.power_checks += block.name == CHECK_POWER
            outcome = execute_tool(
                block.name, block.input, catalog, project=request.prompt, budget_usd=budget
            )
            stats.verification_rounds += outcome.verified
            log.info("tool %s(%s) -> error=%s", block.name, block.input, outcome.is_error)
            if block.name in FINAL_TOOLS:
                if outcome.design is not None:
                    accepted = outcome.design
                elif outcome.infeasible is not None:
                    infeasible = outcome.infeasible
                else:
                    stats.rejected_submissions += 1
                    turn_rejections.add(outcome.content)
                    if on_rejection is not None:
                        on_rejection(block.name, block.input, outcome.content)
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": outcome.content,
                    "is_error": outcome.is_error,
                }
            )

        # An accepted design wins, even if the same response also had a rejected one.
        if accepted is not None:
            log.info("design accepted: %s", stats.model_dump())
            return DesignResult(design=accepted, stats=stats)
        if infeasible is not None:
            log.info("reported infeasible (%s): %s", infeasible.reason, stats.model_dump())
            return DesignResult(infeasible=infeasible, stats=stats)
        # Compare across model turns, after every block ran: if all of this turn's
        # rejections are ones the model was already shown, it isn't making progress
        # and more calls would only spend credits.
        if turn_rejections:
            if turn_rejections <= previous_rejections:
                log.warning("repeated identical rejection: %s", stats.model_dump())
                raise AgentError(
                    "the design kept failing with the same problems; "
                    "try rewording the project or relaxing a constraint",
                    "stalled",
                )
            previous_rejections = turn_rejections
        # All results go back in one message, which keeps parallel tool calls working.
        messages.append({"role": "user", "content": results})

    log.warning("agent hit iteration cap: %s", stats.model_dump())
    raise AgentError(
        f"no accepted design after {settings.agent_max_iterations} model calls; "
        "try a more specific description",
        "iteration_cap",
    )
