import pytest

from app.agent import NUDGE, AgentError, run_design
from app.catalog import Catalog
from app.config import settings
from app.models import DesignRequest
from app.tools import SEARCH_PARTS, SUBMIT_DESIGN
from tests.designs import quadruped
from tests.fakes import FakeClient, FakeResponse, text, tool_call
from tests.test_tools import valid_submission

REQUEST = DesignRequest(prompt="a small robot car that drives around", budget_usd=50)


def test_search_then_submit(catalog: Catalog) -> None:
    client = FakeClient(
        [
            FakeResponse(
                [text("Looking for parts"), tool_call(SEARCH_PARTS, {"category": "motor"})]
            ),
            FakeResponse([tool_call(SUBMIT_DESIGN, valid_submission(), "call_2")]),
        ]
    )
    result = run_design(REQUEST, catalog, client)

    assert [line.part_id for line in result.design.bom_lines] == [
        "raspberry-pi-pico",
        "adafruit-drv8833",
        "adafruit-tt-motor-200rpm",
        "samsung-18650-25r",
    ]
    assert result.stats.verification_rounds == 1
    assert result.design.warnings  # the 18650 sag warnings ride along
    assert result.stats.iterations == 2
    assert result.stats.tool_calls == 2
    assert result.stats.input_tokens == 200

    first, second = client.messages.calls
    assert "Budget: $50.00" in first["messages"][0]["content"]
    # The search result went back to the model, tied to the right tool call.
    tool_result = second["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result"
    assert tool_result["tool_use_id"] == "call_1"
    assert not tool_result["is_error"]


def test_rejected_submission_is_sent_back_for_a_fix(catalog: Catalog) -> None:
    bad = valid_submission()
    bad["bom_lines"][0]["part_id"] = "invented-board"
    client = FakeClient(
        [
            FakeResponse([tool_call(SUBMIT_DESIGN, bad, "call_1")]),
            FakeResponse([tool_call(SUBMIT_DESIGN, valid_submission(), "call_2")]),
        ]
    )
    result = run_design(REQUEST, catalog, client)

    assert result.stats.rejected_submissions == 1
    assert result.stats.verification_rounds == 1  # structural rejection skips the verifier
    feedback = client.messages.calls[1]["messages"][-1]["content"][0]
    assert feedback["is_error"]
    assert "invented-board" in feedback["content"]


def test_verification_failure_is_revised_in_the_loop(catalog: Catalog) -> None:
    request = DesignRequest(prompt="a quadruped robot that walks, under $250")
    client = FakeClient(
        [
            FakeResponse([tool_call(SUBMIT_DESIGN, quadruped(regulators=1), "call_1")]),
            FakeResponse([tool_call(SUBMIT_DESIGN, quadruped(regulators=2), "call_2")]),
        ]
    )
    result = run_design(request, catalog, client)

    assert result.stats.verification_rounds == 2
    assert result.stats.rejected_submissions == 1
    first, second = client.messages.calls
    assert "Budget: $250.00" in first["messages"][0]["content"]  # inferred from the prompt
    feedback = second["messages"][-1]["content"][0]
    assert feedback["is_error"]
    assert "[power_current]" in feedback["content"]
    assert "pololu-d36v50f5" in feedback["content"]


def test_parallel_tool_calls_return_in_one_message(catalog: Catalog) -> None:
    client = FakeClient(
        [
            FakeResponse(
                [
                    tool_call(SEARCH_PARTS, {"category": "motor"}, "a"),
                    tool_call(SEARCH_PARTS, {"category": "battery"}, "b"),
                ]
            ),
            FakeResponse([tool_call(SUBMIT_DESIGN, valid_submission(), "c")]),
        ]
    )
    run_design(REQUEST, catalog, client)
    results = client.messages.calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"]


def test_stopping_without_submitting_gets_a_nudge(catalog: Catalog) -> None:
    client = FakeClient(
        [
            FakeResponse([text("Here's my plan...")], stop_reason="end_turn"),
            FakeResponse([tool_call(SUBMIT_DESIGN, valid_submission())]),
        ]
    )
    run_design(REQUEST, catalog, client)
    assert client.messages.calls[1]["messages"][-1] == {"role": "user", "content": NUDGE}


def test_iteration_cap(catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "agent_max_iterations", 3)
    client = FakeClient(
        [FakeResponse([tool_call(SEARCH_PARTS, {"category": "sensor"})]) for _ in range(3)]
    )
    with pytest.raises(AgentError, match="3 model calls"):
        run_design(REQUEST, catalog, client)


def test_refusal_raises(catalog: Catalog) -> None:
    client = FakeClient([FakeResponse([], stop_reason="refusal")])
    with pytest.raises(AgentError, match="declined"):
        run_design(REQUEST, catalog, client)
