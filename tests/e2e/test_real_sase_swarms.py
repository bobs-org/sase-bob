"""Task swarms from a Bob task to one return, with SASE's own runners and finalizers."""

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
            mode="swarms",
            extra_env={"E2E_SWARMS_SCENARIO": name},
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        report: dict[str, Any] = json.loads(proc.stdout)
        return report

    return run


def _landed_once(report: dict[str, Any], cache: str) -> None:
    """One commit, one return, and a card that a person can review."""
    assert report["landed"] == ["fix: repair the cache"]
    assert report["cache"] == f"{cache}\n"
    assert (report["status"], report["returns"]) == ("closed", 1)
    assert report["cards"][-1] == ["review", None, None]


def test_two_diffs_saved_in_the_same_second_survive_and_one_commit_lands(
    scenario: Scenario,
) -> None:
    report = scenario("fork")
    bead = report["bead"]
    assert "3 agents" in report["table"]
    assert "2  land ◆  waits for opus and sonnet, commits, returns" in report["table"]
    assert report["runs"] == {"opus": 1, "sonnet": 1, "land": 1}

    # Both diffs are whole, under names of their own, and say where they belong.
    rows = [row for (row,) in report["saved"]]
    paths = [Path(row["diff_path"]) for row in rows]
    assert len(set(paths)) == 2
    assert all("261215_170000" in path.name for path in paths)
    assert ["+opus" in report["diffs"][0][0], "+sonnet" in report["diffs"][1][0]] == [
        True,
        True,
    ]
    for row in rows:
        assert (row["method"], row["repo_name"]) == ("create_proposal", "main")
        assert row["diff_sha256"] and row["repository_digest"]

    # The land agent read both, and its commit is the only one.
    for member, path in zip(("opus", "sonnet"), paths, strict=True):
        (diff,) = report["seen"][member]["diffs"]
        assert (diff["repo"], diff["path"]) == ("main", str(path))
    _landed_once(report, "sonnet")
    assert report["cards"][:2] == [
        ["running", None, "1 of 3 done"],
        ["running", None, "2 of 3 done · landing"],
    ]

    # Everything that one of the two tried on the task was refused.
    owner = (
        f"{bead}.sonnet is part of the swarm for {bead}. "
        f"Its owner, {bead}.land, returns the task."
    )
    refused = {" ".join(argv): (code, out) for argv, code, out in report["refused"]}
    for command in ("sase bead return", "sase bead close", "sase bob answer"):
        assert refused[command][0] != 0
        assert owner in refused[command][1]
    assert refused["sase bob claim"][0] != 0
    assert '"status": "refused"' in refused["sase bob claim"][1]
    assert report["before"] == {"status": "in_progress", "returns": 0}


def test_an_agent_beside_a_chain_reports_to_an_added_land_agent(
    scenario: Scenario,
) -> None:
    report = scenario("added")
    assert "land ◆" in report["table"]
    assert report["waits"] == {
        "research": [],
        "build": ["research"],
        "audit": [],
        "land": ["build", "audit"],
    }
    assert "The audit found a stale key." in report["seen"]["audit"]["reply"]
    # Only a fork saves diffs. A step with one agent commits its own work.
    assert report["seen"]["build"]["commits"] == 1
    _landed_once(report, "build")


def test_the_last_step_of_a_block_owns_the_task(scenario: Scenario) -> None:
    report = scenario("own_last_step")
    assert "◆" not in report["table"]
    assert report["runs"] == {"opus": 1, "sonnet": 1, "s2": 1}
    assert report["waits"]["s2"] == ["opus", "sonnet"]
    assert all(len(report["seen"][name]["diffs"]) == 1 for name in ("opus", "sonnet"))
    assert report["failures"] == []
    _landed_once(report, "opus")


def test_a_retry_starts_only_the_agent_that_failed(scenario: Scenario) -> None:
    report = scenario("retry")
    assert report["cards"][0] == ["failed", "sonnet failed", None]
    before, after = report["before"], report["after"]
    assert before.pop("sonnet") != after.pop("sonnet")
    assert before == after
    assert report["seen"]["sonnet"]["outcome"] == "completed"
    assert report["failures"] == []
    _landed_once(report, "sonnet")


def test_a_launch_that_stopped_halfway_ends_with_one_agent_per_role(
    scenario: Scenario,
) -> None:
    report = scenario("half_launch")
    assert (report["code"], report["half"]) == (137, ["opus"])
    assert report["runs"] == {"opus": 1, "sonnet": 1, "land": 1}
    assert report["failures"] == []
    _landed_once(report, "sonnet")


def test_canceling_the_task_during_landing_stops_every_agent(
    scenario: Scenario,
) -> None:
    report = scenario("cancel")
    assert report["cards"][0] == ["running", None, "2 of 3 done · landing"]
    assert (report["alive"], report["process"]) == ([], False)
    assert (report["landed"], report["returns"]) == ([], 0)
    assert (report["status"], report["request"]) == ("closed", "dropped")
    # Two saved diffs are no commits that landed.
    assert report["cards"][-1] == ["dropped", "task canceled", None]


def test_a_fork_with_a_plan_asks_for_one_approval(scenario: Scenario) -> None:
    report = scenario("plan")
    bead, prompts = report["bead"], report["prompts"]
    assert "drafts a plan" in report["table"]
    assert report["gates"] == [["plan", f"{bead}.land--gate"]]
    assert report["cards"][0][:2] == ["needs_you", "plan approval"]
    for member in ("opus", "sonnet"):
        assert "Do not run `sase plan propose`" in prompts[member]
    assert "Propose one plan before you change anything." in prompts["land"]
    assert report["runs"]["land--code"] == 1
    assert report["failures"] == []
    _landed_once(report, "planned")


def test_a_private_task_starts_no_agent_that_could_write_publicly(
    scenario: Scenario,
) -> None:
    report = scenario("private")
    assert report["requests"] == [["allowed", "gated", "private", True]]
    note = report["note"]
    refused = note.index("- [ ] #task plans #agent ^plans")
    assert "AGENT: body is a private source" in note[refused + 1]
    assert report["public_beads"] == 0
