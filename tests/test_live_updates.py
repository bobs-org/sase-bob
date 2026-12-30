"""Edited tasks: when a bead gets the new text, who hears of it, and what holds it back.

Tests run whole ticks, a minute apart, with the vault synced in between. The store's own
part, down to the commit, is in ``test_sase_api.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase import live_updates, sase_api
from bob_sase.asks import UPDATE_CLOSING, UPDATE_LEAD
from bob_sase.config import parse_config
from bob_sase.draft import CHANGED
from bob_sase.harvest import dispatch_status
from bob_sase.health import _live_updates_check
from bob_sase.late_links import CHECK_EVERY
from bob_sase.launch_gate import GateOutcome
from bob_sase.ledger import Ledger, LedgerState, LiveText
from bob_sase.linked_section import REPORT_RULE
from bob_sase.live_updates import (
    PATIENCE,
    RETRY,
    STAGE_SECONDS,
    LiveStatus,
    own_agents,
)
from bob_sase.mirror import RENDERER_VERSION, leaks_links
from bob_sase.sase_api import (
    BeadRecord,
    BeadReturnFacts,
    SaseApiError,
    TaskUpdated,
)
from bob_sase.sase_client import SaseClient
from bob_sase.task_types import BOB_TASK_FIELD
from bob_sase.tick import CANCELS, DRAFT, INTAKE, UPDATES, TickResult
from fakes.fake_vault import Task, mirror_fields, present_block, tagged
from fakes.reports import FACTS, repo, resolver
from fakes.reports import note as report_note
from fakes.tick_world import BEAD, NOON, World

S = LedgerState
Edit = Callable[[Task], None]


class LiveWorld(World):
    """The world of the canceled tasks, with live updates on."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.block["live_updates"] = {"enabled": True}

    def edit(self, title: str | None = None, **changes: Any) -> None:
        """Bryan changes the task."""
        task = self.task
        task.edits += 1
        for name, value in ({"title": title or task.title} | changes).items():
            setattr(task, name, value)

    def reserved(self, **changes: Any) -> None:
        """A tagged task that has its request, and no bead yet."""
        self.tick()
        self.vault.add("bob.md", tagged("Water the plants", **changes))
        self.tick()
        stages = (CANCELS, UPDATES, INTAKE)
        self.tick(stages=stages)
        assert self.request.state is S.RESERVED

    def ticks(self, count: int, **options: Any) -> TickResult:
        for _ in range(count):
            result = self.tick(**options)
        return result

    def updated(self) -> None:
        """Long enough for an edit to settle and go out."""
        self.ticks(2)

    @property
    def text(self) -> str:
        return self.bead.fields[BOB_TASK_FIELD]

    @property
    def known(self) -> LiveText:
        ledger = self.ledger()
        try:
            return ledger.live_text(self.request.request_id)
        finally:
            ledger.close()

    def known_notes(self) -> list[str]:
        ledger = self.ledger()
        try:
            notes = ledger.live_notes(self.request.request_id)
        finally:
            ledger.close()
        return [note.note_id for note in notes]

    def assert_untouched(self, reason: str | None = None) -> None:
        """No write, no trip, and the request goes on."""
        assert self.beads.updates == [] and self.bead.update_notes == []
        assert self.known.reason == reason
        status = dispatch_status(self.config)
        assert status.trip_reason is None
        assert self.request.state is not S.HELD


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    """This machine, with a sase that lets the bridge change a bead's task."""
    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setattr(sase_api, "task_updates_available", lambda: True)
    monkeypatch.setattr("bob_sase.health.task_updates_available", lambda: True)


@pytest.fixture
def world(tmp_path: Path) -> LiveWorld:
    return LiveWorld(tmp_path)


def _notes(*texts: str, **more: Any) -> list[dict[str, Any]]:
    return [{"text": text, "depth": 1, **more} for text in texts]


# --------------------------------------------------------------------------- #
# One edit
# --------------------------------------------------------------------------- #


def test_one_edit_gives_one_write_one_text_and_one_note(world: LiveWorld) -> None:
    world.running()
    world.edit(notes=_notes("Use the green can."))
    first = world.tick()
    assert first.counts.get("task_updates", 0) == 0 and world.beads.updates == []

    done = world.tick()
    assert (done.counts["task_updates"], done.counts["update_notes"]) == (1, 1)
    assert done.outcome == "ok"
    assert "Use the green can." in world.text
    (note,) = world.bead.update_notes
    assert note.startswith(UPDATE_LEAD) and note.endswith(UPDATE_CLOSING)
    assert "Use the green can." in note
    assert world.known_notes() == [f"{BEAD}-n1"]
    known = world.known
    assert (known.updates, known.updated_at) == (1, world.now)
    assert known.watch_digest is known.unsent_since is known.writing_digest is None

    # Nothing is left to do, and an unchanged task is not even rendered again.
    world.beads.ops.clear()
    assert world.ticks(3).counts.get("task_updates", 0) == 0
    assert ("update", "gh_bobs-org__bob-cli", BEAD) not in world.beads.ops
    assert len(world.beads.updates) == 1 and world.known == known


def test_a_new_title_reaches_the_bead_and_its_name(world: LiveWorld) -> None:
    drafted = world.running().mirror_digest
    world.edit("Water the ferns")
    world.updated()
    assert world.request.mirror_digest not in (None, drafted)
    assert world.bead.title == "Water the ferns"
    assert world.text.startswith("Water the ferns\n")
    (note,) = world.bead.update_notes
    assert "Water the plants" in note and "Water the ferns" in note


def test_a_name_that_a_person_gave_the_bead_stays(world: LiveWorld) -> None:
    world.running()
    world.bead.title = "Plants, by hand"
    world.edit("Water the ferns")
    world.updated()
    assert world.bead.title == "Plants, by hand"
    assert world.text.startswith("Water the ferns\n")


def _dated(task: Task) -> None:
    metadata = {"tags": [], "due": "2026-12-30", "priority": "A"}
    task.mirror = {**mirror_fields(task), "metadata": metadata}


def _blocked(task: Task) -> None:
    task.lane, task.blocked_reason = "blocked", "waits"


def _logged(task: Task) -> None:
    task.pickups += 1


def _planned(task: Task) -> None:
    task.lane = "next"


@pytest.mark.parametrize("change", [_dated, _planned, _blocked, _logged])
def test_what_asks_for_nothing_new_writes_nothing(
    world: LiveWorld, change: Edit
) -> None:
    world.running()
    before = world.text
    world.edit()
    change(world.task)
    world.ticks(4)
    world.assert_untouched()
    assert world.text == before and world.known.watch_digest is None


def test_a_date_goes_along_with_the_next_real_change(world: LiveWorld) -> None:
    world.running()
    world.edit()
    _dated(world.task)
    world.ticks(3)
    assert "Due: " not in world.text
    world.edit(title="Water the ferns", mirror=None)
    _dated(world.task)
    world.updated()
    assert "Due: 2026-12-30" in world.text
    (note,) = world.bead.update_notes
    assert "2026-12-30" not in note


def test_the_agents_own_note_reaches_the_bead_and_reminds_nobody(
    world: LiveWorld,
) -> None:
    world.running()
    at = {"stamp": "2026-12-24 12:01"}
    own = _notes("Watered half.", signer=f"athena.{BEAD}", **at)
    world.edit(notes=own)
    world.updated()
    assert "Watered half." in world.text and world.bead.update_notes == []
    world.edit(notes=[*own, *_notes("Stop!", signer="athena.somebody-else", **at)])
    world.updated()
    (note,) = world.bead.update_notes
    assert "Stop!" in note and "half" not in note


# --------------------------------------------------------------------------- #
# When
# --------------------------------------------------------------------------- #


def test_two_edits_within_a_minute_give_one_note(world: LiveWorld) -> None:
    world.running()
    world.edit(notes=_notes("Use the green can."))
    world.tick()
    world.edit(notes=_notes("Use the green can.", "Skip the cactus."))
    world.tick()
    assert world.beads.updates == []
    world.tick()
    (note,) = world.bead.update_notes
    assert "green can" in note and "cactus" in note
    assert len(world.beads.updates) == 1


def test_a_text_waits_for_a_sync_that_began_after_it_was_read(
    world: LiveWorld,
) -> None:
    world.running()
    world.edit("Water the ferns")
    world.tick()
    world.ticks(5, synced=False)
    assert world.beads.updates == []
    world.vault.synced_at = None
    world.tick(synced=False)
    assert world.beads.updates == []
    world.tick()
    assert len(world.beads.updates) == 1


def test_constant_editing_is_not_waited_out(world: LiveWorld) -> None:
    """Each version is read twice, but none ever stays the same for a minute."""
    world.running()
    begun, step = world.now, 0
    while not world.beads.updates:
        # Every other tick finds a new version, and ticks come twice a minute.
        if step % 2 == 0:
            world.edit(f"Water plant {step}")
        world.now -= timedelta(seconds=30)
        world.tick()
        step += 1
        assert world.now - begun < 2 * PATIENCE
    # The clock starts with the first reading of a text that the bead lacks, half a
    # minute in. The version read when it ends has to be read once more.
    assert world.now - begun == PATIENCE + timedelta(seconds=60)
    assert world.text.startswith(f"{world.task.title}\n")
    assert len(world.bead.update_notes) == 1


def test_an_edit_that_is_taken_back_sends_nothing(world: LiveWorld) -> None:
    world.running()
    world.edit("Water the ferns")
    world.tick()
    assert world.known.watch_digest is not None
    world.edit("Water the plants")
    world.ticks(3)
    world.assert_untouched()
    known = world.known
    assert known.watch_digest is known.unsent_since is None


def test_the_same_edit_twice_reminds_twice(world: LiveWorld) -> None:
    world.running()
    for title in ("Water the ferns", "Water the plants", "Water the ferns"):
        world.edit(title)
        world.updated()
    assert len(world.bead.update_notes) == len(world.known_notes()) == 3


# --------------------------------------------------------------------------- #
# Trouble on the way
# --------------------------------------------------------------------------- #


def test_a_crash_before_the_ledger_write_gives_no_second_note(
    world: LiveWorld,
) -> None:
    world.running()
    drafted = world.request.mirror_digest
    world.edit("Water the ferns")
    world.tick()
    world.beads.crash_after_update = True
    world.tick()
    assert world.request.mirror_digest == drafted
    assert world.text.startswith("Water the ferns") and world.known_notes() == []
    assert world.known.writing_digest is not None

    done = world.tick()
    assert done.counts["update_notes"] == 1
    assert world.known_notes() == [f"{BEAD}-n1"]
    assert (world.known.writing_digest, world.known.reason) == (None, None)
    assert world.request.mirror_digest not in (None, drafted)
    world.ticks(3)
    assert len(world.bead.update_notes) == world.known.updates == 1


def test_a_commit_that_was_not_pushed_is_pushed_later(world: LiveWorld) -> None:
    world.running()
    world.beads.published = False
    world.edit("Water the ferns")
    world.ticks(4)
    assert len(world.bead.update_notes) == 1 and world.known.updates == 1
    assert world.known.writing_digest is not None
    world.beads.published = True
    world.tick()
    assert world.known.writing_digest is None
    world.beads.ops.clear()
    world.tick()
    assert not [op for op in world.beads.ops if op[0] == "update"]
    assert len(world.bead.update_notes) == world.known.updates == 1


def test_a_bead_that_changed_in_the_meantime_is_compared_again(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.running()
    world.edit("Water the ferns")
    world.tick()
    with monkeypatch.context() as patch:
        patch.setattr(world.beads, "update_task", lambda *_: TaskUpdated())
        assert world.tick().counts["deferred"] >= 1
    world.assert_untouched()
    assert world.known.writing_digest is None
    world.tick()
    assert len(world.bead.update_notes) == 1


def test_a_store_that_fails_during_the_write_is_tried_again(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.running()
    world.edit("Water the ferns")
    world.tick()

    def down(*_: Any) -> Any:
        raise SaseApiError("bead_update_task")

    with monkeypatch.context() as patch:
        patch.setattr(world.beads, "update_task", down)
        world.tick()
    world.assert_untouched("store_unavailable")
    world.tick()
    assert len(world.bead.update_notes) == 1 and world.known.reason is None


def test_a_store_that_is_down_gets_the_text_when_it_is_back(world: LiveWorld) -> None:
    world.running()
    world.edit("Water the ferns")
    world.tick()
    world.beads.fail_ops = True
    world.ticks(2, clean=False)
    assert world.known.reason == "store_unavailable"
    world.beads.fail_ops = False
    world.tick()
    assert len(world.bead.update_notes) == 1 and world.known.reason is None


def test_one_broken_task_does_not_stop_the_others(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.running()
    world.vault.add("bob.md", tagged("Feed the cat"))
    world.ticks(3)
    cat = world.vault.task("bob.md", 1)
    real = live_updates.project_task

    def broken(**values: Any) -> Any:
        if "plants" in values["line"].snapshot.title:
            raise RuntimeError("synthetic")
        return real(**values)

    monkeypatch.setattr(live_updates, "project_task", broken)
    world.edit(notes=_notes("Use the green can."))
    cat.title, cat.edits = "Feed the cats", 1
    world.updated()
    (update,) = world.beads.updates
    assert update.text.startswith("Feed the cats\n")
    assert dispatch_status(world.config).live_updates.blocked == {"other": 1}
    monkeypatch.setattr(live_updates, "project_task", real)
    world.updated()
    assert len(world.beads.updates) == 2
    assert dispatch_status(world.config).live_updates.blocked == {}


def test_a_slow_tick_leaves_the_rest_for_the_next(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.running()
    world.vault.add("bob.md", tagged("Feed the cat"))
    world.ticks(3)
    seconds = 0.0
    real = live_updates.UpdateDesk._one

    def slow(desk: Any, *args: Any) -> None:
        nonlocal seconds
        real(desk, *args)
        seconds += STAGE_SECONDS

    monkeypatch.setattr(live_updates.UpdateDesk, "_one", slow)
    init = live_updates.UpdateDesk.__init__
    monkeypatch.setattr(
        live_updates.UpdateDesk,
        "__init__",
        lambda desk, **values: init(desk, **values, monotonic=lambda: seconds),
    )
    world.edit("Water the ferns")
    cat = world.vault.task("bob.md", 1)
    cat.title, cat.edits = "Feed the cats", 1
    world.ticks(6)
    assert sorted(update.title or "" for update in world.beads.updates) == [
        "Feed the cats",
        "Water the ferns",
    ]


# --------------------------------------------------------------------------- #
# What must not go out
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("audience", ["private", "public"])
def test_a_task_that_moved_under_a_private_note_sends_nothing(
    world: LiveWorld, audience: str
) -> None:
    world.block |= {"private_sources": ["diary"], "allow_public": True}
    world.directory.audience = audience
    world.running()
    world.vault.chains["bob.md"].append(
        {"stem": "diary", "path": "diary.md", "kind": "area"}
    )
    world.edit(notes=_notes("Nobody may read this."))
    world.ticks(4)
    world.assert_untouched("private_note")
    assert "Nobody" not in world.text and world.bead.title == "Water the plants"
    # It counts once, however often it is tried.
    assert dispatch_status(world.config).live_updates.blocked == {"private_note": 1}

    world.vault.chains["bob.md"].pop()
    world.edit(notes=_notes("Anybody may read this."))
    world.updated()
    assert "Anybody" in world.text and world.known.reason is None


def test_a_move_under_a_private_note_is_recorded_without_an_edit(
    world: LiveWorld,
) -> None:
    world.block["private_sources"] = ["diary"]
    world.running()
    chain = world.vault.chains["bob.md"]
    chain.append({"stem": "diary", "path": "diary.md", "kind": "area"})
    world.tick()
    world.assert_untouched("private_note")
    chain.pop()
    world.tick()
    world.assert_untouched()


def test_a_private_task_that_a_private_store_took_gets_its_edits(
    world: LiveWorld,
) -> None:
    world.block["private_sources"] = ["bob"]
    world.running()
    world.edit("Water the ferns")
    world.updated()
    assert world.text.startswith("Water the ferns") and "bob.md" not in world.text
    assert len(world.bead.update_notes) == 1


def test_a_raw_link_never_reaches_the_bead_and_trips_nothing(
    world: LiveWorld,
) -> None:
    world.running()
    world.edit(notes=_notes("It says [[ in plain words."))
    result = world.ticks(4)
    world.assert_untouched("private_link")
    assert not leaks_links(world.text) and result.intake == "on"


def test_a_link_to_a_note_goes_out_without_its_target(world: LiveWorld) -> None:
    world.running()
    world.edit(notes=_notes("See [[diary]] for why."))
    world.updated()
    (note,) = world.bead.update_notes
    for words in (world.text, note):
        assert "for why." in words and "diary" not in words
        assert not leaks_links(words)


def test_a_task_that_moved_to_another_project_sends_nothing(world: LiveWorld) -> None:
    world.running()
    world.vault.chains["bob.md"][0]["sase_project"] = "sase"
    world.edit("Water the ferns")
    world.ticks(3)
    world.assert_untouched("destination_changed")


def test_a_store_that_became_public_gets_nothing_more(world: LiveWorld) -> None:
    world.block["allow_public"] = True
    world.running()
    world.directory.audience = "public"
    world.edit("Water the ferns")
    world.ticks(3)
    world.assert_untouched("destination_changed")


def test_a_public_bead_gets_later_edits_too(world: LiveWorld) -> None:
    world.block["allow_public"] = True
    world.directory.audience = "public"
    world.running()
    world.edit("Water the ferns")
    world.updated()
    assert world.text.startswith("Water the ferns\n")
    assert len(world.bead.update_notes) == 1


def test_a_refusal_is_tried_again_without_an_edit(world: LiveWorld) -> None:
    world.running()
    home = world.vault.chains["bob.md"][0]
    home["sase_project"] = "sase"
    world.edit("Water the ferns")
    world.updated()
    world.assert_untouched("destination_changed")
    refused_at = world.now
    home["sase_project"] = "bob-cli"
    while not world.beads.updates:
        world.tick()
        assert world.now - refused_at <= RETRY
    assert world.now - refused_at == RETRY and world.known.reason is None


# --------------------------------------------------------------------------- #
# Whose task it is
# --------------------------------------------------------------------------- #


def test_a_canceled_task_keeps_its_last_text(world: LiveWorld) -> None:
    world.running()
    world.edit("Water nothing")
    world.cancel_task()
    world.ticks(4)
    world.assert_dropped()
    assert world.beads.updates == [] and world.text.startswith("Water the plants")


def test_a_task_of_another_machine_is_left_alone(world: LiveWorld) -> None:
    world.vault.machines = ("athena", "apollo")
    world.running()
    world.edit("Water the ferns")
    world.tick()
    world.task.machine = "apollo"
    world.ticks(3)
    world.assert_untouched()
    assert world.known.watch_digest is None
    world.task.machine = "athena"
    world.updated()
    assert world.text.startswith("Water the ferns")


@pytest.mark.parametrize("waiting", [False, True])
def test_a_task_that_is_gone_is_left_alone(world: LiveWorld, waiting: bool) -> None:
    world.running()
    if waiting:
        world.edit("Water the ferns")
        world.tick()
    gone = world.vault.notes["bob.md"].pop()
    world.ticks(3)
    world.assert_untouched("task_unavailable" if waiting else None)
    world.vault.notes["bob.md"].append(gone)
    world.updated()
    assert len(world.beads.updates) == int(waiting)


def test_updates_stop_when_the_run_returns(world: LiveWorld) -> None:
    world.running()
    world.finish_agent()
    world.bead.return_record = BeadReturnFacts(outcome="done", summary="Watered")
    world.edit("Water the ferns")
    world.ticks(4)
    assert world.beads.updates == [] and world.text.startswith("Water the plants")


# --------------------------------------------------------------------------- #
# Before the launch
# --------------------------------------------------------------------------- #


def test_an_edit_before_the_launch_changes_the_bead_and_holds_nothing(
    world: LiveWorld,
) -> None:
    world.gated()
    world.edit("Water the ferns", notes=_notes("Use the green can."))
    world.updated()
    assert world.request.state is S.GATED
    assert world.text.startswith("Water the ferns\n")
    # The agent that starts next reads the bead anyway.
    assert world.bead.update_notes == [] and world.known_notes() == []

    assert world.answer() == GateOutcome("ok", "launched 1")
    world.run_agent()
    world.edit("Water the moss")
    world.updated()
    assert len(world.bead.update_notes) == 1


def test_a_launch_goes_on_with_an_edit_that_has_not_settled(world: LiveWorld) -> None:
    world.gated()
    world.edit("Water the ferns")
    assert world.answer() == GateOutcome("ok", "launched 1")
    world.run_agent()
    world.updated()
    assert world.request.state is S.LAUNCHED
    assert len(world.bead.update_notes) == 1


def test_an_edit_before_the_draft_is_what_gets_drafted(world: LiveWorld) -> None:
    world.reserved()
    world.edit("Water the ferns")
    world.ticks(2)
    assert world.request.state is S.GATED
    assert world.text.startswith("Water the ferns\n") and world.beads.updates == []


def test_an_edit_between_the_draft_and_the_claim_holds_nothing(
    world: LiveWorld,
) -> None:
    world.reserved()
    world.tick(stages=(DRAFT,))
    assert world.request.state is S.DRAFTED
    world.edit("Water the ferns")
    world.ticks(3)
    assert world.request.state is S.GATED
    assert world.text.startswith("Water the ferns\n")
    assert len(world.beads.updates) == 1 and world.bead.update_notes == []


def test_a_draft_that_was_interrupted_is_adopted_after_an_edit(
    world: LiveWorld,
) -> None:
    """The bead is there and the ledger does not know: it has the older text."""
    world.reserved()
    world.beads.crash_after_create = True
    world.tick(clean=False)
    assert world.request.state is S.RESERVED and len(world.beads.all()) == 1
    world.edit("Water the ferns")
    world.ticks(4)
    assert world.request.state is S.GATED and len(world.beads.all()) == 1
    assert world.text.startswith("Water the ferns\n")


def test_another_recipe_still_holds_before_the_launch(world: LiveWorld) -> None:
    world.gated(sase_block=present_block("%model:opus"))
    world.edit(sase_block=present_block("%model:haiku"))
    assert world.answer().status == "refused"
    assert world.request.state is S.HELD and world.launcher.submits == []


def test_another_recipe_restarts_a_reserved_request(world: LiveWorld) -> None:
    world.reserved(sase_block=present_block("%model:opus"))
    world.edit(sase_block=present_block("%model:haiku"))
    world.tick()
    assert (world.request.state, world.request.reason) == (S.DROPPED, CHANGED)
    assert world.request.never_claimed and not world.beads.all()
    world.tick()
    assert world.requests[1].state is S.GATED
    assert world.bead.fields["sase_block"] == "%model:haiku"


def test_another_recipe_is_nothing_to_a_running_agent(world: LiveWorld) -> None:
    world.running(sase_block=present_block("%model:opus"))
    world.edit(sase_block=present_block("%model:haiku"))
    world.ticks(3)
    world.assert_untouched()
    world.edit("Water the ferns")
    world.updated()
    assert world.text.startswith("Water the ferns\n")
    assert world.bead.fields["sase_block"] == "%model:opus"


def _edits_while_exporting(world: LiveWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bryan changes the title while the next picture is read."""
    real = world.vault.request_image

    def export(*args: Any, **values: Any) -> Any:
        found = real(*args, **values)
        monkeypatch.setattr(world.vault, "request_image", real)
        world.edit("Water the ferns")
        return found

    monkeypatch.setattr(world.vault, "request_image", export)


def test_an_edit_in_the_middle_of_a_draft_is_drafted_next(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.reserved(images=["one.png"])
    _edits_while_exporting(world, monkeypatch)
    assert world.tick().counts["raced"] == 1
    assert world.request.state is S.RESERVED and world.beads.all() == []
    world.tick()
    assert world.request.state is S.GATED
    assert world.text.startswith("Water the ferns\n")


def test_an_edit_in_the_middle_of_an_update_waits_for_the_next(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.running()
    world.edit(images=["one.png"])
    world.tick()
    _edits_while_exporting(world, monkeypatch)
    world.tick()
    world.assert_untouched()
    assert world.uploads.uploads == 0
    world.updated()
    assert world.text.startswith("Water the ferns\n")
    (note,) = world.bead.update_notes
    assert "Water the ferns" in note and "@attachment:image-1.png" in note


def test_an_edit_in_the_middle_of_a_launch_only_delays_it(world: LiveWorld) -> None:
    world.gated()
    world.vault.fail_next["anchor"] = "digest_mismatch"
    world.answer()
    assert world.request.state is S.LAUNCHING and world.launcher.submits == []
    world.tick()
    assert len(world.launcher.submits) == 1


@pytest.mark.parametrize("why", ["switch", "sase"])
def test_without_live_updates_an_edit_resettles(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    if why == "switch":
        world.block.pop("live_updates")
    else:
        monkeypatch.setattr(sase_api, "task_updates_available", lambda: False)
    world.reserved()
    world.edit("Water the ferns")
    world.ticks(3)
    old, new = world.requests
    assert old.never_claimed and new.state is S.GATED
    assert not world.beads.updates and world.text.startswith("Water the ferns")


def test_a_running_agent_hears_nothing_without_live_updates(world: LiveWorld) -> None:
    world.block.pop("live_updates")
    world.running()
    world.vault.calls.clear()
    world.edit("Water the ferns")
    world.ticks(3)
    world.assert_untouched()
    assert world.vault.calls.count(("vault-sync", "status")) == 3  # intake's own


# --------------------------------------------------------------------------- #
# Files and renderers
# --------------------------------------------------------------------------- #


def test_a_new_picture_is_uploaded_and_named_in_the_note(world: LiveWorld) -> None:
    world.vault.image_payloads = {1: b"one", 2: b"two"}
    world.running(images=["one.png"])
    assert list(world.bead.record().files) == ["image-1.png"]
    uploads = world.uploads.uploads
    world.edit(images=["one.png", "two.png"])
    world.updated()
    assert world.uploads.uploads == uploads + 1
    assert [wire["name"] for wire in world.bead.update_files] == ["image-2.png"]
    (note,) = world.bead.update_notes
    assert note.endswith("@attachment:image-2.png")
    assert "image-2.png" in world.text and "two.png" not in note.replace("e-2", "")

    # A picture that is removed keeps its file, and its name is not used again.
    world.vault.image_payloads = {1: b"one", 2: b"three"}
    world.edit(images=["one.png", "three.png"])
    world.updated()
    assert [wire["name"] for wire in world.bead.update_files][1:] == ["image-3.png"]


def test_a_picture_before_the_launch_goes_up_without_a_reminder(
    world: LiveWorld,
) -> None:
    world.gated()
    world.edit(images=["one.png"])
    world.updated()
    assert [wire["name"] for wire in world.bead.update_files] == ["image-1.png"]
    assert world.bead.update_notes == [] and "image-1.png" in world.text


def test_an_upload_that_fails_leaves_the_bead_alone(world: LiveWorld) -> None:
    world.running()
    world.uploads.fail_uploads = 1
    world.edit(images=["one.png"])
    world.updated()
    world.assert_untouched("store_unavailable")
    world.tick()
    assert "image-1.png" in world.text and world.known.reason is None


def test_a_picture_that_cannot_be_found_is_a_reason(world: LiveWorld) -> None:
    world.running()
    world.vault.image_export = False
    world.edit(images=["one.png"])
    world.updated()
    world.assert_untouched("needs_update")


def test_a_new_renderer_refreshes_the_text_and_tells_nobody(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.running()
    before = world.text
    assert world.known.renderer_version == RENDERER_VERSION
    world.ticks(2)
    monkeypatch.setattr(live_updates, "RENDERER_VERSION", RENDERER_VERSION + 1)
    world.bead.fields[BOB_TASK_FIELD] = "As an old renderer wrote it."
    world.updated()
    assert world.text == before and world.bead.update_notes == []
    assert world.known.renderer_version == RENDERER_VERSION + 1
    world.ticks(2)
    assert len(world.beads.updates) == 1


def _with_goal(*notes: str) -> dict[str, Any]:
    """The task's record in bob's answer, with these notes in its drawer The Goal."""

    def row(n: int, role: str, said: str, **fields: Any) -> dict[str, Any]:
        parts = [{"t": "text", "text": said}]
        return {"id": f"r{n}", "role": role, "parts": parts, **fields}

    title = row(1, "drawer", "The Goal", name="The Goal", parent=None, depth=1)
    inside = [
        row(n, "note", said, parent="r1", depth=2) for n, said in enumerate(notes, 2)
    ]
    return {**mirror_fields(tagged("Water the plants")), "rows": [title, *inside]}


def _as_version_1_left_it(world: LiveWorld) -> str:
    """Give the bead the text of the first renderer, and say so in the ledger."""
    old = "\n\nNotes:\n**The Goal**\n  - No dry leaves"
    text = world.text.replace("\n\nThe Goal:\n- No dry leaves", old)
    assert old in text
    world.bead.fields[BOB_TASK_FIELD] = text
    ledger = world.ledger()
    known = ledger.live_text(world.request.request_id)
    ledger.save_live_text(replace(known, renderer_version=1))
    ledger.close()
    return text


def test_a_bead_of_version_1_gets_its_sections_and_then_one_note_per_edit(
    world: LiveWorld,
) -> None:
    world.running(mirror=_with_goal("No dry leaves"))
    wanted = world.text
    _as_version_1_left_it(world)
    # Nobody edits the task, and still it is looked at again.
    world.updated()
    assert world.text == wanted and wanted.endswith("\n\nThe Goal:\n- No dry leaves")
    assert world.bead.update_notes == [] and len(world.beads.updates) == 1
    assert world.known.renderer_version == RENDERER_VERSION
    world.ticks(3)
    assert len(world.beads.updates) == 1

    world.edit(mirror=_with_goal("No dry leaves", "Green by spring"))
    world.updated()
    assert world.text == f"{wanted}\n- Green by spring"
    (note,) = world.bead.update_notes
    assert "\n+ Note in “The Goal”: Green by spring\n" in note
    assert "dry leaves" not in note and len(world.beads.updates) == 2


def test_a_returned_run_keeps_the_text_of_version_1(world: LiveWorld) -> None:
    world.running(mirror=_with_goal("No dry leaves"))
    old = _as_version_1_left_it(world)
    world.finish_agent()
    world.bead.return_record = BeadReturnFacts(outcome="done", summary="Watered")
    world.edit(mirror=_with_goal("No dry leaves", "Green by spring"))
    world.ticks(4)
    assert world.text == old and world.beads.updates == []


# --------------------------------------------------------------------------- #
# Whose notes, and what a person reads
# --------------------------------------------------------------------------- #


def _signed(*signers: str) -> str:
    rows = "\n".join(f"- 2026-12-24 · {name} — Said so." for name in signers)
    return f"Water the plants\n\nNotes:\n{rows}"


@pytest.mark.parametrize(
    ("mode", "assignee", "own", "other"),
    [
        ("direct", None, ["bob-cli-1", "bob-cli-1.2", "bob-cli-1--code"], "bob-cli-12"),
        ("direct", "fixer.k3", ["fixer.k3", "bob-cli-1"], "fixer.k4"),
        (
            "research",
            "research.4k.final",
            ["research.4k.final", "research.4k.image"],
            "research.4z.final",
        ),
        ("research", "km.plan", ["km.plan", "km.cdx", "bob-cli-1.1.land"], "kmx.cdx"),
        (
            "research",
            None,
            ["bob-cli-1.final", "bob-cli-1.cdx", "research.bob-cli-1.final"],
            "research.4z.final",
        ),
    ],
)
def test_who_works_on_a_bead(
    world: LiveWorld, mode: Any, assignee: str | None, own: list[str], other: str
) -> None:
    request = replace(world.gated(), mode=mode)
    bead: BeadRecord = replace(world.bead.record(), assignee=assignee)
    signers = [*own, *(f"athena.{name}" for name in own), other, f"athena.{other}"]
    found = own_agents(request, bead, [_signed(*signers), "Not a task text"])
    assert found >= set(own)
    assert other not in found and f"athena.{other}" not in found


def _doctor(status: LiveStatus, **block: Any) -> tuple[str, str, str | None]:
    found = _live_updates_check(parse_config(block, source="test"), status)
    assert found.id == "dispatch.live_updates"
    return found.status, found.summary, found.hint


def test_doctor_says_what_went_out_and_what_did_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on = {"live_updates": {"enabled": True}}
    assert _doctor(LiveStatus())[0] == "ok" and "off" in _doctor(LiveStatus())[1]
    assert _doctor(LiveStatus(2, 1, 5, 1), **on) == (
        "ok",
        "live updates: 2 beads followed, 1 behind; 5 texts and 1 note sent; "
        "0 unread, 0 missed",
        None,
    )
    blocked = LiveStatus(2, 2, blocked={"private_note": 1, "store_unknown": 1})
    status, summary, hint = _doctor(blocked, **on)
    assert status == "warn" and hint is not None
    assert summary.endswith("blocked: 1 private_note, 1 store_unknown")
    monkeypatch.setattr("bob_sase.health.task_updates_available", lambda: False)
    status, summary, hint = _doctor(LiveStatus(), **on)
    assert status == "warn" and "stay off" in summary and "upgrade sase" in str(hint)


def test_status_counts_what_the_ledger_knows(world: LiveWorld) -> None:
    assert dispatch_status(world.config).to_json()["live_updates"] == {
        "followed": 0,
        "behind": 0,
        "updates": 0,
        "notes": 0,
        "unread": 0,
        "missed": 0,
        "blocked": {},
    }
    world.running()
    world.edit("Water the ferns")
    world.updated()
    world.edit("Water the moss")
    world.tick()
    assert dispatch_status(world.config).to_json()["live_updates"] == {
        "followed": 1,
        "behind": 1,
        "updates": 1,
        "notes": 1,
        "unread": 1,
        "missed": 0,
        "blocked": {},
    }


def test_the_ledger_holds_no_words(world: LiveWorld) -> None:
    world.running()
    world.edit("Water the zinnias", notes=_notes("By the greenhouse."))
    world.updated()
    world.edit("Water the zinnias [[")
    world.updated()
    ledger: Ledger = world.ledger()
    dump = "\n".join(ledger._conn.iterdump())
    ledger.close()
    assert "live_texts" in dump and NOON.date().isoformat() in dump
    assert "zinnias" not in dump and "greenhouse" not in dump


@pytest.mark.parametrize("when", ["reserved", "drafted", "lost", "retagged"])
def test_only_the_new_recipe_launches(world: LiveWorld, when: str) -> None:
    from bob_sase.launch_gate import answer_gate

    world.reserved(sase_block=present_block("%model:opus"))
    if when != "reserved":
        world.beads.crash_after_create = when == "lost"
        world.tick(stages=(DRAFT,))
    if when == "retagged":
        world.task.mode = None
        world.tick()
        assert world.request.never_claimed and not world.task.row
        world.task.mode = "agent"
    world.edit(sase_block=present_block("%model:haiku"))
    world.tick()
    assert world.request.never_claimed
    assert not world.vault.claims
    if when == "reserved":
        assert not world.beads.all()
    else:
        assert world.bead.resolution == "canceled"
        assert world.request.bead_settled == "closed"
    world.ticks(10)
    first, second = world.requests
    assert first.state is S.DROPPED and second.generation == 2
    assert second.bead_id and second.gate_request_id
    assert world.beads.get(second.bead_id).fields["sase_block"] == "%model:haiku"
    assert list(world.vault.claims) == [second.bead_id]
    world.gates.answer(second.gate_request_id)
    answer_gate(
        "launch",
        second.gate_request_id,
        config=world.config,
        bob=world.vault,
        directory=world.directory,
        beads=world.beads,
        gates=world.gates,
        launcher=world.launcher,
        cancels=world.sase,
        clock=world.clock,
    )
    world.tick()
    assert world.launcher.submits == [(second.destination.key, second.bead_id)]


def test_untag_retries_clear_and_never_counts_an_absent_tag(world: LiveWorld) -> None:
    world.reserved()
    world.tick(stages=(DRAFT,))
    world.vault.chains["bob.md"][0]["sase_project"] = "sase"
    world.vault.fail_next["refuse"] = "lock_busy"
    world.tick()
    assert world.request.state is S.HELD and not world.task.row
    world.tick()
    assert "destination changed" in (world.task.row or "")
    since = world.request.held_since
    world.now += timedelta(days=2)
    world.tick()
    assert world.request.held_since == since and world.bead.status == "open"
    world.task.mode = None
    world.vault.fail_next["refuse"] = "lock_busy"
    world.tick()
    assert world.request.state is S.HELD and world.task.row
    world.ticks(3)
    assert world.request.never_claimed and not world.task.row
    assert world.bead.resolution == "canceled" and not world.launcher.submits
    world.vault.chains["bob.md"][0]["sase_project"] = "bob-cli"
    world.task.mode = "agent"
    world.tick()
    assert len(world.requests) == 1
    world.tick()
    assert world.requests[1].state is S.GATED


def test_replacement_waits_for_the_right_bead_to_close(world: LiveWorld) -> None:
    import copy

    world.reserved()
    world.tick(stages=(DRAFT,))
    world.edit(sase_block=present_block("%model:opus"))
    world.beads.fail_op = "close"
    world.tick()
    assert world.request.cleanup_pending
    original = world.bead
    unrelated = copy.deepcopy(original)
    unrelated.external_ref = "other"
    original.id = "bob-cli-renamed"
    world.beads.seed(world.request.destination.key, unrelated)
    world.beads.fail_op = None
    world.tick()
    assert world.request.bead_settled == "closed"
    assert original.resolution == "canceled" and unrelated.status == "open"
    world.tick()
    assert world.requests[1].state is S.GATED


def test_a_completed_bind_is_held_from_claimed_after_a_crash(world: LiveWorld) -> None:
    world.reserved()
    world.tick(stages=(DRAFT,))
    req = world.request
    world.vault.claim(
        task=req.anchor,
        bead=BEAD,
        request=req.request_id,
        size=req.effective_size,
        visibility=req.visibility,
    )
    world.edit(sase_block=present_block("%model:opus"))
    world.tick()
    assert world.request.held_from is S.CLAIMED
    assert world.note == ("held", CHANGED)
    world.now += timedelta(days=2)
    world.tick()
    assert not world.request.never_claimed and not world.request.awaits_claim
    assert world.bead.status == "ready"


def test_orphan_note_is_retired_even_if_the_note_write_fails_once(
    world: LiveWorld,
) -> None:
    world.reserved()
    world.tick(stages=(DRAFT,))
    req = world.request
    world.vault.claims[BEAD] = {"request": req.request_id, "task": req.anchor}
    world.edit(sase_block=present_block("%model:opus"))
    world.vault.fail_next["update"] = "lock_busy"
    world.tick()
    assert world.request.never_claimed and world.request.note_state == "claimed"
    world.tick()
    assert world.note == ("dropped", CHANGED)
    assert world.task.pickups == 1


def test_live_edits_read_direct_tasks_but_plan_no_copies(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bob_sase import linked_walk
    from fakes.fake_vault import link_mirror

    world.running()
    first = tagged("Plan the beds", mode=None, block_id="beds")
    far = tagged("Check the soil", mode=None, block_id="soil")
    world.vault.add("garden.md", first, far)
    link_mirror(first, ("links", world.vault.target(far)))
    world.edit("Water the roses")
    link_mirror(world.task, ("links", world.vault.target(first)))

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("an edit must not plan copies")

    monkeypatch.setattr(linked_walk, "walk_copies", unexpected)
    world.vault.calls.clear()
    world.ticks(2, stages=(UPDATES,))
    assert "Water the roses" in world.text
    assert ("requests", "--task", "garden.md#^beds") in world.vault.calls
    assert ("requests", "--task", "garden.md#^soil") not in world.vault.calls


# --------------------------------------------------------------------------- #
# Links to research reports
# --------------------------------------------------------------------------- #


def _asks(*links: dict[str, Any], more: str = "") -> dict[str, Any]:
    """The task's record in bob's answer, with one note for each link."""
    rows = [
        {
            "id": f"r{n}",
            "role": "note",
            "parent": None,
            "depth": 1,
            "parts": [
                {"t": "text", "text": f"Read {n}: "},
                {"t": "link", "display": link["display"], "target": link},
            ],
        }
        for n, link in enumerate(links, 1)
    ]
    if more:
        said = {"id": "r99", "role": "note", "parent": None, "depth": 1}
        rows.append({**said, "parts": [{"t": "text", "text": more}]})
    return {**mirror_fields(tagged("Water the plants")), "rows": rows}


def test_approving_a_linked_plan_never_rewrites_or_reminds(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fakes.tick_world import BOB_CLI

    peer = tagged(
        "Plan the beds", mode=None, block_id="beds", links=["agents/2026/bob-cli-8"]
    )
    world.vault.add("garden.md", peer)
    world.vault.claimed_elsewhere("bob-cli-8", "private")
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda bead: {BOB_CLI})
    refs: tuple[str, ...] = ()
    monkeypatch.setattr(sase_api.RunReads, "approved_plan_refs", lambda *args: refs)
    world.running(mirror=_asks(world.vault.target(peer)))
    fields = world.bead.fields.copy()
    assert fields["linked_tasks"].endswith("bead:bob-cli-8")
    digest = world.request.mirror_digest
    refs = ("plan:202612/garden.md",)
    world.beads.ops.clear()
    world.edit()  # Force the live comparison even though the words did not change.
    world.ticks(2, stages=(UPDATES,))
    world.now += CHECK_EVERY
    world.tick()
    assert world.request.links_checked_at == world.now
    assert world.bead.fields == fields and world.request.mirror_digest == digest
    assert not any(op == "late" for op, _, _ in world.beads.ops)
    assert not world.bead.late_notes and not world.known_notes()
    world.assert_untouched()


def _forget_words(world: LiveWorld, version: int | None) -> str:
    """The bead as it was before its text said where a report is."""
    old = world.text.replace(f" ({FACTS})", "")
    assert old != world.text
    world.bead.fields[BOB_TASK_FIELD] = old
    if version is not None:
        ledger = world.ledger()
        known = ledger.live_text(world.request.request_id)
        ledger.save_live_text(replace(known, renderer_version=version))
        ledger.close()
    return old


def test_a_bead_of_version_2_gains_the_words_without_a_note(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world.directory)
    world.running(mirror=_asks(report_note()))
    wanted = world.text
    assert f"the study ({FACTS})" in wanted
    _forget_words(world, version=2)
    world.updated()
    assert world.text == wanted and world.bead.update_notes == []
    assert world.known.renderer_version == RENDERER_VERSION
    world.ticks(3)
    assert len(world.beads.updates) == 1


def test_a_lookup_that_fails_or_recovers_writes_nothing(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world.directory)
    world.running(mirror=_asks(report_note()))
    before = world.text
    monkeypatch.setattr(SaseClient, "resolve_evidence", lambda *a, **k: None)
    world.edit()
    world.ticks(3)
    world.assert_untouched()
    assert world.text == before
    old = _forget_words(world, version=None)
    resolver(monkeypatch, world.directory)
    world.edit()
    world.ticks(3)
    world.assert_untouched()
    assert world.text == old


def test_a_new_report_link_gives_one_note_that_ends_with_the_rule(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = resolver(monkeypatch, world.directory, repo(), repo("dale"))
    world.running()
    assert REPORT_RULE not in world.bead.description
    world.edit(mirror=_asks(report_note()))
    world.updated()
    (first,) = world.bead.update_notes
    assert f"\n+ Note: Read 1: the study ({FACTS})\n```\n" in first
    assert first.endswith(f"{UPDATE_CLOSING}\n\n{REPORT_RULE}")
    assert f"the study ({FACTS})" in world.text and calls

    # The rule comes once for a report, and again for one that nobody explained.
    world.edit(mirror=_asks(report_note(), more="Mind the cactus."))
    world.updated()
    assert world.bead.update_notes[1].endswith(UPDATE_CLOSING)
    world.edit(mirror=_asks(report_note(), report_note("dale")))
    world.updated()
    assert world.bead.update_notes[2].endswith(REPORT_RULE)
    assert len(world.bead.update_notes) == 3

    # Once the run is over, the check for late links has nothing to add.
    world.finish_agent()
    world.ticks(2)
    world.now += CHECK_EVERY
    world.ticks(2)
    assert world.bead.late_notes == [] and len(world.bead.update_notes) == 3


def test_a_bead_drafted_with_the_rule_is_not_told_again(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world.directory, repo(), repo("dale"))
    world.running(mirror=_asks(report_note()))
    assert world.bead.description.count(REPORT_RULE) == 1
    world.edit(mirror=_asks(report_note(), report_note("dale")))
    world.updated()
    (note,) = world.bead.update_notes
    assert "report in dale" in note and note.endswith(UPDATE_CLOSING)


def test_a_crash_in_the_write_still_leaves_one_note_about_a_report(
    world: LiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world.directory)
    world.running()
    world.edit(mirror=_asks(report_note()))
    world.tick()
    world.beads.crash_after_update = True
    world.tick(clean=False)
    world.ticks(2)
    assert len(world.bead.update_notes) == 1
    world.finish_agent()
    world.ticks(2)
    world.now += CHECK_EVERY
    world.ticks(2)
    assert world.bead.late_notes == []
