"""Source-backed proofs of the authority handoff runbook."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e

INTERRUPT_EXIT = 99


def _run(
    world: Path,
    *,
    bob_bin: Path,
    runtime: dict[str, Path],
    scenario: str,
    timeout: int = 240,
) -> Any:
    return run_real_sase_case(
        world,
        bob_bin=bob_bin,
        runtime=runtime,
        mode="authority",
        extra_env={"E2E_AUTHORITY_SCENARIO": scenario},
        timeout=timeout,
    )


def _report(
    world: Path,
    *,
    bob_bin: Path,
    runtime: dict[str, Path],
    scenario: str,
    timeout: int = 240,
) -> dict[str, Any]:
    proc = _run(
        world,
        bob_bin=bob_bin,
        runtime=runtime,
        scenario=scenario,
        timeout=timeout,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def _interrupt_report(world: Path) -> dict[str, Any]:
    path = world / "interrupt.json"
    assert path.is_file(), "the apply interrupt was not observed"
    return json.loads(path.read_text(encoding="utf-8"))


def test_pending_gate_busy_then_apply_is_durable_after_reopen(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="answer_apply",
    )
    pending = report["apply_pending"]
    assert pending["status"] == "busy"
    assert pending["authority"] == "gate"
    assert pending["pending_gates"] == 1
    assert pending["_exit"] == 0
    assert report["apply"]["status"] == "ok"
    assert report["apply"]["authority"] == "approved"
    assert report["apply_again"]["status"] == "ok"
    assert report["apply_again"]["authority"] == "approved"
    assert report["check_drained"]["pending_gates"] == 0
    assert report["check_drained"]["unsubmitted"] == 0
    assert len(report["submit_attempts"]) == 1
    assert report["flag_enable"]["scheduler_status"] == "skipped_not_running"
    assert report["flag_enable"]["proof"]["scheduler_running"] is False

    reopened = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="reopen_approved",
    )
    assert reopened["authority"] == "approved"
    assert reopened["gate_replay"]["payload"]["status"] == "refused"
    assert reopened["submit_attempts"] == report["submit_attempts"]


def test_approved_path_grants_once_and_admission_submits_each_request_once(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="grant_admission",
        timeout=300,
    )
    assert report["pending_gates"] == []
    grants = report["owned_grants"]
    second = report["second_request"]
    # One fresh owned grant for the second request; the gate-launched first
    # request keeps its own replayed grant row, so the total is two.
    matching = [
        row
        for row in grants
        if row.get("request_id") == second["request_id"]
        and row.get("bead_id") == second["bead_id"]
    ]
    assert len(matching) == 1, f"expected one owned grant, got {grants}"
    grant = matching[0]
    assert grant["via"] == "bob-tag"
    assert grant["by"] == "bridge:bob_sase"
    assert grant["project"] == second["project"]
    assert grant["bead_id"] == second["bead_id"]
    assert grant["request_id"] == second["request_id"]
    assert grant["generation"] == second["generation"]
    day = report["daily_day"]
    cli_rows = [
        row for row in report["status"].get("daily_counts", []) if row.get("day") == day
    ]
    if cli_rows:
        assert cli_rows[0]["count"] == report["daily_count"]
    after_admit = report["reservation_after_admit"]
    assert after_admit is not None
    assert after_admit["state"] in {"submitted", "launched", "reserved"}
    reservation = report["reservation"]
    assert reservation is not None
    # Worker proof plus the replay passes consumed the launch. SASE core marks a
    # host-proven reservation ``launched`` (terminal: a proven launch can never
    # be released); ``released`` is only a human release of an unproven one.
    assert reservation["state"] == "launched"
    assert report["submits_by_bead"][report["first_request"]["bead_id"]] == 1
    assert report["submits_by_bead"][second["bead_id"]] == 1


def test_apply_interrupt_before_authority_write_retries_from_gate(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    crashed = _run(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="interrupt_before",
    )
    assert crashed.returncode == INTERRUPT_EXIT, crashed.stderr or crashed.stdout
    observed = _interrupt_report(world)
    assert observed["observed"] is True
    assert observed["when"] == "before"
    recovered = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="interrupt_before_continue",
    )
    assert recovered["surviving_authority"] == "gate"
    assert recovered["apply"]["authority"] == "approved"
    assert recovered["interrupt"]["observed"] is True
    assert recovered["second_request"]["grant_backed"] is True


def test_apply_interrupt_after_authority_write_keeps_approved(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    crashed = _run(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="interrupt_after",
    )
    assert crashed.returncode == INTERRUPT_EXIT, crashed.stderr or crashed.stdout
    observed = _interrupt_report(world)
    assert observed["observed"] is True
    assert observed["when"] == "after"
    recovered = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="interrupt_after_continue",
    )
    assert recovered["surviving_authority"] == "approved"
    assert recovered["apply"]["authority"] == "approved"
    assert recovered["second_request"]["grant_backed"] is True


def test_lost_acknowledgement_stays_reserved_without_a_second_submit(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="lost_ack",
    )
    assert report["reservation_after_loss"]["state"] == "reserved"
    assert report["reservation_after_loss"]["submit_phase"] == "submitting"
    second = report["second_request"]["bead_id"]
    matching = [row for row in report["submit_attempts"] if row["bead_id"] == second]
    assert len(matching) == 1
    after_proof = report["reservation_after_proof"]
    assert after_proof is not None
    assert after_proof["state"] in {"reserved", "submitted", "launched"}


def test_rollback_revokes_unsubmitted_grant_and_preserves_consumed_launches(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="rollback",
        timeout=300,
    )
    revert = report["revert"]
    assert revert["status"] == "ok"
    assert revert["authority"] == "gate"
    assert revert["_exit"] == 0
    assert revert["revoked"] >= 1
    assert revert["consumed"] >= 1
    assert report["tripped_tick"]["intake"] == "tripped"
    grant = report["outstanding_grant"]
    assert grant is None or grant.get("state") == "revoked"
    assert report["flag_disable"]["exit"] == 0


def test_unresolved_reservation_keeps_rollback_fenced(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="fenced_reservation",
    )
    assert report["revert"]["status"] == "busy"
    assert report["revert"]["rollback_active"] is True
    assert report["authority"] == "approved"
    assert report["rollback_meta"] == "active"
    assert report["reservation_after"]["state"] in {"reserved", "submitted"}
