"""Existing task beads through debug Bob and source SASE's Git stores."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e
Scenario = Callable[[str], dict[str, Any]]


@pytest.fixture
def scenario(
    tmp_path: Path, bob_e2e_bin: Path, source_sase_runtime: dict[str, Path]
) -> Scenario:
    def run(name: str) -> dict[str, Any]:
        proc = run_real_sase_case(
            tmp_path / "world",
            bob_bin=bob_e2e_bin,
            runtime=source_sase_runtime,
            mode="works_on",
            extra_env={"E2E_WORKS_ON": name},
        )
        if name.startswith("crash_"):
            assert proc.returncode == 86, proc.stderr or proc.stdout
            return {}
        assert proc.returncode == 0, proc.stderr or proc.stdout
        return json.loads(proc.stdout)

    return run


@pytest.mark.parametrize("case", ["done", "epic", "partial", "declined", "keep"])
def test_delivery(scenario: Scenario, case: str) -> None:
    report = scenario(case)
    assert report["closed"] is (case in {"done", "epic"})
    assert report["blockers"] == []


def test_add_reuses_an_untagged_task(scenario: Scenario) -> None:
    report = scenario("add")
    assert report["count"] == 1
    assert report["submits"] == []


def test_a_scheduled_job_asks_for_a_reviewed_run(scenario: Scenario) -> None:
    report = scenario("review")
    assert report["verdict"] == "missed" and not report["closed"]
    assert report["count"] == 1 and report["blockers"] == []


def test_old_core_refuses_the_task(scenario: Scenario) -> None:
    assert scenario("unsupported")["submits"] == []


@pytest.mark.parametrize("case", ["cancel_task", "cancel_bead"])
def test_cancellation_stops_the_worker(scenario: Scenario, case: str) -> None:
    report = scenario(case)
    assert report["closed"] is (case == "cancel_bead")
    assert report["blockers"] == []


@pytest.mark.parametrize("case", ["redo", "redo_failed", "redo_manual"])
def test_request_changes(scenario: Scenario, case: str) -> None:
    report = scenario(case)
    assert report["closed"] is (case == "redo_manual")
    assert len(report["blockers"]) == (0 if case == "redo_manual" else 1)


def test_finalizer_failure_and_retry(scenario: Scenario) -> None:
    report = scenario("recovery")
    assert report["closed"] and not report["blockers"]


@pytest.mark.parametrize(
    "step", ["draft", "read", "commit", "push", "recheck", "bind", "claim"]
)
def test_crash_at_attachment_boundary(scenario: Scenario, step: str) -> None:
    scenario("crash_" + step)
    report = scenario("resume")
    assert [row["bead_id"] for row in report["submits"]] == [report["run"]]


@pytest.mark.parametrize("case", ["same_host", "race"])
def test_two_tasks_have_one_winner(scenario: Scenario, case: str) -> None:
    report = scenario(case)
    assert report["winner"] != report["loser"]
    # In the race the other machine submitted the winner.
    assert len(report["submits"]) == (1 if case == "same_host" else 0)
