"""One task, one run after another, through debug Bob and source SASE."""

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
            mode="agent_log",
            extra_env={"E2E_AGENT_LOG_SCENARIO": name},
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        report: dict[str, Any] = json.loads(proc.stdout)
        return report

    return run


def test_research_a_build_and_a_review_on_one_task(scenario: Scenario) -> None:
    report = scenario("chain")
    research, build, review = report["beads"]
    assert len({research["id"], build["id"], review["id"]}) == 3
    assert report["submits"] == [research["id"], build["id"], review["id"]]
    assert research["links"] == [] and research["previous_run"] is None
    assert build["links"] == [f"bead:{research['id']}"]
    assert review["links"] == [f"bead:{build['id']}"]
    assert report["entries"] == [build["id"], research["id"]]
    assert f"|🤖 {review['id']}]]" in report["line"]
    assert report["states"] == ["dropped", "dropped", "review"]
    assert [log["task_recipe"] for log in report["logs"]] == ["removed", "removed"]

    # Each result is quoted to the run right after it, and to no other.
    found, built = "default research report", "The build keeps every key"
    assert found in build["previous_run"] and built in review["previous_run"]
    assert found not in review["all"]
    # As the task's own text, no run gets an earlier result, check or recipe.
    old = (found, "Check: ", "research_swarm", "AGENT LOG")
    for text in (build["task"], review["task"], *report["prompts"]):
        for told in (*old, built):
            assert told not in text
    assert "Build what the report recommends" not in review["all"]
    assert "Build what the report recommends" in report["note"]


def test_an_early_tag_waits_until_the_last_agent_has_stopped(
    scenario: Scenario,
) -> None:
    report = scenario("leftover")
    first = report["first"]
    assert report["log"]["may_be_running"] is True
    assert report["stopping"] == [[first, "athena"]]
    assert report["stopped"] == "stopped"
    assert report["closed"] == ["closed", "canceled"]
    assert report["bead"]["links"] == [f"bead:{first}"]
    assert "Outcome: none (failed)" in report["bead"]["previous_run"]
    assert report["entries"] == [first] and "#agent" not in report["line"]


def test_a_private_result_stays_out_of_the_public_project(scenario: Scenario) -> None:
    report = scenario("projects")
    private, public, back = report["beads"]
    assert private["links"] == []
    # The run starts all the same, and its bead does not even name the private one.
    assert public["links"] == [] and public["previous_run"] is None
    assert private["id"] not in public["all"]
    assert not report["secret_is_public"] and report["secret_is_logged"]
    # The next private bead derives from the public one, in another store.
    assert back["links"] == [f"bead:{public['id']}"]
    assert "Sand wins" in back["previous_run"]
    assert "Clay wins" not in back["all"]
    assert report["entries"] == [public["id"], private["id"]]
