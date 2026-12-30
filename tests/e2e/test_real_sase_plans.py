"""End-to-end proofs for #agent recipes and plan tale/epic delivery."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def _run_plans_case(
    world: Path,
    *,
    bob_bin: Path,
    runtime: dict[str, Path],
    scenario: str,
) -> dict[str, Any]:
    proc = run_real_sase_case(
        world,
        bob_bin=bob_bin,
        runtime=runtime,
        mode="plans",
        extra_env={"E2E_PLANS_SCENARIO": scenario},
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_real_plan_tale_delivery_requires_return_close_and_settled(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="tale_delivery",
    )
    assert report["gate_kind"] == "plan"
    assert report["gate_note"]["state"] == "needs_you"
    assert report["gate_note"]["reason"] == "plan approval"
    assert report["gate_note"]["gate_id"]
    assert report["gate_note"]["ended_at"] is None
    assert report["settle_selected"] == ["approve"]
    assert report["spawned_agents"] == [f"{report['bead_id']}--code"]
    assert report["queued_after_answer"]["state"] == "queued"
    assert not report["queued_after_answer"]["reason"]
    assert report["queued_after_answer"]["gate_id"] is None
    assert report["queued_coder_note"]["state"] == "queued"
    assert not report["queued_coder_note"]["reason"]
    assert report["queued_coder_note"]["ended_at"] is None
    assert report["running_note"]["state"] == "running"
    assert report["running_note"]["ended_at"] is None
    assert report["after_return_note"]["state"] == "running"
    assert report["unsealed_note"]["state"] != "review"
    assert report["review_note"]["state"] == "review"
    assert report["review_note"]["ended_at"] is not None
    assert report["review_note"]["host_outcome"] == "completed"
    assert report["review_note"]["mode"] == "plan"
    assert report["review_note"]["size"] == "large"
    assert report["review_note"]["outcome"] == "done"
    assert report["review_note"]["evidence"] == ["1234567"]
    assert report["ledger_state"] == "review"
    assert not any(report["trips"].values())


def test_real_plan_rejection_maps_to_failed(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="plan_rejected",
    )
    assert report["pending_note"]["state"] == "needs_you"
    assert report["pending_note"]["reason"] == "plan approval"
    assert report["pending_note"]["gate_id"]
    assert report["pending_note"]["ended_at"] is None
    assert report["failed_note"]["state"] == "failed"
    assert report["failed_note"]["reason"] == "plan rejected"
    assert report["failed_note"]["ended_at"] is not None
    assert report["failed_note"]["host_outcome"] == "failed"
    assert report["failure_notifications"] == 1
    assert not any(report["trips"].values())


def test_real_plan_epic_progress_gates_and_opt_in_parent_closure(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="epic_delivery",
    )
    assert len(report["phase_ids"]) == 2
    assert report["epic_gate_note"]["state"] == "needs_you"
    assert report["epic_gate_note"]["reason"] == "plan approval"
    assert report["epic_gate_note"]["gate_id"]
    assert report["epic_answer_note"]["state"] == "queued"
    assert report["epic_answer_note"]["gate_id"] is None
    assert report["child_sync_note"]["state"] == "queued"
    assert report["child_sync_note"]["progress"] == "Epic · 0/2"
    assert report["monitor_turn"]["latest_turn"].endswith("--monitor")
    assert report["monitor_turn"]["outcome"] == "monitored"
    assert report["monitor_wait_note"]["state"] == "queued"
    assert report["monitor_wait_note"]["progress"] == "Epic · 0/2"
    assert report["monitor_completed_note"]["state"] == "queued"
    assert report["monitor_completed_note"]["progress"] == "Epic · 0/2"
    assert report["progress_0"]["state"] == "running"
    assert report["progress_0"]["progress"] == "Epic · 0/2"
    assert report["phase_gate_note"]["state"] == "needs_you"
    assert report["phase_gate_note"]["reason"] == "waiting"
    assert report["phase_gate_note"]["progress"] == "Epic · 0/2"
    assert report["phase_gate_note"]["gate_id"]
    assert report["phase_gate_inconclusive_note"]["state"] == "needs_you"
    assert (
        report["phase_gate_inconclusive_note"]["gate_id"]
        == report["phase_gate_note"]["gate_id"]
    )
    assert (
        report["phase_gate_inconclusive_note"]["observed_at"]
        == report["phase_gate_note"]["observed_at"]
    )
    assert report["phase_gate_answered_note"]["state"] == "queued"
    assert report["phase_gate_answered_note"]["gate_id"] is None
    assert report["progress_1"]["state"] == "running"
    assert report["progress_1"]["progress"] == "Epic · 1/2"
    assert report["progress_2"]["state"] == "running"
    assert report["progress_2"]["progress"] == "Epic · 2/2"
    assert report["land_gate_note"]["state"] == "needs_you"
    assert report["land_gate_note"]["reason"] == "waiting"
    assert report["land_gate_note"]["progress"] == "Epic · 2/2"
    assert report["land_gate_note"]["gate_id"]
    assert report["parent_close_reason"] == "delegated work landed"
    assert report["before_land_settled"]["state"] == "running"
    assert report["before_land_settled"]["progress"] == "Epic · 2/2"
    assert report["before_land_settled"]["gate_id"] is None
    assert report["review_note"]["state"] == "review"
    assert report["review_note"]["ended_at"] is not None
    assert report["review_note"]["host_outcome"] == "completed"
    assert report["review_note"]["progress"] == "Epic · 2/2"
    assert report["review_note"]["evidence"] == ["def5678"]
    assert report["ledger_state"] == "review"
    assert not any(report["trips"].values())


def test_real_plan_suppressed_creator_and_feedback_replan(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="suppressed_and_feedback_replan",
    )
    assert report["gate1_note"]["state"] == "needs_you"
    assert report["gate1_note"]["gate_id"]
    assert report["suppressed_note1"]["state"] == "queued"
    assert not report["suppressed_note1"]["reason"]
    assert report["suppressed_note1"]["gate_id"] is None
    assert (
        report["suppressed_note2"]["observed_at"]
        == report["suppressed_note1"]["observed_at"]
    )
    assert report["gate2_note"]["state"] == "needs_you"
    assert report["gate2_note"]["gate_id"] != report["gate1_note"]["gate_id"]
    assert report["queued_after_feedback"]["state"] == "queued"
    assert report["queued_after_feedback"]["gate_id"] is None
    assert report["replanner_running_note"]["state"] == "running"
    assert report["gate3_note"]["state"] == "needs_you"
    assert report["gate3_note"]["gate_id"] != report["gate2_note"]["gate_id"]
    assert report["queued_after_approve"]["state"] == "queued"
    assert report["coder_running_note"]["state"] == "running"
    assert report["review_note"]["state"] == "review"
    assert report["review_note"]["ended_at"] is not None
    assert report["review_note"]["host_outcome"] == "completed"
    assert report["ledger_state"] == "review"
    assert not any(report["trips"].values())


def test_real_plan_child_graph_after_running_transitions_to_queued(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="graph_after_running",
    )
    assert report["running_note"]["state"] == "running"
    assert report["queued_graph_note"]["state"] == "queued"
    assert report["queued_graph_note"]["progress"] == "Epic · 0/2"
    assert not report["queued_graph_note"]["reason"]
    assert report["phase_running_note"]["state"] == "running"
    assert report["phase_running_note"]["progress"] == "Epic · 0/2"
    assert not any(report["trips"].values())


def test_real_plan_failed_monitor_without_worker_maps_to_failed(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="failed_monitor_without_worker",
    )
    assert report["failed_note"]["state"] == "failed"
    assert report["failed_note"]["reason"] == "run failed"
    assert report["failed_note"]["progress"] == "Epic · 0/2"
    assert report["failed_note"]["ended_at"] is not None
    assert report["failed_note"]["host_outcome"] == "failed"
    assert report["failure_notifications"] == 1
    assert not any(report["trips"].values())


@pytest.mark.parametrize(
    ("scenario", "expected_reason", "expected_parent_status"),
    [
        ("non_opted_in_control", None, "open"),
        ("withheld_parent_return", "ended without a return", "in_progress"),
        ("canceled_epic", "epic canceled", "in_progress"),
        ("land_finalizer_failed", "finalizer failed", "closed"),
    ],
)
def test_real_plan_delegated_closure_controls_and_failures(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
    scenario: str,
    expected_reason: str | None,
    expected_parent_status: str,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario=scenario,
    )
    if expected_reason is None:
        assert report["close_on_delegated_child"] is False
        assert report["bug_status_after"] == expected_parent_status
        assert report["epic_status_after"] == "closed"
        assert report["epic_resolution_after"] == "done"
        return

    if scenario == "withheld_parent_return":
        assert report["withholding_note_found"] is True
    assert report["parent_status_after"] == expected_parent_status
    assert report["failed_note"]["state"] == "failed"
    assert report["failed_note"]["reason"] == expected_reason
    assert report["failure_notifications"] == 1
    assert not any(report["trips"].values())


def test_real_plan_approved_plans_surface_on_bead_and_linked_rows(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="approved_plans_proof",
    )
    task_a_id = report["task_a_id"]
    epic_id = report["epic_id"]
    tale_ref = report["tale_launch"][1]
    epic_ref = report["epic_launch"][1]
    proposal_title = report["proposal_title"]
    proposal_stem = report["proposal_stem"]

    assert report["proposal_launches"] == []
    assert report["tale_worker_rc"] == 0
    assert report["epic_worker_rc"] == 0

    assert "APPROVED PLANS (1)" in report["tale_read_text"]
    assert f"→ {report['tale_read_command']}" in report["tale_read_text"]
    assert [p["ref"] for p in report["tale_approved_plans"]] == [tale_ref]
    assert report["tale_approved_plans"][0]["title"] == "Copy a task as a capture draft"
    assert report["tale_approved_plans"][0]["epic_id"] is None
    assert f"bead:{task_a_id} · approved {tale_ref}" in report["bead_b"]["linked_tasks"]
    assert proposal_title not in report["tale_read_text"]
    assert proposal_stem not in report["tale_read_text"]
    assert proposal_title not in report["bead_b"]["linked_tasks"]
    assert proposal_stem not in report["bead_b"]["linked_tasks"]

    assert "APPROVED PLANS (2)" in report["epic_read_text"]
    assert f"epic {epic_id} [" in report["epic_read_text"]
    assert f"→ {report['epic_read_command']}" in report["epic_read_text"]
    assert {p["ref"] for p in report["epic_approved_plans"]} == {tale_ref, epic_ref}
    epic_entry = next(p for p in report["epic_approved_plans"] if p["ref"] == epic_ref)
    assert epic_entry["title"] == "Follow-up epic for capture draft"
    assert epic_entry["epic_id"] == epic_id
    expected_both = ", ".join(sorted((tale_ref, epic_ref)))
    assert (
        f"bead:{task_a_id} · approved {expected_both}"
        in report["bead_c"]["linked_tasks"]
    )
    assert proposal_title not in report["epic_read_text"]
    assert proposal_stem not in report["epic_read_text"]
    assert proposal_title not in report["bead_c"]["linked_tasks"]
    assert proposal_stem not in report["bead_c"]["linked_tasks"]
    assert not any(report["trips"].values())


def test_real_research_reasons_tale_epic_and_second_checkout(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="research_plan_and_bead_proof",
    )
    tale_ref = report["tale_report_ref"]
    epic_ref = report["epic_report_ref"]
    tale_title = report["tale_report_title"]
    epic_title = report["epic_report_title"]

    # Case 1: direct link before approval, single plan-owned entry after tale approval.
    assert report["before_research"] == [
        {
            "ref": tale_ref,
            "why": report["direct_why"],
            "title": tale_title,
            "plan": None,
        }
    ]
    assert report["unapproved_research"] == report["before_research"]
    assert report["unapproved_why"] not in report["unapproved_text"]
    assert report["after_tale_research"] == [
        {
            "ref": tale_ref,
            "why": report["tale_why"],
            "title": tale_title,
            "plan": report["tale_plan_ref"],
        }
    ]
    assert "RESEARCH (1)" in report["after_tale_text"]
    assert report["direct_why"] not in report["after_tale_text"]
    assert "LINKS (" not in report["after_tale_text"]

    # Case 2: epic and phase show epic plan's research without (legend plan).
    expected_epic = [
        {
            "ref": epic_ref,
            "why": report["epic_why"],
            "title": epic_title,
            "plan": report["epic_plan_ref"],
        }
    ]
    assert report["epic_research"] == expected_epic
    assert report["phase_research"] == expected_epic
    assert "(legend plan)" not in report["epic_text"]
    assert "(legend plan)" not in report["phase_text"]

    # Case 3: second checkout without the report shows ref and reason without fetching.
    assert sorted(report["second_task_research"], key=lambda r: r["ref"]) == sorted(
        [
            {
                "ref": tale_ref,
                "why": report["tale_why"],
                "title": None,
                "plan": report["tale_plan_ref"],
            },
            {
                "ref": epic_ref,
                "why": report["epic_why"],
                "title": None,
                "plan": report["epic_plan_ref"],
            },
        ],
        key=lambda r: r["ref"],
    )
    assert report["second_epic_research"] == [
        {
            "ref": epic_ref,
            "why": report["epic_why"],
            "title": None,
            "plan": report["epic_plan_ref"],
        }
    ]
    assert report["second_phase_research"] == report["second_epic_research"]
    assert tale_title not in report["second_task_text"]
    assert epic_title not in report["second_task_text"]
    assert epic_title not in report["second_epic_text"]
    assert epic_title not in report["second_phase_text"]
    assert report["second_fetched_research"] == []
    assert not any(report["trips"].values())


def test_real_research_redo_recovers_with_existing_research_link(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="research_redo_proof",
    )
    assert report["interrupted_write"] == [
        report["next_id"],
        f"bead:{report['prior_id']}",
        "derives-from",
        "derived",
    ]
    assert report["recovered_link_write"] == report["interrupted_write"]
    assert report["after_research"] == [
        {
            "ref": report["report_ref"],
            "why": report["report_why"],
            "title": report["report_title"],
            "plan": None,
        }
    ]
    assert "RESEARCH (1)" in report["after_text"]
    assert f"bead:{report['prior_id']}" in report["after_text"]
    assert not any(report["trips"].values())


def test_real_research_private_report_refused_in_public_stores(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="research_private_refusal_proof",
    )
    marker = report["marker"]
    assert report["propose_returncode"] != 0
    assert "research-private" in report["propose_stderr"]
    assert marker not in report["propose_stdout"]
    assert marker not in report["propose_stderr"]
    assert report["link_returncode"] != 0
    assert "private" in report["link_stderr"]
    assert "public" in report["link_stderr"]
    assert marker not in report["link_stdout"]
    assert marker not in report["link_stderr"]
    assert report["plans_hits"] == []
    assert report["beads_hits"] == []
    assert report["bead_research"] is None
    assert not any(report["trips"].values())


def test_real_research_plan_macro_entry_validates_cleanly(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_plans_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="research_plan_macro_proof",
    )
    provider_checkout = os.environ.get("SASE_RESEARCH_ARTIFACTS_PATH", "").strip()
    if provider_checkout:
        assert Path(report["research_provider_file"]).is_relative_to(
            Path(provider_checkout).resolve()
        )
    assert report["tale_payload"]["ok"] is True
    assert report["tale_payload"]["diagnostics"] == []
    assert report["epic_payload"]["ok"] is True
    assert report["epic_payload"]["diagnostics"] == []
    assert report["tale_entries"] == [[report["report_ref"], report["why"]]]
    assert report["epic_entries"] == [[report["report_ref"], report["why"]]]
    assert not any(report["trips"].values())
