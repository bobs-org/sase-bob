"""What an agent note says about an edited task, written by a real debug ``bob``."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from bob_sase import sase_api
from bob_sase.ledger import LedgerState
from bob_sase.ledger.rows import iso
from bob_sase.models import AgentNote, TaskChanges
from e2e.harness import SETTLE, Suite
from fakes.fake_beads import StoredBead

pytestmark = pytest.mark.e2e

S = LedgerState
TASK = "- [ ] #task Water the ferns #agent ^water"
FIRST, SECOND, THIRD = "Water the ferns", "Water the moss", "Water the ivy"


@pytest.fixture
def world(e2e: Suite, bob_e2e_bin: Any, monkeypatch: pytest.MonkeyPatch) -> Suite:
    """A started worker, or a skip when this bob does not know the keys."""
    probe = subprocess.run(
        [str(bob_e2e_bin), "agents", "update", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    if "--task-changes-state" not in probe.stdout:
        pytest.skip("this debug bob predates `--task-changes-state`")
    monkeypatch.setattr(sase_api, "task_updates_available", lambda: True)
    e2e.live_updates = True
    e2e.write_tasks(TASK)
    e2e.tick()
    e2e.advance(SETTLE)
    e2e.tick()
    e2e.answer_launch()
    e2e.start_worker(_bead(e2e))
    _minute(e2e)
    assert e2e.request().state is S.LAUNCHED
    return e2e


def _bead(e2e: Suite) -> str:
    bead_id = max(e2e.requests(), key=lambda request: request.generation).bead_id
    assert bead_id is not None
    return bead_id


def _minute(e2e: Suite, count: int = 1) -> None:
    """Minutes pass, in each of which the vault syncs before the tick."""
    for _ in range(count):
        e2e.advance(50)
        e2e.sync()
        e2e.advance(10)
        assert e2e.tick().errors == ()


def _note(e2e: Suite, bead_id: str) -> AgentNote:
    (note,) = [n for n in e2e.bob().list_agents().agents if n.stem == bead_id]
    return note


def _writes(e2e: Suite) -> int:
    return sum("--task-changes-state" in call["argv"] for call in e2e.bob_calls)


def _body(e2e: Suite, bead_id: str) -> str:
    """The agent note without its frontmatter: the timeline is in there."""
    (path,) = [p for p in (e2e.vault / "agents").rglob("*.md") if p.stem == bead_id]
    return path.read_text().split("\n---\n", 1)[1]


def test_a_change_is_sent_read_and_missed_and_a_redo_picks_it_up(world: Suite) -> None:
    bead_id = _bead(world)
    assert _note(world, bead_id).task_changes == TaskChanges() and _writes(world) == 0
    body = _body(world, bead_id)

    world.edit_title(FIRST, SECOND)
    _minute(world, 2)
    sent = TaskChanges(sent=1, at=iso(world.clock.now), state="sent")
    assert _note(world, bead_id).task_changes == sent and _writes(world) == 1
    _minute(world, 2)
    assert _writes(world) == 1

    read_at = iso(world.clock.now)
    world.beads.read(f"{bead_id}-n1", at=world.clock.now)
    _minute(world, 2)
    found = _note(world, bead_id)
    assert (found.state, _writes(world)) == ("running", 2)
    assert found.task_changes == TaskChanges(
        sent=1, at=sent.at, read_at=read_at, state="read"
    )
    # These are facts and no events, so the note's own text is as it was.
    assert _body(world, bead_id) == body

    world.edit_title(SECOND, THIRD)
    _minute(world, 2)
    world.start_worker(bead_id, done=True)
    world.beads.close_done(bead_id)
    _minute(world, 2)
    found = _note(world, bead_id)
    changes = found.task_changes
    assert found.state == "review" and changes is not None
    assert (changes.sent, changes.state, changes.missed) == (2, "missed", 1)
    assert changes.read_at is None

    # An edit after the return is for the next run.
    writes = _writes(world)
    world.edit_title(THIRD, FIRST)
    _minute(world, 3)
    assert _writes(world) == writes

    redo = subprocess.run(
        [str(world.bob_bin), *("agents", "redo", "-a", bead_id, "-F", "-")],
        input="Not too much.",
        capture_output=True,
        text=True,
        env=world.env,
        check=False,
    )
    assert redo.returncode == 0, redo.stderr
    _minute(world, 3)
    assert _bead(world) != bead_id
    assert FIRST in world.beads.get(_bead(world)).fields["bob_task"]
    found = _note(world, bead_id)
    assert found.state == "review"
    assert found.task_changes == TaskChanges(sent=2, at=changes.at)


def test_a_change_that_cannot_go_out_says_why(world: Suite) -> None:
    bead_id = _bead(world)
    (line,) = [line for line in world.task_lines() if FIRST in line]
    more = "\n  ```sase\n  %model:haiku\n  ```\n  - It says [[ here."
    world.edit_title(line, line + more)
    _minute(world, 2)
    assert _note(world, bead_id).task_changes == TaskChanges(
        state="blocked", reason="private_link", block_changed=True
    )
    world.edit_title(line + more, line)
    _minute(world, 2)
    assert _note(world, bead_id).task_changes == TaskChanges()


def test_the_epic_of_a_plan_and_a_task_that_is_done(world: Suite) -> None:
    bead_id = _bead(world)
    epic = StoredBead(
        id=f"{bead_id}.1",
        title="Synthetic",
        description="",
        external_ref="synthetic:epic",
        fields={},
        size="large",
        issue_type="plan",
        parent_id=bead_id,
        status="in_progress",
    )
    world.beads.seed(world.project.key, epic)
    world.edit_title(FIRST, SECOND)
    _minute(world, 2)
    assert len(epic.copied_notes) == 1
    world.close_tagged_task()
    _minute(world, 3)
    assert len(world.beads.get(bead_id).done_notes) == 1
    assert len(epic.copied_notes) == 2
    changes = _note(world, bead_id).task_changes
    assert changes is not None and (changes.sent, changes.state) == (1, "sent")
