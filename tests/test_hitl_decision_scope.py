"""Decision scope persists independently of HITL authority."""

import pytest

from core.hitl import HitlRuntime, HitlValidationError
from core.hitl_raise_idea import _parser as raise_parser, _payload as raise_payload
from core.hitl_report_idea import _parser as report_parser, _payload as report_payload


def test_decision_scope_survives_reporting_and_escalation(tmp_path):
    runtime = HitlRuntime(
        tmp_path, "experiment_runner", channel=object(), manager=object(), hitl_mode="auto"
    )
    runtime._tool_context.update(
        hitl_stage="execution", allowed_worker_commands={"hitl-report-idea"}
    )
    evidence = runtime.log_reported_payload(
        {
            "idea_type": "evidence",
            "idea_category": "other",
            "context": "Pilot results",
            "evidence": "The initial baseline failed.",
        }
    )
    args = [
        "decision",
        "--category",
        "method_choice",
        "--context",
        "Pilot results",
        "--premise",
        evidence["idea_id"],
        "--decision-needed",
        "Which baseline?",
        "--option",
        "Use a matched baseline.",
    ]
    old = runtime.log_reported_payload(
        report_payload(report_parser().parse_args([*args, "--decision", "O1"]))
    )
    assert "scope" not in old

    scoped_args = [*args, "--scope", "medium", "--depends-on-decision", old["idea_id"]]
    reported = runtime.log_reported_payload(
        report_payload(report_parser().parse_args([*scoped_args, "--decision", "O1"]))
    )
    assert (reported["level"], reported["scope"]) == ("C", "medium")
    assert reported["depends_on_decisions"] == [old["idea_id"]]

    raised_payload = raise_payload(
        raise_parser().parse_args([*scoped_args, "--reason-for-escalation", "Revise plan"])
    )
    raised = runtime._record_from_tool_payload(raised_payload, raised=True)
    resolved = runtime._raised_resolution_record(
        raised_idea=raised,
        review={
            "level": "B",
            "actor": "manager",
            "decision": "O1",
            "manager_feedback": "Run the matched baseline.",
        },
        provenance=None,
        decision_options=reported["options"],
    )
    stored = runtime.log.append(resolved)
    assert (stored["level"], stored["scope"]) == ("B", "medium")
    assert stored["depends_on_decisions"] == [old["idea_id"]]

    with pytest.raises(HitlValidationError, match="prior decisions or proposals"):
        runtime._record_from_tool_payload(
            {**raised_payload, "depends_on_decisions": [evidence["idea_id"]]},
            raised=True,
        )
