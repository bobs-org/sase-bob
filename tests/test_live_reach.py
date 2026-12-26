"""How far an edit got: the epic's land agent, who has read it, and what a run missed.

Tests run whole ticks, a minute apart, on the real ledger. When an edit goes to its bead
is in ``test_live_updates.py``, and the store's part in ``test_sase_api.py``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase import live_reach, sase_api
from bob_sase.asks import DONE_NOTE, UPDATE_CLOSING
from bob_sase.harvest import dispatch_status
from bob_sase.health import Check, _task_changes_checks
from bob_sase.ledger import LedgerState, LiveText
from bob_sase.ledger.rows import LiveNote, iso
from bob_sase.live_reach import REACH_SECONDS, RECENT, task_changes
from bob_sase.models import TaskChanges
from bob_sase.tick import CANCELS, UPDATES
from fakes.fake_beads import StoredBead
from fakes.fake_vault import calls_of, present_block, tagged
from fakes.tick_world import BEAD, BOB_CLI, NOON
from test_live_updates import LiveWorld, _notes

S = LedgerState
EPIC = f"{BEAD}.1"
NOTE = f"{BEAD}-n1"
COPY = f"{EPIC}-c1"


class ReachWorld(LiveWorld):
    """The world of the edited tasks, and how Bryan and the agents see the edits."""

    def epic(self, status: str = "in_progress", **changes: Any) -> StoredBead:
        """The bead's plan becomes an epic with one phase."""
        self.child(f"{EPIC}.1", "phase", EPIC)
        return self.child(EPIC, "plan", BEAD, status=status, **changes)

    def child(
        self,
        bead_id: str,
        issue_type: str,
        parent_id: str,
        *,
        status: str = "in_progress",
        created_at: datetime | None = None,
    ) -> StoredBead:
        bead = StoredBead(
            id=bead_id,
            title="Synthetic",
            description="",
            external_ref=f"synthetic:{bead_id}",
            fields={},
            size="large",
            issue_type=issue_type,
            parent_id=parent_id,
            status=status,
            created_at=(created_at or self.now).isoformat(),
        )
        return self.beads.seed(BOB_CLI, bead)

    def told(self) -> None:
        """An edit that went out to a running agent."""
        self.running()
        self.edit("Water the ferns")
        self.updated()
        assert self.known_notes() == [NOTE]

    def returns(self) -> None:
        self.beads.close_done(BEAD)
        self.finish_agent()
        self.tick()
        assert self.request.state is S.REVIEW

    def changes_of(self, agent: str = BEAD) -> dict[str, Any]:
        """What the agent note says about the changes, without Bob's prefix."""
        facts = self.vault.claims[agent].get("task_changes", {})
        return {key.removeprefix("task_changes_"): facts[key] for key in facts}

    @property
    def changes(self) -> dict[str, Any]:
        return self.changes_of()

    def writes(self) -> int:
        """How often the changes were written on an agent note."""
        return len(calls_of(self.vault, "task_changes"))

    def ops(self, op: str) -> int:
        return sum(call[0] == op for call in self.beads.ops)


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setattr(sase_api, "task_updates_available", lambda: True)


@pytest.fixture
def world(tmp_path: Path) -> ReachWorld:
    return ReachWorld(tmp_path)


# --------------------------------------------------------------------------- #
# Sent and read
# --------------------------------------------------------------------------- #


def test_a_change_is_sent_and_then_read(world: ReachWorld) -> None:
    world.running()
    world.ticks(2)
    assert world.changes == {} and world.writes() == 0

    world.edit("Water the ferns")
    world.tick()
    assert world.writes() == 0
    sent = world.tick()
    sent_at = iso(world.now)
    assert sent.counts["change_facts"] == 1
    assert world.changes == {"sent": 1, "at": sent_at, "state": "sent"}

    # The same news is not written again.
    assert world.ticks(3).counts.get("change_facts", 0) == 0
    assert world.writes() == 1

    read_at = world.now
    world.beads.read(NOTE, at=read_at)
    assert world.tick().counts["changes_read"] == 1
    assert world.changes == {
        "sent": 1,
        "at": sent_at,
        "read_at": iso(read_at),
        "state": "read",
    }
    assert world.ticks(3).counts.get("changes_read", 0) == 0
    assert world.writes() == 2 and world.note == ("running", "")


def test_two_changes_are_read_when_both_are(world: ReachWorld) -> None:
    world.told()
    world.beads.read(NOTE, at=world.now)
    world.tick()
    assert world.changes["state"] == "read"

    world.edit("Water the moss")
    world.updated()
    assert (world.changes["sent"], world.changes["state"]) == (2, "sent")
    assert "read_at" not in world.changes
    world.beads.read(f"{BEAD}-n2", at=world.now)
    world.tick()
    assert (world.changes["sent"], world.changes["state"]) == (2, "read")


def test_a_note_that_the_next_agent_started_with_is_read(world: ReachWorld) -> None:
    """SASE knows no time then, so it is the time at which that was found."""
    world.told()
    world.beads.read(NOTE)
    world.tick()
    assert (world.changes["state"], world.changes["read_at"]) == (
        "read",
        iso(world.now),
    )


def test_a_change_that_cannot_go_out_says_why(world: ReachWorld) -> None:
    world.running()
    world.edit(notes=_notes("It says [[ in plain words."))
    world.updated()
    assert world.changes == {"state": "blocked", "reason": "private_link"}
    world.edit(notes=_notes("It says so in plain words."))
    world.updated()
    assert world.changes == {"sent": 1, "at": iso(world.now), "state": "sent"}


def test_an_edit_before_the_launch_is_no_news(world: ReachWorld) -> None:
    world.gated()
    world.edit("Water the ferns")
    world.updated()
    assert world.text.startswith("Water the ferns\n")
    assert world.changes == {} and world.writes() == 0


def test_another_recipe_is_marked_until_it_is_taken_back(world: ReachWorld) -> None:
    world.running(sase_block=present_block("%model:opus"))
    world.edit(sase_block=present_block("%model:haiku"))
    world.tick()
    assert world.changes == {"task_block_changed": True}
    world.ticks(2)
    assert world.writes() == 1
    world.edit(sase_block=present_block("%model:opus"))
    world.tick()
    assert world.changes == {} and world.writes() == 2


def test_a_bob_that_does_not_know_the_keys_is_asked_nothing(world: ReachWorld) -> None:
    world.vault.task_facts = False
    world.told()
    world.epic()
    world.beads.read(COPY)
    result = world.ticks(2)
    assert result.outcome == "ok" and world.writes() == 0
    assert result.counts.get("deferred", 0) == 0
    assert dispatch_status(world.config).live_updates.unread == 0

    # Once Bob is updated, the note catches up.
    world.vault.task_facts = True
    world.tick()
    assert world.changes["state"] == "read"


def test_doctor_warns_of_a_bob_that_does_not_know_the_keys(world: ReachWorld) -> None:
    def checks() -> list[Check]:
        return _task_changes_checks(world.config, world.vault.list_agents())

    world.vault.task_facts = False
    assert checks() == []  # There is no note to tell by.
    world.running()
    (check,) = checks()
    assert (check.id, check.status) == ("bob.task_changes", "warn")
    world.vault.task_facts = True
    assert checks() == []
    world.vault.task_facts = False
    world.block.pop("live_updates")
    assert checks() == []


def test_a_note_that_cannot_be_written_is_written_later(world: ReachWorld) -> None:
    world.running()
    world.edit("Water the ferns")
    world.tick()
    world.vault.fail_next["task_changes"] = "io_error"
    assert world.tick().counts["deferred"] >= 1
    assert world.changes == {} and world.known_notes() == [NOTE]
    world.tick()
    assert world.changes["state"] == "sent"


def test_without_live_updates_nobody_is_asked(world: ReachWorld) -> None:
    world.told()
    world.epic()
    world.block.pop("live_updates")
    world.beads.ops.clear()
    writes = world.writes()
    world.task.lane = "done"
    world.ticks(3)
    world.returns()
    world.ticks(2)
    assert world.ops("reads") == world.ops("copy") == world.ops("done") == 0
    assert world.writes() == writes and world.known.missed is None


# --------------------------------------------------------------------------- #
# The epic of a plan
# --------------------------------------------------------------------------- #


def test_the_epic_of_a_plan_gets_the_same_note(world: ReachWorld) -> None:
    world.running()
    epic = world.epic()
    world.edit("Water the ferns")
    world.tick()
    assert world.tick().counts["epic_notes"] == 1
    (note,), (copied,) = world.bead.update_notes, epic.copied_notes
    assert copied == note.replace("section", f"section of {BEAD}")
    assert copied != note and note.endswith(UPDATE_CLOSING)
    assert world.changes["state"] == "sent"

    # Nobody else is told, and nobody is told twice.
    assert world.ticks(3).counts.get("epic_notes", 0) == 0
    assert len(epic.copied_notes) == 1 and world.ops("copy") == 1
    assert world.beads.get(f"{EPIC}.1").note_ids() == {}

    # The epic's agents have to read it, whatever the planner did.
    world.beads.read(NOTE, at=world.now)
    world.tick()
    assert world.changes["state"] == "sent"
    world.beads.read(COPY, at=world.now)
    world.tick()
    assert (world.changes["sent"], world.changes["state"]) == (1, "read")


def test_a_note_that_waits_when_the_epic_starts_goes_along(world: ReachWorld) -> None:
    world.told()
    epic = world.epic()
    world.tick()
    assert len(epic.copied_notes) == 1


def test_what_the_planner_had_read_is_in_the_plan(world: ReachWorld) -> None:
    world.told()
    read_at = world.now
    epic = world.epic(created_at=read_at + timedelta(seconds=1))
    world.beads.read(NOTE, at=read_at)
    world.ticks(2)
    assert epic.copied_notes == [] and world.changes["state"] == "read"


def test_what_the_planner_read_too_late_is_not_in_the_plan(world: ReachWorld) -> None:
    world.told()
    epic = world.epic()
    world.beads.read(NOTE, at=world.now + timedelta(seconds=1))
    world.tick()
    assert len(epic.copied_notes) == 1 and world.changes["state"] == "sent"


def test_a_closed_epic_gets_nothing(world: ReachWorld) -> None:
    world.running()
    epic = world.epic("closed")
    world.edit("Water the ferns")
    world.ticks(4)
    assert epic.copied_notes == [] and world.ops("copy") == 0
    assert world.changes["state"] == "sent"
    # Whoever goes on with the bead itself reads it there.
    world.beads.read(NOTE, at=world.now)
    world.tick()
    assert world.changes["state"] == "read"


def test_a_second_epic_gets_what_the_first_one_never_read(world: ReachWorld) -> None:
    world.running()
    first = world.epic()
    world.edit("Water the ferns")
    world.updated()
    first.status = "closed"
    second = world.child(f"{BEAD}.2", "plan", BEAD)
    world.ticks(2)
    assert len(first.copied_notes) == len(second.copied_notes) == 1
    world.beads.read(f"{BEAD}.2-c1", at=world.now)
    world.tick()
    assert world.changes["state"] == "read"


def test_a_copy_that_was_interrupted_is_not_made_twice(world: ReachWorld) -> None:
    world.told()
    epic = world.epic()
    world.beads.crash_after_update = True
    world.tick()
    assert len(epic.copied_notes) == 1
    world.beads.published = False
    world.ticks(2)
    assert world.ops("copy") == 3
    world.beads.published = True
    assert world.tick().counts["epic_notes"] == 1
    world.ticks(3)
    assert len(epic.copied_notes) == 1 and world.ops("copy") == 4
    world.beads.read(COPY, at=world.now)
    world.tick()
    assert world.changes["state"] == "read"


def test_the_same_edit_twice_reaches_the_epic_twice(world: ReachWorld) -> None:
    world.running()
    epic = world.epic()
    for title in ("Water the ferns", "Water the plants", "Water the ferns"):
        world.edit(title)
        world.updated()
    assert len(world.bead.update_notes) == len(epic.copied_notes) == 3


def test_an_epic_hears_nothing_of_a_task_under_a_private_note(
    world: ReachWorld,
) -> None:
    world.block["private_sources"] = ["diary"]
    world.told()
    epic = world.epic()
    chain = world.vault.chains["bob.md"]
    chain.append({"stem": "diary", "path": "diary.md", "kind": "area"})
    world.ticks(2)
    assert epic.copied_notes == []
    chain.pop()
    world.tick()
    assert len(epic.copied_notes) == 1


# --------------------------------------------------------------------------- #
# After the return
# --------------------------------------------------------------------------- #


def test_a_run_that_returns_with_an_unread_change_missed_it(world: ReachWorld) -> None:
    world.told()
    world.returns()
    writes = world.writes()
    assert world.changes["state"] == "sent" and world.known.missed is None

    # The vault may hold an older edit that has not arrived.
    world.ticks(2, synced=False)
    assert world.known.missed is None and world.writes() == writes

    assert world.tick().counts["changes_missed"] == 1
    sent_at = world.changes["at"]
    missed = {"sent": 1, "at": sent_at, "state": "missed", "missed": 1}
    assert world.changes == missed and world.note[0] == "review"

    # That is decided once, whatever comes later.
    world.beads.read(NOTE, at=world.now)
    world.edit("Water the moss")
    assert world.ticks(4).counts.get("changes_missed", 0) == 0
    assert world.changes == missed and world.writes() == writes + 1
    assert dispatch_status(world.config).live_updates.missed == 1


def test_a_run_that_read_everything_missed_nothing(world: ReachWorld) -> None:
    world.told()
    world.beads.read(NOTE, at=world.now)
    world.tick()
    writes = world.writes()
    world.returns()
    world.ticks(2)
    assert world.known.missed == 0 and world.changes["state"] == "read"

    # An edit after the return is for the next run.
    world.edit("Water the moss")
    world.ticks(4)
    assert world.known.missed == 0 and world.changes["state"] == "read"
    assert world.writes() == writes and world.beads.updates[1:] == []


def test_a_change_that_was_read_at_the_very_end_is_not_missed(
    world: ReachWorld,
) -> None:
    world.told()
    world.beads.read(NOTE, at=world.now)
    world.returns()
    world.ticks(2)
    assert world.known.missed == 0 and world.changes["state"] == "read"


def test_an_edit_that_never_went_out_is_missed(world: ReachWorld) -> None:
    """It was made on the phone, and arrived with the sync after the return."""
    world.running()
    world.ticks(2)
    world.returns()
    world.edit("Water the ferns")
    world.tick()
    assert world.changes == {"state": "missed", "missed": 1}
    assert world.beads.updates == [] and world.bead.update_notes == []


def test_a_change_that_was_refused_is_missed_for_that_reason(world: ReachWorld) -> None:
    world.told()
    world.edit(notes=_notes("It says [[ in plain words."))
    world.updated()
    assert world.changes["state"] == "blocked"
    world.returns()
    world.tick()
    assert world.changes == {
        "sent": 1,
        "at": world.changes["at"],
        "state": "missed",
        "missed": 2,
        "reason": "private_link",
    }


def test_a_task_that_only_moved_was_not_missed(world: ReachWorld) -> None:
    world.block["private_sources"] = ["diary"]
    world.running()
    world.vault.chains["bob.md"].append(
        {"stem": "diary", "path": "diary.md", "kind": "area"}
    )
    world.tick()
    assert world.changes == {"state": "blocked", "reason": "private_note"}
    world.returns()
    world.tick()
    assert world.known.missed == 0 and world.changes == {}


def test_a_move_is_not_why_an_unread_change_was_missed(world: ReachWorld) -> None:
    world.block["private_sources"] = ["diary"]
    world.told()
    world.vault.chains["bob.md"].append(
        {"stem": "diary", "path": "diary.md", "kind": "area"}
    )
    world.tick()
    assert world.changes["reason"] == "private_note"
    world.returns()
    world.tick()
    assert (world.changes["state"], world.changes["missed"]) == ("missed", 1)
    assert "reason" not in world.changes


def test_the_agents_own_last_note_is_not_missed(world: ReachWorld) -> None:
    world.running()
    world.returns()
    own = {"signer": f"athena.{BEAD}", "stamp": "2026-12-24 12:01"}
    world.edit(notes=_notes("Watered half.", **own))
    world.tick()
    assert world.known.missed == 0 and world.changes == {}


def test_what_asks_for_nothing_new_is_not_missed(world: ReachWorld) -> None:
    world.running()
    world.returns()
    world.edit()
    world.task.lane = "next"
    world.tick()
    assert world.known.missed == 0 and world.changes == {}


def test_after_an_outage_the_ledger_decides(world: ReachWorld) -> None:
    """Nobody can say then whether an edit came before the return or after it."""
    world.told()
    world.returns()
    world.now += RECENT
    world.edit("Water the moss")
    world.tick()
    assert world.known.missed == 1
    assert world.changes["state"] == "missed"


def test_a_failed_run_missed_changes_too(world: ReachWorld) -> None:
    world.told()
    world.kill_agent()
    world.tick()
    assert world.request.state is S.FAILED
    world.tick()
    assert (world.changes["state"], world.changes["missed"]) == ("missed", 1)


def test_a_card_that_was_accepted_at_once_stays_accepted(world: ReachWorld) -> None:
    world.told()
    world.returns()
    world.vault.set_note_state(BEAD, "accepted")
    world.ticks(3)
    assert world.request.state is S.ACCEPTED
    assert world.note == ("accepted", "") and world.changes["missed"] == 1


def test_a_canceled_run_has_nothing_to_miss(world: ReachWorld) -> None:
    world.told()
    writes = world.writes()
    world.cancel_task()
    world.ticks(4)
    world.assert_dropped()
    assert world.known.missed is None and world.writes() == writes


def test_a_store_that_cannot_answer_is_asked_again(world: ReachWorld) -> None:
    world.told()
    world.beads.fail_op = "reads"
    world.tick()
    assert world.changes["state"] == "sent"
    world.returns()
    assert world.ticks(2).counts["deferred"] >= 1
    assert world.known.missed is None and world.changes["state"] == "sent"
    world.beads.fail_op = None
    world.beads.read(NOTE, at=world.now)
    world.tick()
    assert world.known.missed == 0 and world.changes["state"] == "read"


def test_a_redo_picks_up_what_was_missed(world: ReachWorld) -> None:
    world.told()
    world.returns()
    world.tick()
    assert world.changes["missed"] == 1
    world.vault.set_change_request(BEAD, "change-1", "less water")
    world.ticks(3)
    first, second = world.requests
    assert (first.state, second.generation) == (S.REVIEW, 2)
    assert second.bead_id is not None
    assert world.changes == {"sent": 1, "at": world.changes["at"]}
    assert world.note[0] == "review"
    assert world.changes_of(second.bead_id) == {}
    assert (
        world.beads.get(second.bead_id)
        .fields["bob_task"]
        .startswith("Water the ferns\n")
    )


# --------------------------------------------------------------------------- #
# Marked done
# --------------------------------------------------------------------------- #


def test_a_task_that_is_done_reminds_the_agent_once(world: ReachWorld) -> None:
    world.running()
    text = world.text
    world.task.lane = "done"
    world.tick()
    assert world.bead.done_notes == []
    assert world.tick().counts["done_reminders"] == 1
    assert world.bead.done_notes == [DONE_NOTE]
    assert world.known_notes() == [f"{BEAD}-d1"]

    # The run goes on, with its text, and nothing changed about the work.
    world.ticks(3)
    assert world.request.state is S.LAUNCHED and world.note[0] == "running"
    assert world.text == text and world.beads.updates == []
    assert world.changes == {} and world.sase.cancels == []

    world.reopen_task()
    world.ticks(2)
    world.task.lane = "done"
    world.ticks(3)
    assert len(world.bead.done_notes) == 1 and world.ops("done") == 1

    # It is no change that a run can miss.
    world.returns()
    world.tick()
    assert world.known.missed == 0 and world.changes == {}


def test_what_is_open_when_a_task_is_done_stays_open_on_the_bead(
    world: ReachWorld,
) -> None:
    req = {"n": 1, "path": "1", "depth": 1, "state": "pending", "text": "Use rain"}
    world.running(reqs=[req])
    text = world.text
    assert "1. [ ] Use rain" in text
    world.task.lane = "done"
    world.ticks(4)
    # The done note is all the agent hears, although bob now reads the task as met.
    assert world.bead.done_notes == [DONE_NOTE]
    assert world.known_notes() == [f"{BEAD}-d1"]
    assert world.text == text and world.beads.updates == []
    assert world.changes == {} and world.known.watch_digest is None

    # Reopened, it asks for things again.
    world.reopen_task()
    world.edit(reqs=[req | {"text": "Use tap water"}])
    world.updated()
    assert "1. [ ] Use tap water" in world.text and len(world.beads.updates) == 1


def test_a_task_that_is_done_before_its_run_returns_missed_nothing(
    world: ReachWorld,
) -> None:
    req = {"n": 1, "path": "1", "depth": 1, "state": "pending", "text": "Use rain"}
    world.running(reqs=[req])
    world.task.lane = "done"
    world.returns()
    world.ticks(2)
    assert world.known.missed == 0 and world.changes == {}


def _archive(world: ReachWorld) -> None:
    """Bryan marks the task done, and Bob moves it to the archive of its note."""
    task = world.task
    task.lane = "done"
    world.vault.claims[BEAD]["task"] = world.vault.archive(task)


def test_an_archived_task_with_a_picture_is_done_like_any_other(
    world: ReachWorld,
) -> None:
    """Bob serves no files from an archive, and nothing here needs them."""
    world.running(images=["one.png"])
    text = world.text
    _archive(world)
    counts = [world.tick().counts for _ in range(5)]
    assert [count.get("deferred", 0) for count in counts] == [0] * 5
    assert sum(count.get("done_reminders", 0) for count in counts) == 1
    assert world.bead.done_notes == [DONE_NOTE]
    assert world.text == text and world.beads.updates == []
    assert world.changes == {} and world.known.watch_digest is None


def test_a_run_whose_task_with_a_picture_is_archived_missed_nothing(
    world: ReachWorld,
) -> None:
    world.running(images=["one.png"])
    world.returns()
    _archive(world)
    counts = [world.tick().counts for _ in range(3)]
    assert [count.get("deferred", 0) for count in counts] == [0] * 3
    assert world.known.missed == 0 and world.changes == {}


def test_an_interrupted_text_is_finished_after_its_task_is_archived(
    world: ReachWorld,
) -> None:
    world.running(images=["one.png"])
    world.edit("Water the ferns")
    world.tick()
    world.beads.published = False
    world.tick()
    assert world.known.writing_digest is not None
    _archive(world)
    world.beads.published = True
    assert world.tick().counts.get("deferred", 0) == 0
    assert world.known.writing_digest is None and world.known_notes() == [NOTE]
    assert world.text.startswith("Water the ferns\n")
    assert len(world.bead.update_notes) == 1


def test_a_status_key_that_passes_through_done_reminds_nobody(
    world: ReachWorld,
) -> None:
    world.running()
    world.task.lane = "done"
    world.tick()
    world.reopen_task()
    world.ticks(3)
    assert world.ops("done") == 0 and world.known.done_since is None


def test_a_done_task_waits_for_a_sync(world: ReachWorld) -> None:
    world.running()
    world.task.lane = "done"
    world.ticks(4, synced=False)
    assert world.ops("done") == 0
    world.tick()
    assert world.ops("done") == 1


def test_an_interrupted_reminder_is_not_sent_twice(world: ReachWorld) -> None:
    world.running()
    world.task.lane = "done"
    world.tick()
    world.beads.crash_after_update = True
    world.tick()
    assert world.known_notes() == []
    world.beads.published = False
    world.ticks(2)
    assert world.known_notes() == []
    world.beads.published = True
    world.ticks(3)
    assert len(world.bead.done_notes) == 1 and world.known_notes() == [f"{BEAD}-d1"]
    assert world.ops("done") == 4


def test_the_epic_hears_that_the_task_is_done(world: ReachWorld) -> None:
    world.running()
    epic = world.epic()
    world.task.lane = "done"
    world.updated()
    (copied,) = epic.copied_notes
    assert copied == DONE_NOTE.replace("section", f"section of {BEAD}")
    assert copied != DONE_NOTE


def test_a_task_under_a_private_note_is_done_in_silence(world: ReachWorld) -> None:
    world.block["private_sources"] = ["diary"]
    world.running()
    world.vault.chains["bob.md"].append(
        {"stem": "diary", "path": "diary.md", "kind": "area"}
    )
    world.task.lane = "done"
    world.ticks(3)
    assert world.ops("done") == 0


def test_a_task_that_is_done_before_the_launch_reminds_nobody(
    world: ReachWorld,
) -> None:
    world.gated()
    world.task.lane = "done"
    world.ticks(3, stages=(CANCELS, UPDATES))
    assert world.ops("done") == 0


# --------------------------------------------------------------------------- #
# Many requests
# --------------------------------------------------------------------------- #


def test_one_broken_request_does_not_stop_the_others(
    world: ReachWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.running()
    world.vault.add("bob.md", tagged("Feed the cat"))
    world.ticks(3)
    seen = []

    def broken(_desk: Any, request: Any) -> None:
        seen.append(request.bead_id)
        raise RuntimeError("synthetic")

    monkeypatch.setattr(live_reach.ReachDesk, "_one", broken)
    assert world.tick().counts["deferred"] == 2
    assert sorted(seen) == [BEAD, "bob-cli-2"]


def test_a_slow_tick_leaves_the_rest_for_the_next(
    world: ReachWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.told()
    seconds = 0.0

    def clock() -> float:
        nonlocal seconds
        seconds += REACH_SECONDS
        return seconds

    init = live_reach.ReachDesk.__init__
    monkeypatch.setattr(
        live_reach.ReachDesk,
        "__init__",
        lambda desk, **values: init(desk, **values, monotonic=clock),
    )
    world.beads.read(NOTE, at=world.now)
    world.tick()
    assert world.changes["state"] == "sent"


# --------------------------------------------------------------------------- #
# The facts by themselves
# --------------------------------------------------------------------------- #


def _sent(number: int, *, read: bool = False, done: bool = False) -> LiveNote:
    at = NOON + timedelta(minutes=number)
    read_at = at + timedelta(seconds=30) if read else None
    return LiveNote(f"note-{number}", at, done=done, read_at=read_at)


def test_a_missed_change_that_was_picked_up_leaves_only_what_was_sent() -> None:
    text = LiveText("request", missed=1, reason="private_link", block_changed=True)
    notes = [_sent(1, read=True), _sent(2), _sent(3, read=True, done=True)]
    sent = TaskChanges(sent=2, at=iso(notes[1].sent_at), block_changed=True)
    assert task_changes(text, notes, is_picked_up=True) == sent
    assert task_changes(text, notes) == TaskChanges(
        sent=2,
        at=sent.at,
        state="missed",
        missed=1,
        reason="private_link",
        block_changed=True,
    )
