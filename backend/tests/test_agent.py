import pytest

from app.agent import NUDGE, AgentError, run_design
from app.catalog import Catalog
from app.config import settings
from app.models import DesignRequest
from app.tools import CHECK_POWER, REPORT_INFEASIBLE, SEARCH_PARTS, SUBMIT_DESIGN
from tests.designs import quadruped
from tests.fakes import FakeClient, FakeResponse, text, tool_call
from tests.test_tools import draft, valid_submission

REQUEST = DesignRequest(prompt="a small robot car that drives around", budget_usd=50)
QUAD_REQUEST = DesignRequest(prompt="a quadruped robot that walks, under $250")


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

    assert result.design is not None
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


def test_repeated_identical_rejection_stops_early(catalog: Catalog) -> None:
    stuck = quadruped(regulators=1)
    client = FakeClient(
        [
            FakeResponse([tool_call(SUBMIT_DESIGN, stuck, "call_1")]),
            FakeResponse([tool_call(SUBMIT_DESIGN, stuck, "call_2")]),
            FakeResponse([tool_call(SUBMIT_DESIGN, quadruped(regulators=2), "call_3")]),
        ]
    )
    with pytest.raises(AgentError, match="same problems"):
        run_design(REQUEST, catalog, client)
    assert len(client.messages.calls) == 2  # stopped instead of spending a third call


def test_different_rejections_keep_going(catalog: Catalog) -> None:
    unassigned = quadruped(regulators=2, assign_units=False)
    client = FakeClient(
        [
            FakeResponse([tool_call(SUBMIT_DESIGN, quadruped(regulators=1), "call_1")]),
            FakeResponse([tool_call(SUBMIT_DESIGN, unassigned, "call_2")]),
            FakeResponse([tool_call(SUBMIT_DESIGN, quadruped(regulators=2), "call_3")]),
        ]
    )
    request = DesignRequest(prompt="a quadruped robot that walks, under $250")
    result = run_design(request, catalog, client)
    assert result.stats.rejected_submissions == 2


@pytest.mark.parametrize("valid_first", [True, False])
def test_valid_design_beside_a_repeated_rejection_is_accepted(
    catalog: Catalog, valid_first: bool
) -> None:
    bad, good = quadruped(regulators=1), quadruped(regulators=2)
    second_turn = [tool_call(SUBMIT_DESIGN, bad, "b"), tool_call(SUBMIT_DESIGN, good, "c")]
    if valid_first:
        second_turn.reverse()
    client = FakeClient(
        [
            FakeResponse([tool_call(SUBMIT_DESIGN, bad, "a")]),
            FakeResponse(second_turn),
        ]
    )
    result = run_design(QUAD_REQUEST, catalog, client)
    assert result.design is not None
    assert len(result.design.bom_lines) == 6
    assert result.stats.rejected_submissions == 2


def test_duplicate_bad_blocks_in_one_turn_still_get_feedback(catalog: Catalog) -> None:
    bad = quadruped(regulators=1)
    client = FakeClient(
        [
            FakeResponse([tool_call(SUBMIT_DESIGN, bad, "a"), tool_call(SUBMIT_DESIGN, bad, "b")]),
            FakeResponse([tool_call(SUBMIT_DESIGN, quadruped(regulators=2), "c")]),
        ]
    )
    result = run_design(QUAD_REQUEST, catalog, client)
    assert result.stats.iterations == 2
    feedback = client.messages.calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in feedback] == ["a", "b"]


INFEASIBLE_REPORT = {
    "reason": "over_budget",
    "explanation": "Twelve MG996R servos alone cost $120.",
    "minimum_parts": [{"part_id": "towerpro-mg996r", "quantity": 12}],
}
CHEAP_QUAD = DesignRequest(prompt="a quadruped with twelve MG996R servos, under $60")


def test_accepted_infeasibility_report_ends_the_run(catalog: Catalog) -> None:
    client = FakeClient([FakeResponse([tool_call(REPORT_INFEASIBLE, INFEASIBLE_REPORT)])])
    result = run_design(CHEAP_QUAD, catalog, client=client)
    assert result.design is None
    assert result.infeasible is not None
    assert result.infeasible.minimum_cost_usd == 120.0
    assert result.stats.iterations == 1


def test_rejected_infeasibility_report_is_sent_back(catalog: Catalog) -> None:
    within = {**INFEASIBLE_REPORT, "minimum_parts": [{"part_id": "towerpro-sg90", "quantity": 1}]}
    client = FakeClient(
        [
            FakeResponse([tool_call(REPORT_INFEASIBLE, within)]),
            FakeResponse([tool_call(REPORT_INFEASIBLE, INFEASIBLE_REPORT, "call_2")]),
        ]
    )
    result = run_design(CHEAP_QUAD, catalog, client=client)
    assert result.infeasible is not None
    assert result.stats.rejected_submissions == 1
    feedback = client.messages.calls[1]["messages"][-1]["content"][0]
    assert feedback["is_error"] and "within the $60.00 budget" in feedback["content"]


def test_design_wins_over_an_infeasibility_report_in_the_same_turn(catalog: Catalog) -> None:
    client = FakeClient(
        [
            FakeResponse(
                [
                    tool_call(REPORT_INFEASIBLE, INFEASIBLE_REPORT, "call_1"),
                    tool_call(SUBMIT_DESIGN, valid_submission(), "call_2"),
                ]
            )
        ]
    )
    # Both would be accepted on their own: $120 of servos is over the $50 budget, and
    # the robot car fits it.
    result = run_design(REQUEST, catalog, client=client)
    assert result.design is not None and result.infeasible is None


def test_power_check_is_counted_but_not_a_submission(catalog: Catalog) -> None:
    client = FakeClient(
        [
            FakeResponse([tool_call(CHECK_POWER, draft(quadruped(regulators=1)))]),
            FakeResponse([tool_call(SUBMIT_DESIGN, quadruped(regulators=2), "call_2")]),
        ]
    )
    result = run_design(QUAD_REQUEST, catalog, client)

    assert result.design is not None
    assert result.stats.power_checks == 1
    assert result.stats.rejected_submissions == 0
    assert result.stats.verification_rounds == 1
    # The dry run's findings went back as an ordinary result, not an error.
    check = client.messages.calls[1]["messages"][-1]["content"][0]
    assert not check["is_error"]
    assert "[power_current]" in check["content"]
