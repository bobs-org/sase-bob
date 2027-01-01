"""Task swarms from a Bob task to one return, with SASE's own runners and finalizers."""

from __future__ import annotations

import json
import os
import subprocess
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
    assert "> [!abstract]- Contributions (2)" in report["note"]
    assert "> **land--code**" not in report["note"]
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


@pytest.mark.parametrize(
    ("kind", "members", "owner"),
    [
        ("research", ("cdx", "cld", "grk", "gem"), "final"),
        ("fork", ("opus", "sonnet", "haiku", "gpt_6"), "land"),
    ],
)
def test_live_edit_reaches_every_follower_and_then_the_owner(
    scenario: Scenario, kind: str, members: tuple[str, ...], owner: str
) -> None:
    report = scenario(f"followers_{kind}")
    assert report["failures"] == []
    bead, readers = report["bead"], report["readers"]
    first, peer, _, ignores = members
    rows = {row["name"].split(".")[-1]: row for row in report["rows"]}
    assert set(rows) == set(members) | ({"linker"} if kind == "research" else set())

    # The note from another agent causes no interruption. The edit in Bob
    # gives one full notice, then one short reminder up to the audited read.
    notice = f"◈ BEAD CHANGED · {bead} (the bead you follow) · 1 unread change"
    for name in members:
        log = readers[name]
        assert "BEAD CHANGED" not in log[0]
        assert notice in log[1] and "+ note from the user" in log[1]
        assert notice in log[2] and "+ note from" not in log[2]
        assert rows[name]["state"] == "done"
        if name != ignores:
            assert "Fix cache invalidation" in log[3]
            assert "BEAD CHANGED" not in log[4]
            assert rows[name]["unread"] == []

    # The fourth agent even ignored its extra turn. It still succeeded,
    # and the fifth started with both the agent note and the edit unread.
    assert report["retried"]
    (miss,) = report["missed"]
    assert miss["event"] == "would_fail" and miss["role"] == "follower"
    assert miss["session_id"].endswith(f".{ignores}")
    (change,) = miss["changes"]
    assert change["origin"] == "bridge"
    assert rows[ignores]["unread"] == [change["event_id"]]
    assert f"Finished without reading note 2: {ignores}" in report["visible"]
    notice, read, quiet = readers[owner][:3]
    assert f"◈ BEAD CHANGED · {bead} · 2 unread changes" in notice
    assert "Checking the index." in read and "Fix cache invalidation" in read
    assert "BEAD CHANGED" not in quiet
    assert report["before"]["task_changes_state"] == "sent"
    assert report["after"]["task_changes_state"] == "read"
    assert report["after"]["task_changes_sent"] == 1

    # A published result is visible to the person and the owner. It neither
    # notifies a peer nor escapes through a second, unfiltered field in JSON.
    finding = "The stale entry lives in the secondary cache."
    assert finding in read and finding in report["visible"]
    quiet, text, wire = readers[peer][-3:]
    assert "BEAD CHANGED" not in quiet
    assert "(hidden while you work)" in text
    hidden = next(
        row
        for row in json.loads(wire)["followers"]
        if row["name"].endswith(f".{first}")
    )
    assert (hidden["results_hidden"], hidden["summary"], hidden["refs"]) == (
        True,
        None,
        [],
    )
    for output in (text, wire):
        assert finding not in output and "cache__cdx.md" not in output

    assert (report["status"], report["returns"]) == ("closed", 1)
    assert report["cards"][-1][0] == "review"
    assert report["saved"] == len(rows)
    page = report["page"]
    assert page["agent_count"] == len(rows) + 1
    assert finding in report["note"]
    if kind == "research":
        assert report["closed"] == report["finished"]
        assert "cache__cdx.md" in read
        assert "> - research:202612/cache/cache__cdx.md" in report["note"]
        assert page["evidence_items"] and "cache__cdx.md" not in str(
            page["evidence_items"]
        )
        if legacy := os.environ.get("BOB_E2E_LEGACY_BIN"):
            _check_old_reader(Path(legacy), report)


def _check_old_reader(binary: Path, report: dict[str, Any]) -> None:
    """Read the actual agent page again with a Bob that predates the callout."""
    assert binary.is_absolute()
    root = Path(report["world_root"])
    old = subprocess.run(
        [str(binary), "agents", "show", "--agent", report["bead"], "-f", "json"],
        cwd=root,
        env={
            "HOME": str(root / "home"),
            "BOB_DIR": str(root / "vault"),
            "BOB_CONFIG_FILE": str(root / "bob-config.yml"),
            "HOSTNAME": "athena",
            "PATH": "/usr/bin:/bin",
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    note = json.loads(old.stdout)["agent_note"]
    assert "contributions" not in note
    assert note["evidence_items"] == report["page"]["evidence_items"]


def test_no_follower_event_when_contributions_are_off(scenario: Scenario) -> None:
    report = scenario("followers_off")
    assert report["failures"] == []
    assert (report["status"], report["returns"]) == ("closed", 1)
    assert "The stale entry lives in the secondary cache." in report["visible"]
    assert report["saved"] == 0
