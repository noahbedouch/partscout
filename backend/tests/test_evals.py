"""The eval harness itself: cases, references, grader, runner, and spend guard. Offline."""

import json
import math
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest

from app.catalog import Catalog
from app.models import Design, Infeasibility, PartQuantity
from app.pricing import cost_usd
from app.tools import REPORT_INFEASIBLE, SUBMIT_DESIGN
from evals import run as run_module
from evals.cases import Case, load_cases, load_reference
from evals.clients import BudgetExhausted, Ledger, RecordingClient, ScriptedClient
from evals.grade import grade
from evals.replay import regrade, replay_run
from evals.run import main, run_suite, select_cases, summarize, wilson_interval
from evals.traces import accepted_final_answers, final_calls, rejections
from tests.fakes import FakeClient, FakeResponse, FakeUsage, text, tool_call

CASES = load_cases()
BY_ID = {c.id: c for c in CASES}


def reference_design(case: Case, catalog: Catalog, **changes: Any) -> Design:
    found = load_reference(case.id)
    assert found is not None and found[0] == SUBMIT_DESIGN
    ref = found[1]
    total = sum(catalog.get(b["part_id"]).price_usd * b["quantity"] for b in ref["bom_lines"])  # type: ignore[union-attr]
    data = {**ref, "project": case.prompt, "total_cost_usd": round(total, 2), **changes}
    return Design.model_validate(data)


def run(
    cases: list[Case], catalog: Catalog, tmp_path: Path, make_client: Any, ledger: Ledger
) -> Any:
    return run_suite(
        cases,
        catalog,
        make_client,
        model="test",
        ledger=ledger,
        out_dir=tmp_path / "run",
        echo=lambda _: None,
    )


# ---- cases and references --------------------------------------------------------


def test_every_case_has_a_reference_of_the_right_kind() -> None:
    assert len(CASES) >= 15
    for case in CASES:
        found = load_reference(case.id)
        assert found is not None, case.id
        assert found[0] == (SUBMIT_DESIGN if case.expect == "design" else REPORT_INFEASIBLE)


def test_requirements_name_real_parts(catalog: Catalog) -> None:
    for case in CASES:
        for req in case.requirements:
            for pid in req.parts:
                assert catalog.get(pid) is not None, f"{case.id}: {pid}"


def test_requirement_needs_exactly_one_target() -> None:
    with pytest.raises(ValueError):
        Case.model_validate(
            {
                "id": "x",
                "prompt": "a test project here",
                "expect": "design",
                "requirements": [
                    {"label": "both", "category": "servo", "parts": ["towerpro-sg90"]}
                ],
            }
        )


# ---- grader ---------------------------------------------------------------------


def test_reference_designs_grade_as_passing(catalog: Catalog) -> None:
    for case in CASES:
        if case.expect == "design":
            g = grade(case, reference_design(case, catalog), catalog)
            assert g.passed, (case.id, g.details)


def test_missing_usb_supply_fails_requirements(catalog: Catalog) -> None:
    case = BY_ID["pir-motion-detector"]
    design = reference_design(case, catalog)
    bom = [b for b in design.bom_lines if b.part_id != "usb-c-5v-3a-psu"]
    power = [p for p in design.power_connections if p.source != "usb-c-5v-3a-psu"]
    g = grade(
        case, design.model_copy(update={"bom_lines": bom, "power_connections": power}), catalog
    )
    assert not g.checks["requirements"]
    assert any("USB supply" in d for d in g.details)


def test_understated_total_still_fails_budget(catalog: Catalog) -> None:
    case = BY_ID["servo-sweeper"]  # under $25
    design = reference_design(case, catalog)
    pricey = [*design.bom_lines]
    pricey[0] = pricey[0].model_copy(update={"part_id": "arduino-mega-2560"})
    g = grade(
        case, design.model_copy(update={"bom_lines": pricey, "total_cost_usd": 10.0}), catalog
    )
    assert not g.checks["budget"]
    assert any("design says $10.00" in d for d in g.details)


def test_unknown_part_fails_without_crashing(catalog: Catalog) -> None:
    case = BY_ID["robot-car-basic"]
    design = reference_design(case, catalog)
    bom = [*design.bom_lines, design.bom_lines[0].model_copy(update={"part_id": "flux-capacitor"})]
    g = grade(case, design.model_copy(update={"bom_lines": bom}), catalog)
    assert not g.checks["parts_exist"] and not g.checks["verified"]


def test_verifier_errors_fail_the_case(catalog: Catalog) -> None:
    case = BY_ID["robot-car-basic"]
    design = reference_design(case, catalog)
    g = grade(case, design.model_copy(update={"power_connections": []}), catalog)
    assert not g.checks["verified"]


def report(*parts: tuple[str, int], reason: str = "over_budget") -> Infeasibility:
    return Infeasibility(
        reason=reason,
        explanation="test",
        minimum_parts=[PartQuantity(part_id=p, quantity=q) for p, q in parts],
    )


@pytest.mark.parametrize("kind", ["stalled", "iteration_cap", "refusal", "max_tokens"])
def test_giving_up_without_a_report_fails(catalog: Catalog, kind: str) -> None:
    g = grade(BY_ID["printer-under-15"], None, catalog, kind)
    assert not g.passed and "without reporting why" in g.details[0]


def test_report_covering_the_requested_parts_passes(catalog: Catalog) -> None:
    case = BY_ID["quadruped-mg996r-under-60"]
    assert grade(case, None, catalog, infeasible=report(("towerpro-mg996r", 12))).passed


def test_report_proving_cost_with_padding_fails(catalog: Catalog) -> None:
    case = BY_ID["quadruped-mg996r-under-60"]  # needs 12 MG996R, under $60
    # 5 MG996R ($50) plus a pile of other parts: over $60 only because of the padding.
    padded = report(("towerpro-mg996r", 5), ("arduino-mega-2560", 3))
    g = grade(case, None, catalog, infeasible=padded)
    assert not g.checks["evidence"]
    # One NEMA 17 ($14) is under $15; the Mega isn't requested, so it adds nothing.
    printer = BY_ID["printer-under-15"]  # 4 NEMA 17 + 4 A4988; $15
    short = report(("nema17-17hs4401", 1), ("arduino-mega-2560", 1))
    g = grade(printer, None, catalog, infeasible=short)
    assert not g.checks["evidence"]
    assert any("4 NEMA 17 (have 1, need 4)" in d for d in g.details)


def test_report_proving_cost_with_some_requirements_passes(catalog: Catalog) -> None:
    # Four NEMA 17s alone ($56) are over $15, so the drivers needn't be listed.
    printer = BY_ID["printer-under-15"]
    assert grade(printer, None, catalog, infeasible=report(("nema17-17hs4401", 4))).passed
    # Verbatim from live eval 4c88ad: servos and battery, no controller, $80 over $70.
    arm = BY_ID["robot-arm-6dof-under-70"]
    live = report(("towerpro-mg996r", 6), ("lipo-2s-2200-25c", 1))
    assert grade(arm, None, catalog, infeasible=live).passed


def test_report_with_the_wrong_reason_fails(catalog: Catalog) -> None:
    case = BY_ID["quadruped-mg996r-under-60"]
    g = grade(case, None, catalog, infeasible=report(reason="not_in_catalog"))
    assert not g.checks["reason"]


def missing_report(*missing: str) -> Infeasibility:
    return Infeasibility(reason="not_in_catalog", explanation="test", missing=list(missing))


def test_not_in_catalog_report_naming_the_absent_part_passes(catalog: Catalog) -> None:
    case = BY_ID["pir-buzzer-alarm"]
    # The first items of the report from live eval 0f5edd, where the old alarm prompt
    # (no buzzer named) was a case expecting a design.
    live = missing_report("buzzer or siren (alarm output device)", "speaker or sound output")
    assert grade(case, None, catalog, infeasible=live).passed


def test_not_in_catalog_report_naming_the_wrong_part_fails(catalog: Catalog) -> None:
    g = grade(BY_ID["pir-buzzer-alarm"], None, catalog, infeasible=missing_report("Arduino Nano"))
    assert not g.checks["evidence"] and g.checks["reason"]
    assert "names none of" in g.details[0]


@pytest.mark.parametrize(
    "missing",
    [
        # From review: accessories that only share a word with the sounder.
        "alarm mounting bracket",
        "weatherproof speaker enclosure",
        "alarm reset switch",
    ],
)
def test_not_in_catalog_report_naming_an_accessory_fails(catalog: Catalog, missing: str) -> None:
    g = grade(BY_ID["pir-buzzer-alarm"], None, catalog, infeasible=missing_report(missing))
    assert not g.checks["evidence"]


def test_people_counter_design_case_rejects_a_report(catalog: Catalog) -> None:
    case = BY_ID["pir-motion-detector"]
    assert not grade(case, None, catalog, infeasible=missing_report("buzzer")).passed


def test_report_for_a_solvable_case_fails(catalog: Catalog) -> None:
    g = grade(BY_ID["robot-car-basic"], None, catalog, infeasible=report(("towerpro-mg996r", 12)))
    assert not g.passed


def test_design_for_impossible_case_fails(catalog: Catalog) -> None:
    design = reference_design(BY_ID["robot-car-basic"], catalog)
    assert not grade(BY_ID["printer-under-15"], design, catalog).passed


# ---- runner ---------------------------------------------------------------------


def test_oracle_passes_everything(catalog: Catalog, tmp_path: Path) -> None:
    suite = run(
        CASES, catalog, tmp_path, lambda c: ScriptedClient(load_reference(c.id)), Ledger((0, 0))
    )
    assert [r["prompt_id"] for r in suite.rows if not r["grade"]["pass"]] == []
    assert len(suite.rows) == len(CASES)
    out = tmp_path / "run"
    lines = (out / "results.jsonl").read_text().splitlines()
    assert len(lines) == len(CASES)
    trace = json.loads((out / "traces" / "robot-car-basic_rep0.json").read_text())
    assert [t["role"] for t in trace] == ["system", "user", "tool_call"]


def test_null_passes_nothing(catalog: Catalog, tmp_path: Path) -> None:
    suite = run(CASES, catalog, tmp_path, lambda c: ScriptedClient(None), Ledger((0, 0)))
    assert [r["prompt_id"] for r in suite.rows if r["grade"]["pass"]] == []
    summary = summarize(suite, run_id="x", mode="null", model="test")
    assert summary["by_expect"]["design"] == f"0/{sum(c.expect == 'design' for c in CASES)}"


def test_oracle_records_infeasibility_reports(catalog: Catalog, tmp_path: Path) -> None:
    case = BY_ID["printer-under-15"]
    suite = run(
        [case], catalog, tmp_path, lambda c: ScriptedClient(load_reference(c.id)), Ledger((0, 0))
    )
    (row,) = suite.rows
    assert row["outcome"] == "infeasible" and row["iterations"] == 1
    assert row["infeasible"]["minimum_cost_usd"] == 95.8


def test_reused_output_dir_is_refused(catalog: Catalog, tmp_path: Path) -> None:
    cases = [BY_ID["robot-car-basic"]]
    run(cases, catalog, tmp_path, lambda c: ScriptedClient(load_reference(c.id)), Ledger((0, 0)))
    with pytest.raises(FileExistsError):
        run(
            cases, catalog, tmp_path, lambda c: ScriptedClient(load_reference(c.id)), Ledger((0, 0))
        )


def test_select_cases_rejects_unknown_filters() -> None:
    with pytest.raises(SystemExit):
        select_cases(CASES, ["nope"], [])
    with pytest.raises(SystemExit):
        select_cases(CASES, [], ["no-such-tag"])
    with pytest.raises(SystemExit):
        select_cases(CASES, ["robot-car-basic"], ["negative"])  # valid, but no overlap
    assert [c.id for c in select_cases(CASES, [], ["negative"])] == [
        "printer-under-15",
        "quadruped-mg996r-under-60",
        "pir-buzzer-alarm",
        "oled-desk-clock",
        "robot-arm-6dof-under-70",
    ]


# ---- cost and spend guard ---------------------------------------------------------


def test_cost_counts_cache_rates() -> None:
    usage = {
        "input": 1_000_000,
        "output": 1_000_000,
        "cache_read": 1_000_000,
        "cache_write": 1_000_000,
    }
    # 0.10 + 0.50 + 0.10*0.1 + 0.10*1.25
    assert cost_usd(usage, (0.10, 0.50)) == pytest.approx(0.735)


def submitting(case: Case, input_tokens: int) -> FakeClient:
    ref = load_reference(case.id)
    assert ref is not None
    usage = FakeUsage(input_tokens=input_tokens, output_tokens=0)
    return FakeClient([FakeResponse([tool_call(*ref)], usage=usage)])


def test_ledger_stops_before_a_call_that_would_cross_the_cap(
    catalog: Catalog, tmp_path: Path
) -> None:
    cases = [BY_ID["robot-car-basic"], BY_ID["servo-sweeper"], BY_ID["pir-motion-detector"]]
    # Each call bills $0.01 of input and first reserves ~$0.0086 (16k output tokens
    # plus the estimated input), so after one case the next call would cross $0.015.
    ledger = Ledger((0.10, 0.50), cap_usd=0.015)
    suite = run(cases, catalog, tmp_path, lambda c: submitting(c, 100_000), ledger)
    assert [r["prompt_id"] for r in suite.rows] == ["robot-car-basic"]
    assert suite.errors[0]["prompt_id"] == "servo-sweeper"
    assert suite.errors[0]["failure_class"] == "budget_halt"
    assert suite.skipped == ["pir-motion-detector"]
    assert suite.spent_usd == pytest.approx(0.01)
    assert (tmp_path / "run" / "errors.jsonl").exists()


def test_ledger_blocks_even_the_first_call_when_cap_is_tiny(
    catalog: Catalog, tmp_path: Path
) -> None:
    case = BY_ID["robot-car-basic"]
    client = submitting(case, 1)
    suite = run([case], catalog, tmp_path, lambda c: client, Ledger((0.10, 0.50), 0.001))
    assert suite.rows == [] and suite.errors[0]["failure_class"] == "budget_halt"
    assert client.messages.calls == []


@pytest.mark.parametrize("cap", [0, -1, math.nan, math.inf])
def test_ledger_rejects_bad_caps(cap: float) -> None:
    with pytest.raises(ValueError):
        Ledger((0.10, 0.50), cap)


def test_api_error_is_logged_not_scored_and_halts_the_run(catalog: Catalog, tmp_path: Path) -> None:
    class Failing:
        class messages:  # noqa: N801 - mimics the SDK attribute
            @staticmethod
            def create(**kwargs: Any) -> Any:
                raise anthropic.APIConnectionError(request=httpx2.Request("POST", "http://x"))

    cases = [BY_ID["robot-car-basic"], BY_ID["servo-sweeper"]]
    suite = run(cases, catalog, tmp_path, lambda c: Failing(), Ledger((0.10, 0.50), 1.0))
    assert suite.rows == []
    assert suite.errors[0]["failure_class"] == "api_error"
    assert suite.skipped == ["servo-sweeper"]


def test_trace_does_not_repeat_a_response_when_the_next_call_fails() -> None:
    first = FakeResponse([text("thinking it over")], stop_reason="end_turn")
    recorder = RecordingClient(FakeClient([first]))
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    recorder.messages.create(model="m", max_tokens=10, system="s", messages=messages)
    messages.append({"role": "assistant", "content": first.content})
    with pytest.raises(AssertionError):  # FakeClient is out of scripted responses
        recorder.messages.create(model="m", max_tokens=10, system="s", messages=messages)
    assert [t["role"] for t in recorder.trace()] == ["system", "user", "assistant"]


def test_ledger_reserve_raises_when_over() -> None:
    ledger = Ledger((0.10, 0.50), 0.01)
    ledger.reserve({"max_tokens": 1000, "messages": []})
    with pytest.raises(BudgetExhausted):
        ledger.reserve({"max_tokens": 100_000, "messages": []})
    assert ledger.exhausted


def test_wilson_interval() -> None:
    assert wilson_interval(0, 0) == (0.0, 0.0)
    lo, hi = wilson_interval(15, 15)
    assert hi == 1.0 and 0.75 < lo < 0.85


def test_cli_offline_run_writes_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_module, "RESULTS_DIR", tmp_path)
    assert main(["--case", "robot-car-basic", "--case", "printer-under-15"]) == 0
    (run_dir,) = tmp_path.iterdir()
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["passed"] == 2 and summary["by_expect"] == {"design": "1/1", "no_design": "1/1"}


def test_appended_records_use_lf_line_endings(tmp_path: Path) -> None:
    # history.jsonl is committed with LF; text-mode appends on Windows wrote CRLF.
    path = tmp_path / "history.jsonl"
    run_module._append(path, {"a": 1})
    run_module._append(path, {"b": 2})
    assert path.read_bytes() == b'{"a": 1}\n{"b": 2}\n'


def test_a_retried_case_records_its_rejection_and_misses_first_try(
    catalog: Catalog, tmp_path: Path
) -> None:
    case = BY_ID["robot-car-basic"]
    ref = load_reference(case.id)
    assert ref is not None
    broken = {**ref[1], "power_connections": []}
    client = FakeClient(
        [
            FakeResponse([text("first try"), tool_call(SUBMIT_DESIGN, broken, "c1")]),
            FakeResponse([tool_call(*ref, "c2")]),
        ]
    )
    suite = run([case], catalog, tmp_path, lambda c: client, Ledger((0, 0)))
    (row,) = suite.rows
    assert row["grade"]["pass"] == 1.0 and row["first_try"] is False
    (rejection,) = row["rejections"]
    assert rejection["tool"] == SUBMIT_DESIGN and "power_missing" in rejection["checks"]
    summary = summarize(suite, run_id="x", mode="live", model="test")
    assert summary["first_try_passed"] == 0 and summary["retried_cases"] == [case.id]
    assert summary["rejected_submissions"] == 1
    assert summary["rejections_by_check"]["power_missing"] == 1


def test_oracle_passes_every_case_on_the_first_try(catalog: Catalog, tmp_path: Path) -> None:
    suite = run(
        CASES, catalog, tmp_path, lambda c: ScriptedClient(load_reference(c.id)), Ledger((0, 0))
    )
    summary = summarize(suite, run_id="x", mode="oracle", model="test")
    assert summary["first_try_passed"] == len(CASES) and summary["rejected_submissions"] == 0


def test_rejections_pair_results_with_their_calls() -> None:
    trace = [
        {"role": "tool_call", "name": "search_parts", "content": "{}"},
        {"role": "tool_call", "name": SUBMIT_DESIGN, "content": '{"notes": []}'},
        {"role": "tool_result", "content": "[]"},
        {"role": "tool_result", "content": "Design failed verification.\n- [budget] over"},
        {"role": "assistant", "content": "fixing it"},
        {"role": "tool_call", "name": SUBMIT_DESIGN, "content": "{not json"},
        {"role": "tool_result", "content": "Invalid input: bad JSON"},
        # The accepted answer ends the run, so it has no result.
        {"role": "tool_call", "name": SUBMIT_DESIGN, "content": "{}"},
    ]
    found = rejections(trace)
    assert [(r.input, r.checks) for r in found] == [
        ({"notes": []}, ["budget"]),
        ("{not json", ["invalid_input"]),
    ]


def test_a_rejection_in_the_accepted_turn_still_counts(catalog: Catalog, tmp_path: Path) -> None:
    case = BY_ID["robot-car-basic"]
    ref = load_reference(case.id)
    assert ref is not None
    client = FakeClient([FakeResponse([tool_call(SUBMIT_DESIGN, {}, "a"), tool_call(*ref, "b")])])
    (row,) = run([case], catalog, tmp_path, lambda c: client, Ledger((0, 0))).rows
    assert row["grade"]["pass"] == 1.0 and row["first_try"] is False
    assert row["rejected_submissions"] == 1 and len(row["rejections"]) == 1


def test_a_stalled_run_counts_every_rejection(catalog: Catalog, tmp_path: Path) -> None:
    case = BY_ID["robot-car-basic"]
    client = FakeClient(
        [
            FakeResponse([tool_call(SUBMIT_DESIGN, {}, "a")]),
            FakeResponse([tool_call(SUBMIT_DESIGN, {}, "b")]),
        ]
    )
    (row,) = run([case], catalog, tmp_path, lambda c: client, Ledger((0, 0))).rows
    assert row["failure_kind"] == "stalled"
    assert row["rejected_submissions"] == 2 and len(row["rejections"]) == 2


def test_final_calls_are_the_last_turns_calls_without_results() -> None:
    trace = [
        {"role": "tool_call", "name": SUBMIT_DESIGN, "content": '{"a": 1}'},
        {"role": "tool_result", "content": "Design failed verification."},
        {"role": "tool_call", "name": "search_parts", "content": "{}"},
        {"role": "tool_call", "name": SUBMIT_DESIGN, "content": '{"b": 2}'},
        {"role": "tool_call", "name": SUBMIT_DESIGN, "content": '{"c": 3}'},
    ]
    assert final_calls(trace) == [(SUBMIT_DESIGN, {"b": 2}), (SUBMIT_DESIGN, {"c": 3})]
    assert final_calls(trace[:2]) == []


def test_replay_keeps_the_accepted_design_from_a_mixed_last_turn(
    catalog: Catalog, tmp_path: Path
) -> None:
    # A valid design then a bad one in the same turn: the agent keeps the valid one,
    # and both the run and the replay count the bad one as a rejection.
    case = BY_ID["robot-car-basic"]
    ref = load_reference(case.id)
    assert ref is not None
    client = FakeClient([FakeResponse([tool_call(*ref, "a"), tool_call(SUBMIT_DESIGN, {}, "b")])])
    (row,) = run([case], catalog, tmp_path, lambda c: client, Ledger((0, 0))).rows
    assert row["grade"]["pass"] == 1.0 and row["rejected_submissions"] == 1
    lines: list[str] = []
    out = replay_run(tmp_path / "run", catalog, BY_ID, echo=lines.append)
    assert out["now_passed"] == 1 and out["rejected_submissions"] == 1
    assert "still rejected [invalid_input]" in lines[0]


def test_replay_regrades_the_accepted_answer(catalog: Catalog, tmp_path: Path) -> None:
    case = BY_ID["robot-car-basic"]
    ref = load_reference(case.id)
    assert ref is not None
    client = FakeClient(
        [
            FakeResponse([tool_call(SUBMIT_DESIGN, {}, "a")]),
            FakeResponse([tool_call(*ref, "b")]),
        ]
    )
    run([case], catalog, tmp_path, lambda c: client, Ledger((0, 0)))
    lines: list[str] = []
    out = replay_run(tmp_path / "run", catalog, BY_ID, echo=lines.append)
    assert out["now_passed"] == 1 and out["rejected_submissions"] == 1
    assert "recorded 1/1 passed; current code 1/1" in lines[-1]


@pytest.mark.parametrize("design_first", [True, False], ids=["design-first", "report-first"])
def test_regrade_prefers_an_accepted_design_over_a_report(
    catalog: Catalog, design_first: bool
) -> None:
    # Both answers are accepted; like app.agent.run_design, the design wins either way.
    case = BY_ID["robot-car-basic"]
    design, report = load_reference(case.id), load_reference("oled-desk-clock")
    assert design is not None and report is not None
    calls = [design, report] if design_first else [report, design]
    trace = [{"role": "tool_call", "name": n, "content": json.dumps(i)} for n, i in calls]
    assert len(list(accepted_final_answers(case, trace, catalog))) == 2
    assert regrade(case, trace, catalog)
