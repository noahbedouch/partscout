"""A scripted stand-in for the Anthropic client, so agent tests run offline and free."""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakeUsage:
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
    def __init__(self, responses: list[FakeResponse]) -> None:
        self._messages = _FakeMessages(responses)

    @property
    def messages(self) -> _FakeMessages:
        return self._messages
