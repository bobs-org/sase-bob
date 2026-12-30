"""A failed run's bead and card go to a new agent, through debug Bob and source SASE."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bob_sase.bob_client import BobClient
from bob_sase.gateway import bob_supports_resume
from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e
Scenario = Callable[[str], dict[str, Any]]


@pytest.fixture
def scenario(
    tmp_path: Path, bob_e2e_bin: Path, source_sase_runtime: dict[str, Path]
) -> Scenario:
    if not bob_supports_resume(BobClient(str(bob_e2e_bin))):
        pytest.skip("this bob cannot resume a failed run")

    def run(name: str) -> dict[str, Any]:
        proc = run_real_sase_case(
            tmp_path / "world",
            bob_bin=bob_e2e_bin,
            runtime=source_sase_runtime,
            mode="takeover",
            extra_env={"E2E_TAKEOVER_SCENARIO": name},
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        report: dict[str, Any] = json.loads(proc.stdout)
        return report

    return run


def test_a_new_coder_finishes_the_run_of_a_killed_agent(scenario: Scenario) -> None:
    report = scenario("review")
    bead, first, coder = report["bead"], report["first"], report["coder"]
    assert first != coder

    # While the first agent runs, and for two minutes after its end, it keeps the bead.
    assert f"{first} is working on it" in report["alive"]
    assert f"sase agent kill -n {first}" in report["alive"]
    assert "ended less than two minutes ago" in report["too_early"]

    assert report["claim"]["claimed"], report["claim"]
    assert (
        f"you have taken bead `{bead}` over from `{first}`"
        in (report["claim"]["prompt"])
    )
    # Its automatic restart after that starts nothing, and takes nothing back.
    assert "Nothing was started" in report["restarted"]
    assert not report["rebooted"]["claimed"]
    assert f"assigned to '{coder}'" in report["rebooted"]["why"]
    assert report["holder"] == ["in_progress", coder]

    # The bead is closed one tick before its agent has ended.
    assert report["closed"] == "closed"
    assert report["states"] == ["running", "failed", "running", "running", "review"]
    assert report["request"] == "review"
    assert (report["alerts"], report["requests"]) == (1, 1)
    assert "is closed" in report["closed_launch"]
    assert "The timer rings" in report["closed_launch"]


def test_one_of_two_replacements_gets_the_bead(scenario: Scenario) -> None:
    report = scenario("race")
    winner = report["winner"]
    (loser,) = [reply for reply in report["replies"] if not reply["claimed"]]
    assert loser["name"] != winner
    assert f": {winner} " in loser["why"]
    assert report["holder"] == ["in_progress", winner]
    assert f"{winner} is working on it" in report["third"]
    assert report["states"] == ["running", "failed", "running"]


def test_a_planner_that_waits_for_approval_is_not_replaced(scenario: Scenario) -> None:
    report = scenario("gate")
    assert "waits for your approval" in report["by_plan"]
    assert f"{report['member']} is waiting for you to answer" in report["by_bead"]
    assert report["holder"] == ["in_progress", report["bead"]]
    assert report["states"] == ["running", "needs_you"]


def test_a_parked_hijack_is_not_replaced(scenario: Scenario) -> None:
    report = scenario("parked")
    assert report["hijack"][0] == 0, report["hijack"]
    assert f"{report['first']} was hijacked and is parked" in report["refused"]
    assert f"sase agent recover {report['first']}" in report["refused"]
    assert report["holder"] == ["in_progress", report["first"]]


def test_each_replacement_that_fails_alerts_once_more(scenario: Scenario) -> None:
    report = scenario("fails_again")
    assert report["states"] == ["running", *["failed", "running"] * 2, "failed"]
    assert report["alerts"] == [1, 2, 3]
    assert report["requests"] == 1


@pytest.mark.parametrize("how", ["dropped", "logged", "replaced"])
def test_a_card_that_was_put_away_never_comes_back(
    scenario: Scenario, how: str
) -> None:
    report = scenario(how)
    assert "resumed by" not in report["note"]
    assert "running" not in report["states"][2:]


def test_a_running_agent_claims_the_bead_by_its_id(scenario: Scenario) -> None:
    report = scenario("running_claim")
    bead, held = report["bead"], report["held"]
    assert (held["status"], held["reason"]) == ("refused", "takeover_refused")
    first, again = report["claims"]
    assert (first["status"], first["worker_agent"]) == ("attached", "helper")
    assert f"`{bead}` over from `{bead}`" in first["notice"]
    assert f"sase bead return {bead}" in first["delivery_instructions"]
    assert again["status"] == "already_attached"
    assert again["delivery_instructions"] == first["delivery_instructions"]
    assert report["bound"] == bead
    assert report["holder"] == ["in_progress", "helper"]
    assert report["states"] == [
        *("running", "failed", "running", "running", "running", "review")
    ]
    assert report["alerts"] == 1
