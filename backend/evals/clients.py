"""Clients for the eval runner: offline scripted ones, and a recorder for transcripts.

Offline modes exercise the real agent loop and grader with no API calls:
- oracle: the "model" submits the case's reference design. Every case should pass;
  if one doesn't, the harness, the grader, or a reference is broken.
- null: the "model" only ever replies with text, so no design comes back. Only the
  no_design cases should pass. A higher score means the grader is too lenient.
"""

import dataclasses
import json
import math
from dataclasses import dataclass, field
from typing import Any

from app.agent import LLMClient
from app.tools import SUBMIT_DESIGN


@dataclass
class _Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass
class _Block:
    type: str
    id: str = ""
    name: str = ""
    input: dict[str, Any] = field(default_factory=dict)
    text: str = ""


@dataclass
class _Response:
    content: list[_Block]
    stop_reason: str
    usage: _Usage = field(default_factory=_Usage)


class _ScriptedMessages:
    def __init__(self, submission: dict[str, Any] | None) -> None:
        self._submission = submission
        self._calls = 0

    def create(self, **kwargs: Any) -> _Response:
        self._calls += 1
        if self._submission is None:
            return _Response([_Block(type="text", text="I can't build this.")], "end_turn")
        block = _Block(
            type="tool_use", id=f"call_{self._calls}", name=SUBMIT_DESIGN, input=self._submission
        )
        return _Response([block], "tool_use")


class ScriptedClient:
    """Submits `submission` on every call, or only replies with text when it's None."""

    def __init__(self, submission: dict[str, Any] | None) -> None:
        self._messages = _ScriptedMessages(submission)

    @property
    def messages(self) -> _ScriptedMessages:
        return self._messages


def _usage_of(response: Any) -> dict[str, int]:
    u = response.usage
    return {
        "input": u.input_tokens,
        "output": u.output_tokens,
        "cache_read": u.cache_read_input_tokens or 0,
        "cache_write": u.cache_creation_input_tokens or 0,
    }


def cost_usd(usage: dict[str, int], price: tuple[float, float]) -> float:
    """Dollars for a usage total. Cache writes bill at 1.25x input, cache reads at 0.1x."""
    p_in, p_out = price
    dollars = (
        usage["input"] * p_in
        + usage["cache_write"] * p_in * 1.25
        + usage["cache_read"] * p_in * 0.1
        + usage["output"] * p_out
    ) / 1_000_000
    return round(dollars, 6)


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
        p_in, p_out = self.price
        chars = len(json.dumps(request, default=str))
        worst = (chars / 3 * p_in * 1.25 + int(request.get("max_tokens", 0)) * p_out) / 1e6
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
        self._messages = _RecordingMessages(inner, self)
        self.ledger = ledger
        self.last_request: dict[str, Any] | None = None
        self.last_response: Any = None
        self.calls = 0
        self.usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}

    def record(self, response: Any) -> None:
        self.last_response = response
        self.calls += 1
        usage = _usage_of(response)
        for k, v in usage.items():
            self.usage[k] += v
        if self.ledger is not None:
            self.ledger.charge(usage)

    @property
    def messages(self) -> _RecordingMessages:
        return self._messages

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
