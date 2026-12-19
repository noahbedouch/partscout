"""Clients for the eval runner: offline scripted ones, and a recorder for transcripts.

Offline modes exercise the real agent loop and grader with no API calls:
- oracle: the "model" makes the case's reference call (a design, or an infeasibility
  report). Every case should pass; if one doesn't, the harness, the grader, or a
  reference is broken.
- null: the "model" only ever replies with text, so the run ends at the iteration cap.
  Nothing should pass; a pass means the grader is too lenient.
"""

import dataclasses
import json
import math
from dataclasses import dataclass, field
from typing import Any

from app.agent import LLMClient
from app.pricing import cost_usd, usage_of, worst_case_usd

# The token counts a usage total holds, as app.pricing.usage_of names them.
USAGE_KEYS = ("input", "output", "cache_read", "cache_write")

# Stand-ins for the SDK's response objects, for clients that run offline: the scripted
# ones here and the tests' fakes (tests/fakes.py).


@dataclass
class FakeUsage:
    # Nonzero by default, so tests that total tokens have something to add up.
    input_tokens: int = 100
    output_tokens: int = 50
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass
class FakeBlock:
    type: str
    id: str = ""
    name: str = ""
    input: dict[str, Any] = field(default_factory=dict)
    text: str = ""


@dataclass
class FakeResponse:
    content: list[FakeBlock]
    stop_reason: str = "tool_use"
    usage: FakeUsage = field(default_factory=FakeUsage)


class _ScriptedMessages:
    def __init__(self, call: tuple[str, dict[str, Any]] | None) -> None:
        self._call = call
        self._calls = 0

    def create(self, **kwargs: Any) -> FakeResponse:
        self._calls += 1
        # A scripted reply costs nothing, so it reports no tokens.
        usage = FakeUsage(input_tokens=0, output_tokens=0)
        if self._call is None:
            reply = FakeBlock(type="text", text="I can't build this.")
            return FakeResponse([reply], "end_turn", usage)
        name, tool_input = self._call
        block = FakeBlock(type="tool_use", id=f"call_{self._calls}", name=name, input=tool_input)
        return FakeResponse([block], "tool_use", usage)


class ScriptedClient:
    """Makes the tool call `call` (name, input) every turn, or only replies with text."""

    def __init__(self, call: tuple[str, dict[str, Any]] | None) -> None:
        self.messages = _ScriptedMessages(call)


class BudgetExhausted(Exception):
    """The next model call could push spending past the run's cap, so it wasn't made."""


class Ledger:
    """Spending for a whole run, shared by every case's client: an estimated spend guard.

    Before each model call it reserves a pessimistic estimate of that call: the full
    max_tokens of output, plus the request's input estimated at one token per 3
    characters (English text runs about 4) and billed at the cache-write rate, the most
    expensive input rate. If spent + reservation would cross the cap, the call isn't
    made. It's an estimate, not a hard bound: input with dense JSON or ids can run more
    tokens per character than that.
    """

    def __init__(self, price: tuple[float, float], cap_usd: float | None = None) -> None:
        if cap_usd is not None and not (math.isfinite(cap_usd) and cap_usd > 0):
            raise ValueError(f"spending cap must be a positive number, got {cap_usd}")
        self.price = price
        self.cap_usd = cap_usd
        self.spent_usd = 0.0
        self.exhausted = False

    def reserve(self, request: dict[str, Any]) -> None:
        if self.cap_usd is None:
            return
        worst = worst_case_usd(request, self.price)
        if self.spent_usd + worst > self.cap_usd:
            self.exhausted = True
            raise BudgetExhausted(
                f"next call could cost up to ${worst:.4f}; ${self.spent_usd:.4f} of the "
                f"${self.cap_usd:.2f} cap is spent"
            )

    def charge(self, usage: dict[str, int]) -> None:
        self.spent_usd += cost_usd(usage, self.price)


class _RecordingMessages:
    def __init__(self, inner: LLMClient, recorder: "RecordingClient") -> None:
        self._inner = inner
        self._recorder = recorder

    def create(self, **kwargs: Any) -> Any:
        # Snapshot the list: the agent keeps appending to it after the call.
        self._recorder.last_request = {**kwargs, "messages": list(kwargs["messages"])}
        # The request already holds the previous response; if this call fails, the
        # transcript shouldn't append that response a second time.
        self._recorder.last_response = None
        if self._recorder.ledger is not None:
            self._recorder.ledger.reserve(kwargs)
        response = self._inner.messages.create(**kwargs)
        self._recorder.record(response)
        return response


class RecordingClient:
    """Wraps a client: keeps the latest request and response for the transcript, totals
    token usage over every call (so a failed run's cost still counts), and checks each
    call against the run's Ledger when one is given."""

    def __init__(self, inner: LLMClient, ledger: Ledger | None = None) -> None:
        self.messages = _RecordingMessages(inner, self)
        self.ledger = ledger
        self.last_request: dict[str, Any] | None = None
        self.last_response: Any = None
        self.calls = 0
        self.usage = dict.fromkeys(USAGE_KEYS, 0)

    def record(self, response: Any) -> None:
        self.last_response = response
        self.calls += 1
        usage = usage_of(response)
        for k, v in usage.items():
            self.usage[k] += v
        if self.ledger is not None:
            self.ledger.charge(usage)

    def trace(self) -> list[dict[str, Any]]:
        """The whole conversation as role/content turns (the eval report trace format)."""
        if self.last_request is None:
            return []
        turns: list[dict[str, Any]] = [
            {"role": "system", "content": str(self.last_request.get("system", ""))}
        ]
        messages = list(self.last_request["messages"])
        if self.last_response is not None:
            messages.append({"role": "assistant", "content": self.last_response.content})
        for message in messages:
            turns.extend(_turns(message))
        return turns


def _block_dict(block: Any) -> dict[str, Any]:
    if isinstance(block, dict):
        return block
    if hasattr(block, "model_dump"):
        dumped: dict[str, Any] = block.model_dump(exclude_none=True)
        return dumped
    if dataclasses.is_dataclass(block) and not isinstance(block, type):
        return dataclasses.asdict(block)
    return {"type": "text", "text": str(block)}


def _turns(message: dict[str, Any]) -> list[dict[str, Any]]:
    role, content = message["role"], message["content"]
    if isinstance(content, str):
        return [{"role": role, "content": content}]
    turns: list[dict[str, Any]] = []
    for raw in content:
        block = _block_dict(raw)
        kind = block.get("type")
        if kind == "text":
            turns.append({"role": role, "content": block.get("text", "")})
        elif kind == "tool_use":
            turns.append(
                {
                    "role": "tool_call",
                    "name": block.get("name", ""),
                    "content": json.dumps(block.get("input", {}), indent=2),
                }
            )
        elif kind == "tool_result":
            turns.append({"role": "tool_result", "content": str(block.get("content", ""))})
    return turns
