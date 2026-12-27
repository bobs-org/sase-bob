"""Real-SASE proofs that an edited Bob task reaches its bead and its agent, once."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def _report(
    scenario: str, bob_bin: Path, runtime: dict[str, Path], tmp_path: Path
) -> dict[str, Any]:
    proc = run_real_sase_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_bin,
        runtime=runtime,
        mode="live",
        extra_env={"E2E_LIVE_SCENARIO": scenario},
        timeout=420,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report: dict[str, Any] = json.loads(proc.stdout)
    assert report["scenario"] == scenario
    return report


def _changes(facts: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(
        facts[f"task_changes_{key}"] for key in ("state", "sent", "reason", "missed")
    )


def _assert_had_to_read(report: dict[str, Any], bead_id: str) -> None:
    """The agent was reminded once, and could finish only after it read its bead."""
    notice = f"◈ BEAD CHANGED · {bead_id} · 1 unread change"
    assert report["reminder"].startswith(notice)
    code, stderr = report["finish"]["refused"]
    assert code == 1
    assert stderr.startswith("sase final submit: refused, and nothing was changed.")
    assert notice in stderr
    assert "Changed since your last read" in report["finish"]["read"]
    assert report["finish"]["reminder_after_read"] == ""
    assert report["finish"]["accepted"] == [0, ""]


def test_an_edited_task_reaches_its_running_agent_once(
    bob_e2e_bin: Path, source_sase_runtime: dict[str, Path], tmp_path: Path
) -> None:
    report = _report("direct", bob_e2e_bin, source_sase_runtime, tmp_path)
    bead_id = report["bead_id"]

    # The tag was taken seconds after the sync that brought it.
    assert report["lane"]["counts"]["claimed"] == 1
    assert report["lane"]["seconds"] <= 15
    # The Mac's edits came before the claim did. Both are there, and nobody is asked.
    claimed = report["claimed"]
    assert claimed["same"] and claimed["conflicts"] == {"mac": [], "athena": []}
    note = claimed["mac"]
    assert f"Water the ferns and the moss [[agents/2026/{bead_id}|" in note
    assert "\t- [ ] Use rain water\n\t- Not at noon\n" in note
    assert f"{bead_id} picked up" in note
    before = report["before_launch"]
    assert before["text"].startswith("Water the ferns and the moss\n")
    assert "- Not at noon" in before["text"] and before["notes"] == []
    assert report["submits"] == [bead_id]
    assert report["started"]["state"] == "running"
    assert _changes(report["started"]) == (None, None, None, None)

    # An edit is one commit with one note, and SASE makes the agent read it.
    edit = report["edit"]
    assert edit["commits"] == 1
    assert "1. [ ] Use tap water" in edit["bead"]["text"]
    assert edit["bead"]["notes"] == [
        "Bob task updated\n\n```text\n~ Requirement 1\n    was: Use rain water\n"
        "    now: Use tap water\n```\n\nThe Bob Task section is the current version."
    ]
    assert _changes(edit["facts"]) == ("sent", 1, None, None)
    _assert_had_to_read(edit, bead_id)
    assert "1. [ ] Use tap water" in edit["finish"]["read"]
    assert _changes(edit["facts_after_read"]) == ("read", 1, None, None)

    # A priority, a log line, and a lane ask for nothing.
    quiet = report["quiet"]
    assert "#p1" in quiet["note"] and "Filled the can" in quiet["note"]
    assert "## In Progress" in quiet["note"]
    assert quiet["commits"] == 0 and quiet["same_text"]
    assert _changes(quiet["facts"]) == ("read", 1, None, None)

    # A note under a drawer's heading, and an update that names the drawer.
    drawer = report["drawer"]
    assert drawer["commits"] == 1
    assert drawer["text"].endswith("\n\nThe Goal:\n- Green by spring\n- No dry leaves")
    assert drawer["notes"] == [
        "Bob task updated\n\n```text\n+ Note in “The Goal”: No dry leaves\n```\n\n"
        "The Bob Task section is the current version."
    ]
    assert drawer["reminder"].startswith(
        f"◈ BEAD CHANGED · {bead_id} · 1 unread change"
    )
    assert "\n  The Goal:\n  - Green by spring\n  - No dry leaves\n" in drawer["read"]
    assert "+ Note in “The Goal”: No dry leaves" in drawer["read"]
    assert _changes(drawer["facts_after_read"]) == ("read", 2, None, None)

    # The bridge died with a commit that nobody else had.
    stopped = report["stopped"]
    assert stopped["unpushed"] == [f"chore(beads): update the Bob task of {bead_id}"]
    assert stopped["pushed_when_stopped"] == 0
    assert (stopped["commits"], stopped["updates"]) == (1, 1)
    assert "- Not before six" in stopped["text"]

    # A public bead hears nothing from under a private note, and the agent note says so.
    private = report["private"]
    assert private["visibility"] == "public" and private["same"]
    assert _changes(private["facts"]) == ("blocked", 3, "private_note", None)
    assert private["same_after"]
    assert _changes(private["facts_after"]) == ("read", 3, None, None)
    assert report["leaks"] == []

    done = report["done"]
    assert (done["notes"], done["commits"]) == (1, 1)
    assert done["text"] == done["text_before"]
    assert done["facts"]["state"] == "running"
    assert _changes(done["facts"]) == ("read", 3, None, None)

    assert report["pending"] == 0
    assert report["final_conflicts"] == {"mac": [], "athena": []}


def test_the_land_agent_of_a_running_epic_has_to_read_the_edit(
    bob_e2e_bin: Path, source_sase_runtime: dict[str, Path], tmp_path: Path
) -> None:
    report = _report("epic", bob_e2e_bin, source_sase_runtime, tmp_path)
    epic_id = report["epic_id"]
    assert report["epic_notes"] == report["epic_notes_after"] == 1
    assert report["epic_note"].startswith("Bob task updated\n")
    assert "now: Plan the watering of both beds" in report["epic_note"]
    assert report["bead_id"] in report["epic_note"].splitlines()[-1]
    assert report["own"]["text"].startswith("Plan the watering of both beds\n")
    assert len(report["own"]["updates"]) == 1
    assert _changes(report["facts"]) == ("sent", 1, None, None)
    _assert_had_to_read(report, epic_id)
    assert _changes(report["facts_after_read"]) == ("read", 1, None, None)
