"""A scripted stand-in for the Anthropic client, so agent tests run offline and free.

The response classes are the evals' offline ones (evals.clients), re-exported here.
"""

from typing import Any

from evals.clients import FakeBlock, FakeResponse, FakeUsage

__all__ = ["FakeBlock", "FakeClient", "FakeResponse", "FakeUsage", "text", "tool_call"]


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
