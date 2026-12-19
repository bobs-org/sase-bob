"""End-to-end proofs for plan-mode (#agent_plan) tale and epic delivery."""

from __future__ import annotations

import json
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
    assert report["settle_selected"] == ["approve"]
    assert report["queued_after_answer"]["state"] == "queued"
    assert not report["queued_after_answer"]["reason"]
    assert report["running_note"]["state"] == "running"
    assert report["after_return_note"]["state"] == "running"
    assert report["unsealed_note"]["state"] != "review"
    assert report["review_note"]["state"] == "review"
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
    assert report["failed_note"]["state"] == "failed"
    assert report["failed_note"]["reason"] == "plan rejected"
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
    assert report["epic_answer_note"]["state"] == "queued"
    assert report["child_sync_note"]["state"] == "queued"
    assert report["child_sync_note"]["progress"] == "Epic · 0/2"
    assert report["monitor_turn"]["latest_turn"].endswith("--monitor")
    assert report["monitor_wait_note"]["state"] == "queued"
    assert report["monitor_wait_note"]["progress"] == "Epic · 0/2"
    assert report["progress_0"]["state"] == "running"
    assert report["progress_0"]["progress"] == "Epic · 0/2"
    assert report["phase_gate_note"]["state"] == "needs_you"
    assert report["phase_gate_note"]["reason"] == "waiting"
    assert report["phase_gate_note"]["progress"] == "Epic · 0/2"
    assert report["progress_1"]["state"] == "running"
    assert report["progress_1"]["progress"] == "Epic · 1/2"
    assert report["progress_2"]["state"] == "running"
    assert report["progress_2"]["progress"] == "Epic · 2/2"
    assert report["land_gate_note"]["state"] == "needs_you"
    assert report["land_gate_note"]["reason"] == "waiting"
    assert report["land_gate_note"]["progress"] == "Epic · 2/2"
    assert report["parent_close_reason"] == "delegated work landed"
    assert report["before_land_settled"]["state"] == "running"
    assert report["before_land_settled"]["progress"] == "Epic · 2/2"
    assert report["review_note"]["state"] == "review"
    assert report["review_note"]["progress"] == "Epic · 2/2"
    assert report["review_note"]["evidence"] == ["def5678"]
    assert report["ledger_state"] == "review"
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
