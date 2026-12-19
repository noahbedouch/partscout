"""Test doubles: a scripted stand-in for the Anthropic client, so agent tests run
offline and free, and a settable clock for the demo's spend guard.

The response classes are the evals' offline ones (evals.clients), re-exported here.
"""

from typing import Any

from app.demo import SpendGuard
from evals.clients import FakeBlock, FakeResponse, FakeUsage

__all__ = [
    "Clock",
    "FakeBlock",
    "FakeClient",
    "FakeResponse",
    "FakeUsage",
    "make_guard",
    "text",
    "tool_call",
]


def tool_call(name: str, tool_input: dict[str, Any], call_id: str = "call_1") -> FakeBlock:
    return FakeBlock(type="tool_use", id=call_id, name=name, input=tool_input)


def text(t: str) -> FakeBlock:
    return FakeBlock(type="text", text=t)


class _FakeMessages:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> FakeResponse:
        # Snapshot the messages: the agent keeps appending to the same list.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        if not self._responses:
            raise AssertionError("agent made more model calls than the test scripted")
        return self._responses.pop(0)


class FakeClient:
    """Answers each model call with the next scripted response; one call too many fails."""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self.messages = _FakeMessages(responses)


class Clock:
    """A clock the test moves by hand (set `now`), for the spend guard's day and hour."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def make_guard(clock: Clock, **kw: Any) -> SpendGuard:
    """A spend guard with the demo's defaults; override any limit by keyword."""
    opts: dict[str, Any] = {
        "model": "claude-haiku-5-5",
        "daily_cap_usd": 0.25,
        "total_cap_usd": 2.0,
        "run_cap_usd": 0.03,
        "runs_per_hour": 5,
        "max_concurrent": 2,
        "clock": clock,
        **kw,
    }
    return SpendGuard(**opts)
