"""Canceled tasks: the wait, the cancel, the stopped agents, and what the note says.

Most tests here run whole ticks, a minute apart, because the point is what the other
stages do while a cancel is waiting or under way.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.cancel import (
    BEAD_CANCELED,
    BEAD_REASON,
    CANCELING,
    FINISHED,
    SETTLE,
    STAGE_SECONDS,
    TASK_CANCELED,
    UNLINKED_KEY,
    CancelDesk,
    load_unlinked,
)
from bob_sase.launch_gate import TASK_CLOSED, GateOutcome
from bob_sase.ledger import Ledger, LedgerState, Request
from bob_sase.sase_api import (
    BeadReturnFacts,
    HostCompletionRecord,
    WorksOn,
)
from bob_sase.tick import (
    CANCELS,
    CLAIM,
    DRAFT,
    GATES,
    HARVEST,
    Clients,
    Stage,
    TickResult,
    run_pass,
)
from fakes.fake_beads import StoredBead
from fakes.fake_cancels import Crash
from fakes.fake_vault import present_block, tagged
from fakes.tick_world import BEAD, BOB_CLI, GATE, NOON, World
from tests.test_for_bead import _bead

S = LedgerState


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTNAME", "athena")


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# --------------------------------------------------------------------------- #
# Waiting for the cancel to settle
# --------------------------------------------------------------------------- #


TARGET = "bob-cli-bug"


def _link(world: World, close: str = "when_done") -> StoredBead:
    target = _bead(TARGET, dependencies=[(TARGET, BEAD)])
    world.beads.stores[BOB_CLI].append(target)
    world.bead.works_on = WorksOn(TARGET, close)
    return target


@pytest.mark.parametrize("close", ["when_done", "never"])
def test_cancel_on_the_target_stops_the_run_even_with_keep(
    world: World, close: str
) -> None:
    world.running()
    _link(world, close)
    world.sase.close(BOB_CLI, TARGET)
    world.sase.rounds[BEAD] = 2
    world.tick()
    assert world.request.bead_settled == CANCELING
    assert world.note == ("running", "")
    world.tick()
    reason = f"{TARGET} was canceled"
    world.assert_dropped(reason)
    assert world.sase.cancels == [(BEAD, reason)] * 2
    assert world.bead.close_reason == reason
    assert world.vault.claims[BEAD]["for_bead_state"] == "closed_elsewhere"
    assert world.task.lane != "cancelled"


def test_cancel_on_the_target_before_launch_withdraws_the_gate(world: World) -> None:
    world.gated()
    _link(world)
    world.sase.close(BOB_CLI, TARGET)
    world.tick()
    world.assert_dropped(f"{TARGET} was canceled")
    assert not world.gates.pending() and not world.launcher.submits


@pytest.mark.parametrize("resolution", ["done", "superseded", "canceled"])
def test_other_closes_including_an_agent_cancel_do_not_stop_a_run(
    world: World, resolution: str
) -> None:
    world.running()
    target = _link(world)
    target.status, target.resolution = "closed", resolution
    world.tick()
    assert not world.sase.cancels and world.request.state is S.LAUNCHED
    assert world.vault.claims[BEAD]["for_bead_state"] == "working"
    world.finish_agent()
    world.bead.status, world.bead.resolution = "closed", "done"
    world.tick()
    assert world.vault.claims[BEAD]["for_bead_state"] == "closed_elsewhere"


@pytest.mark.parametrize(
    ("close", "reason", "expected"),
    [
        ("when_done", f"delivered by {BEAD}", "closed"),
        ("when_done", "delivered by bob-cli-10", "closed_elsewhere"),
        ("never", "Fixed by hand", "closed_elsewhere"),
        ("when_done", None, "open"),
    ],
)
def test_harvest_reports_the_actual_target_at_review(
    world: World, close: str, reason: str | None, expected: str
) -> None:
    world.gated()
    target = _link(world, close)
    world.tick()
    note = world.vault.claims[BEAD]
    assert (note["for_bead"], note["for_bead_state"]) == (TARGET, "working")
    world.run_agent()
    world.tick()
    assert world.note == ("running", "")
    world.finish_agent()
    world.bead.status, world.bead.resolution = "closed", "done"
    if reason is not None:
        target.status, target.resolution = "closed", "done"
        target.close_reason = reason
    world.tick()
    (review,) = world.vault.list_agents().agents
    assert review.state in ("review", "review_thin")
    assert review.for_bead == TARGET
    assert review.for_bead_state == expected


@pytest.mark.parametrize("cancel", [False, True])
def test_bob_without_closed_elsewhere_clears_working(
    world: World, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    world.running()
    target = _link(world)
    monkeypatch.setattr(
        world.vault,
        "agents_update_help",
        lambda: "--for-bead <ID>\n--for-bead-state <STATE> [closed, open, working]",
    )
    world.tick()
    assert world.vault.claims[BEAD]["for_bead_state"] == "working"
    if cancel:
        world.sase.close(BOB_CLI, TARGET)
    else:
        target.status, target.resolution = "closed", "done"
        world.finish_agent()
        world.bead.status, world.bead.resolution = "closed", "done"
    world.tick()
    if cancel:
        world.assert_dropped(f"{TARGET} was canceled")
    else:
        assert world.note[0] in ("review", "review_thin")
    assert world.vault.claims[BEAD]["for_bead"] == TARGET
    assert "for_bead_state" not in world.vault.claims[BEAD]


def test_an_older_bob_still_gets_the_review(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.running()
    _link(world)
    monkeypatch.setattr(world.vault, "agents_update_help", lambda: "--gate-id")
    world.finish_agent()
    world.tick()
    assert world.note[0] in ("review", "review_thin")
    assert "for_bead" not in world.vault.claims[BEAD]
    assert "for_bead_state" not in world.vault.claims[BEAD]


def test_a_canceled_task_stops_its_agent_and_drops_its_card(world: World) -> None:
    world.running()
    world.cancel_task()

    seen = world.tick()
    assert seen.counts["cancel_seen"] == 1 and seen.outcome == "ok"
    assert world.request.cancel_seen_at == world.now
    assert world.sase.cancels == [] and world.bead.status == "in_progress"

    # This sync began 50 seconds after the first sighting: not long enough.
    world.tick()
    assert world.sase.cancels == [] and world.request.state is S.LAUNCHED

    done = world.tick()
    assert done.counts["canceled"] == 1
    assert world.sase.cancels == [(BEAD, "task canceled in Bob")]
    assert world.bead.close_reason == BEAD_REASON
    world.assert_dropped()

    world.tick()
    assert len(world.sase.cancels) == 1
    world.assert_dropped()


def test_a_pass_through_canceled_that_a_sync_catches_stops_nobody(
    world: World,
) -> None:
    world.running()
    world.cancel_task()
    world.tick()
    world.reopen_task()
    world.tick()
    assert world.request.cancel_seen_at is None
    for _ in range(3):
        world.tick()
    assert world.sase.cancels == []
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")


def test_two_sightings_of_the_same_stale_copy_are_one(world: World) -> None:
    world.running()
    world.cancel_task()
    world.tick()
    for _ in range(5):
        world.tick(synced=False)  # Hours could pass: nothing new arrived.
    assert world.sase.cancels == [] and world.request.state is S.LAUNCHED

    # The next copy says that the task was opened again long ago.
    world.reopen_task()
    world.tick()
    assert world.request.cancel_seen_at is None and world.sase.cancels == []


def test_an_unreadable_sync_time_keeps_waiting(world: World) -> None:
    world.running()
    world.cancel_task()
    world.tick()
    world.vault.synced_at = None
    for _ in range(5):
        world.tick(synced=False)
    assert world.sase.cancels == [] and world.request.cancel_seen_at is not None
    world.tick()
    world.assert_dropped()


def test_the_confirming_sync_must_begin_a_minute_after_the_first_sighting(
    world: World,
) -> None:
    world.running()
    world.cancel_task()
    world.tick()
    seen = world.request.cancel_seen_at
    assert seen is not None
    world.vault.synced_at = seen + SETTLE - timedelta(seconds=1)
    world.tick(synced=False)
    assert world.sase.cancels == []
    world.vault.synced_at = seen + SETTLE
    world.tick(synced=False)
    world.assert_dropped()


def test_a_second_pass_through_canceled_starts_a_new_wait(world: World) -> None:
    world.running()
    world.cancel_task()
    world.tick()
    world.reopen_task()
    world.tick()
    world.cancel_task()
    world.tick()
    assert world.request.cancel_seen_at == world.now
    world.tick()
    assert world.sase.cancels == []


@pytest.mark.parametrize("how", ["missing", "unreadable", "another machine's"])
def test_a_task_that_cannot_be_read_here_was_not_canceled(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    world.running()
    world.cancel_task()
    if how == "missing":
        world.vault.notes["bob.md"].clear()
    elif how == "unreadable":

        def refuse(locator: str) -> Any:
            raise world.vault._error("requests", "io_error", "injected", exit=1)

        monkeypatch.setattr(world.vault, "request_for_task", refuse)
    else:
        world.vault.machines = ("athena", "apollo")
        world.task.machine = "apollo"
    for _ in range(4):
        world.tick()
    assert world.sase.cancels == [] and world.request.cancel_seen_at is None
    assert world.bead.status == "in_progress"


def test_a_task_is_read_where_its_note_says_it_is(world: World) -> None:
    """Bob updates the note's link when a task moves. The ledger keeps the old one."""
    request = world.running()
    moved = world.vault.archive(world.task)
    world.vault.claims[BEAD]["task"] = moved
    world.vault.task("done/bob_done.md").lane = "cancelled"
    for _ in range(3):
        world.tick()
    assert request.anchor != moved
    world.assert_dropped()


def test_a_done_task_stops_nothing(world: World) -> None:
    world.running()
    world.task.closed = True
    for _ in range(4):
        world.tick()
    assert world.sase.cancels == [] and world.request.cancel_seen_at is None
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")


def test_intake_being_off_does_not_keep_a_cancel_from_working(world: World) -> None:
    world.running()
    world.block["dispatch"]["enabled"] = False
    world.cancel_task()
    for _ in range(3):
        world.tick()
    world.assert_dropped()


# --------------------------------------------------------------------------- #
# Reopening
# --------------------------------------------------------------------------- #


def test_a_reopen_before_the_cancel_settles_still_launches(world: World) -> None:
    world.gated()
    world.cancel_task()
    world.tick()
    world.reopen_task()
    world.tick()
    assert world.request.state is S.GATED and world.gates.pending() == [GATE]
    assert world.answer() == GateOutcome("ok", "launched 1")


def test_a_reopen_after_the_cancel_counts_changes_nothing(world: World) -> None:
    """The bead is closed by then. Only a new ``#agent`` starts new work."""
    world.running()
    world.sase.rounds[BEAD] = 3
    world.cancel_task()
    for _ in range(3):
        world.tick()
    assert world.request.bead_settled == CANCELING
    world.reopen_task()
    world.tick()
    world.tick()
    world.assert_dropped()
    for _ in range(3):
        world.tick()
    assert len(world.beads.all()) == 1 and len(world.launcher.submits) == 1


# --------------------------------------------------------------------------- #
# Before launch
# --------------------------------------------------------------------------- #


def test_nothing_launches_while_a_cancel_is_waiting(world: World) -> None:
    world.gated()
    world.cancel_task()
    # Even before a tick has seen the cancel.
    assert world.answer().detail == "launched 0; queued 1 for the next ticks"
    assert world.launcher.submits == []
    for _ in range(2):
        world.tick()
        assert world.launcher.submits == []
        assert world.request.state in (S.GATED, S.LAUNCHING)
    world.tick()
    world.assert_dropped()
    assert world.gates.pending() == [] and world.launcher.submits == []


def test_a_launch_that_a_reopened_task_was_approved_for_goes_ahead(
    world: World,
) -> None:
    world.gated()
    world.cancel_task()
    world.answer()
    world.tick()
    assert world.launcher.submits == []
    world.reopen_task()
    world.tick()
    world.tick()
    assert world.launcher.submits == [(BOB_CLI, BEAD)]


def test_one_glimpse_of_canceled_before_launch_drops_nothing(world: World) -> None:
    world.gated()
    world.cancel_task()
    world.tick()
    assert world.request.state is S.GATED and world.gates.pending() == [GATE]
    assert world.note == ("needs_you", "launch")


def test_a_canceled_task_before_launch_closes_bead_note_and_gate(world: World) -> None:
    world.gated()
    world.cancel_task()
    for _ in range(3):
        world.tick()
    world.assert_dropped()
    assert world.bead.close_reason == BEAD_REASON
    assert world.gates.pending() == []


def test_a_done_task_before_launch_drops_at_once(world: World) -> None:
    world.gated()
    world.task.closed = True
    world.tick()
    assert world.request.state is S.DROPPED and world.request.reason == TASK_CLOSED
    assert world.sase.cancels == []


def test_a_canceled_task_without_a_bead_leaves_nothing_behind(world: World) -> None:
    _reserved(world)
    world.cancel_task()
    for _ in range(2):
        world.tick()
        assert world.beads.all() == [] and world.request.state is S.RESERVED
    world.tick()
    request = world.request
    assert (request.state, request.reason) == (S.DROPPED, TASK_CANCELED)
    assert world.beads.all() == [] and world.sase.cancels == []


def test_a_cancel_between_draft_and_claim_never_shows_a_card(world: World) -> None:
    _drafted(world)
    world.cancel_task()
    for _ in range(3):
        world.tick()
    assert world.request.state is S.DROPPED and world.vault.claims == {}
    assert world.bead.resolution == "canceled"


def _reserved(world: World) -> None:
    world.tick()
    world.vault.add("bob.md", tagged("Water the plants"))
    world.tick()
    world.beads.fail_next = True
    world.tick()
    assert world.request.state is S.RESERVED


def _drafted(world: World) -> None:
    world.tick()
    world.vault.add("bob.md", tagged("Water the plants"))
    world.tick()
    world.vault.fail_next["claim"] = "lock_busy"
    world.tick()
    assert world.request.state is S.DRAFTED


@pytest.mark.parametrize(
    ("begin", "stage"),
    [
        (_reserved, DRAFT),
        (_drafted, CLAIM),
        (World.gated, GATES),
        (World.gated, HARVEST),
    ],
)
def test_a_task_that_turns_canceled_during_a_tick_is_not_decided_on(
    world: World, begin: Callable[[World], object], stage: Stage
) -> None:
    begin(world)
    before = world.request
    world.tick(canceled_before=stage)
    after = world.request
    assert (after.state, after.reason) == (before.state, before.reason)
    assert after.cancel_seen_at is None and world.gates.pending() == (
        [GATE] if before.state is S.GATED else []
    )
    for _ in range(3):
        world.tick()
    assert (world.request.state, world.request.reason) == (S.DROPPED, TASK_CANCELED)


@pytest.mark.parametrize("verb", ["claim", "anchor"])
def test_a_write_that_bob_refuses_for_a_canceled_task_decides_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    """The task turned ``[-]`` after the last read, so only the write shows it."""

    def refuse(**_kwargs: Any) -> Any:
        world.cancel_task()
        raise world.vault._error(verb, "task_closed", "the task is closed")

    if verb == "claim":
        _drafted(world)
        with monkeypatch.context() as patched:
            patched.setattr(world.vault, "claim", refuse)
            world.tick()
        assert world.request.state is S.DRAFTED
    else:
        world.gated()
        with monkeypatch.context() as patched:
            patched.setattr(world.vault, "anchor", refuse)
            assert world.answer().detail == "launched 0; queued 1 for the next ticks"
        assert world.request.state is not S.HELD and world.launcher.submits == []
    for _ in range(3):
        world.tick()
    assert (world.request.state, world.request.reason) == (S.DROPPED, TASK_CANCELED)


def test_no_gate_is_made_while_a_cancel_is_waiting(world: World) -> None:
    world.tick()
    world.vault.add("bob.md", tagged("Water the plants"))
    world.tick()
    world.gates.fail_create = True
    world.tick()
    assert world.request.state is S.GATED and world.gates.pending() == []
    world.gates.fail_create = False
    world.cancel_task()
    for _ in range(3):
        world.tick()
        assert world.gates.pending() == []
    world.assert_dropped()


def test_a_bead_that_is_being_canceled_is_never_claimed(world: World) -> None:
    _drafted(world)
    world.sase.rounds[BEAD] = 5
    world.cancel_task()
    for _ in range(3):
        world.tick()
    assert world.request.bead_settled == CANCELING
    world.reopen_task()
    world.tick()
    assert world.vault.claims == {}


def _approved(world: World) -> Request:
    """A request that holds an approved launch, which SASE may start by itself."""
    ledger = world.ledger()
    ledger._set_launch_authority("approved")
    ledger.close()
    world.tick()
    world.vault.add("bob.md", tagged("Water the plants"))
    world.tick()
    world.tick()
    request = world.request
    assert request.grant_state == "granted"
    return request


def _grant(world: World) -> dict[str, Any]:
    (row,) = world.admission.grants.values()
    return row


def test_a_waiting_cancel_takes_back_an_approved_launch(world: World) -> None:
    _approved(world)
    world.cancel_task()
    result = world.tick()
    assert result.counts["revoked"] == 1
    assert _grant(world)["state"] == "revoked"
    assert world.request.grant_state == "revoked"
    world.tick()
    world.tick()
    world.assert_dropped()


def test_a_reopened_task_whose_approval_was_taken_back_asks_the_person(
    world: World,
) -> None:
    _approved(world)
    world.cancel_task()
    world.tick()
    world.reopen_task()
    for _ in range(3):
        world.tick()
    assert _grant(world)["state"] == "revoked" and world.sase.cancels == []
    assert world.request.state is S.GATED and world.gates.pending() == [GATE]


def test_an_approval_that_cannot_be_taken_back_is_tried_again(world: World) -> None:
    _approved(world)
    world.cancel_task()
    world.admission.fail_next["revoke"] = True
    world.tick()
    assert _grant(world)["state"] == "granted"
    world.tick()
    assert _grant(world)["state"] == "revoked"
    world.tick()
    world.assert_dropped()


def test_a_launch_on_its_way_is_canceled_like_a_run(world: World) -> None:
    """SASE reserved the launch first, so the approval cannot be taken back."""
    request = _approved(world)
    key = (request.destination.key, request.request_id)
    world.admission.reservations[key] = _grant(world) | {"state": "submitted"}
    world.cancel_task()
    world.tick()
    assert _grant(world)["state"] == "granted"
    world.sase.rounds[BEAD] = 1
    for _ in range(2):
        world.tick()
    world.assert_dropped()


def _redo_under_way(world: World) -> None:
    """The person asked for a redo, and only its reservation exists so far."""
    world.running()
    world.beads.close_done(BEAD)
    world.finish_agent()
    world.tick()
    assert world.request.state is S.REVIEW
    world.vault.set_change_request(BEAD, "change-1", "less water")
    world.beads.fail_next = True
    world.tick()
    assert [row.state for row in world.requests] == [S.REVIEW, S.RESERVED]


def test_a_redo_waits_like_a_first_run(world: World) -> None:
    _redo_under_way(world)
    lane, world.task.lane = world.task.lane, "cancelled"
    for _ in range(2):
        world.tick()
        assert world.requests[1].state is S.RESERVED and len(world.beads.all()) == 1
    world.task.lane = lane
    world.tick()
    assert world.requests[1].cancel_seen_at is None
    assert world.requests[1].state is not S.RESERVED and len(world.beads.all()) == 2


def test_a_canceled_redo_leaves_the_finished_run_alone(world: World) -> None:
    _redo_under_way(world)
    note = world.note
    world.cancel_task()
    for _ in range(3):
        world.tick()
    assert [row.state for row in world.requests] == [S.REVIEW, S.DROPPED]
    assert world.requests[1].reason == TASK_CANCELED
    assert world.note == note and world.bead.resolution == "done"
    assert world.sase.cancels == [] and len(world.beads.all()) == 1


# --------------------------------------------------------------------------- #
# A crash at each step
# --------------------------------------------------------------------------- #


def _ready_to_cancel(world: World) -> None:
    world.running()
    world.cancel_task()
    world.tick()
    world.tick()


def test_a_crash_after_the_bead_closed_resumes_the_stop(world: World) -> None:
    _ready_to_cancel(world)
    world.sase.crash_next = True
    with pytest.raises(Crash):
        world.tick()
    assert world.bead.resolution == "canceled"
    assert world.request.bead_settled == CANCELING
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")
    world.tick()
    world.assert_dropped()


def test_a_crash_before_the_note_is_written_resumes_there(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_to_cancel(world)
    with monkeypatch.context() as patched:

        def die(**_kwargs: Any) -> Any:
            raise Crash

        patched.setattr(world.vault, "dispatch_update", die)
        with pytest.raises(Crash):
            world.tick()
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")
    world.tick()
    world.assert_dropped()


def test_a_crash_after_the_note_is_written_resumes_there(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_to_cancel(world)
    write = world.vault.dispatch_update
    with monkeypatch.context() as patched:

        def write_and_die(**kwargs: Any) -> Any:
            write(**kwargs)
            raise Crash

        patched.setattr(world.vault, "dispatch_update", write_and_die)
        with pytest.raises(Crash):
            world.tick()
    assert world.note == ("dropped", TASK_CANCELED)
    assert world.request.state is S.LAUNCHED
    world.tick()
    world.assert_dropped()


@pytest.mark.parametrize("sase_is_busy", [False, True])
def test_a_crash_before_the_request_ends_resumes_there(
    world: World, monkeypatch: pytest.MonkeyPatch, sase_is_busy: bool
) -> None:
    """The card reactions see a dropped card too, and they end it the same way."""
    _ready_to_cancel(world)
    with monkeypatch.context() as patched:

        def die(*_args: Any, **_kwargs: Any) -> Any:
            raise Crash

        patched.setattr(Ledger, "transition", die)
        with pytest.raises(Crash):
            world.tick()
    assert world.request.note_state == "dropped"
    assert world.request.state is S.LAUNCHED
    world.sase.fail_next = sase_is_busy
    world.tick()
    assert (world.request.state, world.request.reason) == (S.DROPPED, TASK_CANCELED)
    assert world.note == ("dropped", TASK_CANCELED) and world.failures() == []


@pytest.mark.parametrize("trouble", ["sase", "bob"])
def test_a_failure_at_any_step_is_tried_again(world: World, trouble: str) -> None:
    _ready_to_cancel(world)
    if trouble == "sase":
        world.sase.fail_next = True
    else:
        world.vault.fail_next["update"] = "lock_busy"
    result = world.tick()
    assert result.counts["deferred"] >= 1
    assert world.request.state is S.LAUNCHED
    world.tick()
    world.assert_dropped()


def test_an_older_runs_card_is_not_written(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bob says that the note belongs to a newer run by now."""
    _ready_to_cancel(world)
    with monkeypatch.context() as patched:
        patched.setitem(world.vault.claims[BEAD], "request", "a-newer-run")
        assert world.tick().counts["deferred"] >= 1
        assert world.request.state is S.LAUNCHED
    world.tick()
    world.assert_dropped()


def test_a_host_that_may_not_write_the_vault_decides_nothing(world: World) -> None:
    _ready_to_cancel(world)
    world.vault.writer_ok = False
    assert world.tick(clean=False).outcome != "ok"
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")
    world.vault.writer_ok = True
    world.tick()
    world.assert_dropped()


def test_a_card_that_is_gone_does_not_keep_the_request_open(world: World) -> None:
    _ready_to_cancel(world)
    world.vault.fail_next["update"] = "agent_note_missing"
    world.tick()
    assert (world.request.state, world.request.reason) == (S.DROPPED, TASK_CANCELED)


# --------------------------------------------------------------------------- #
# What is left, and what the note says
# --------------------------------------------------------------------------- #


def test_the_card_waits_until_no_agent_is_left(world: World) -> None:
    world.running()
    world.sase.rounds[BEAD] = 3
    world.cancel_task()
    for _ in range(2):
        world.tick()
    for _ in range(2):
        result = world.tick()
        assert result.counts["canceling"] == 1
        assert world.request.state is S.LAUNCHED and world.note == ("running", "")
        assert world.bead.resolution == "canceled"
    world.tick()
    world.assert_dropped()


def test_a_killed_agent_never_reads_as_failed_while_others_are_left(
    world: World,
) -> None:
    world.running()
    world.sase.rounds[BEAD] = 3
    world.cancel_task()
    for _ in range(3):
        world.tick()
    world.kill_agent()  # The first one is gone, the rest are not.
    world.tick()
    assert world.failures() == [] and world.note == ("running", "")
    world.tick()
    world.assert_dropped()


def test_an_agent_killed_by_hand_while_the_cancel_waits_is_not_a_failure(
    world: World,
) -> None:
    world.running()
    world.cancel_task()
    world.tick()
    world.kill_agent()
    world.tick()
    assert world.failures() == [] and world.request.state is S.LAUNCHED
    world.tick()
    world.assert_dropped()


def test_a_run_that_failed_counts_as_failed_once_the_task_reopens(
    world: World,
) -> None:
    world.running()
    world.cancel_task()
    world.tick()
    world.kill_agent()
    world.tick()
    world.reopen_task()
    world.tick()
    assert world.request.state is S.FAILED and world.note[0] == "failed"


@pytest.mark.parametrize(
    ("commits", "reason"), [(1, "1 commit landed"), (3, "3 commits landed")]
)
def test_work_that_landed_first_is_what_the_card_says(
    world: World, commits: int, reason: str
) -> None:
    world.running()
    world.sase.commits[BEAD] = commits
    world.cancel_task()
    for _ in range(3):
        world.tick()
    world.assert_dropped(reason)


def test_a_bead_its_agent_closed_first_keeps_its_result(world: World) -> None:
    world.running()
    world.cancel_task()
    world.tick()
    world.beads.close_done(BEAD)
    world.beads.get(BEAD).return_record = BeadReturnFacts(
        outcome="done", summary="Watered", verify="Look", evidence=("abc1234",)
    )
    world.tick()
    world.tick()
    assert world.sase.cancels == [(BEAD, BEAD_REASON)]
    assert world.request.bead_settled == FINISHED
    assert world.bead.resolution == "done" and world.note[0] != "dropped"
    world.tick()
    assert len(world.sase.cancels) == 1  # Settled: nobody asks again.
    # Opened and canceled again, the task gets a new wait.
    world.reopen_task()
    world.tick()
    assert world.request.bead_settled is None
    assert world.request.cancel_seen_at is None


def test_a_card_dropped_by_hand_stops_nobody(world: World) -> None:
    world.running()
    world.cancel_task()
    world.vault.set_note_state(BEAD, "dropped")
    for _ in range(4):
        world.tick()
    assert world.request.state is S.DROPPED
    assert world.sase.cancels == [] and world.bead.status == "in_progress"


# --------------------------------------------------------------------------- #
# Plans and research
# --------------------------------------------------------------------------- #


def _planned(world: World) -> StoredBead:
    """A plan whose child epic is under way."""
    world.block |= {"enforcement": {"enabled": True}, "modes": {"plan": True}}
    world.gated(sase_block=present_block("#plan\n"))
    assert world.request.mode == "plan"
    assert world.answer() == GateOutcome("ok", "launched 1")
    world.beads.set_status(BEAD, "in_progress", assignee=BEAD)
    epic = StoredBead(
        id=f"{BEAD}.1",
        title="Synthetic epic",
        description="",
        external_ref="synthetic:epic",
        fields={},
        size="large",
        issue_type="plan",
        parent_id=BEAD,
    )
    world.beads.seed(BOB_CLI, epic)
    world.host_completion.seed(f"{epic.id}.land", "running")
    world.tick()
    assert world.request.state is S.LAUNCHED
    return epic


def test_a_canceled_child_epic_never_reads_as_failed(world: World) -> None:
    epic = _planned(world)
    before = world.note
    world.sase.rounds[BEAD] = 2
    world.cancel_task()
    for _ in range(3):
        world.tick()
    assert (epic.status, epic.resolution) == ("closed", "canceled")
    assert world.note == before and world.failures() == []
    world.tick()
    world.assert_dropped()
    assert world.vault.claims[BEAD].get("progress") is None


def _seed_swarm(world: World, verdict: str, **facts: Any) -> None:
    clan = f"research.{BEAD}"
    lead = f"{clan}.final"
    world.beads.get(BEAD).assignee = lead
    world.agents.seed(lead, is_live=verdict == "running", outcome=verdict)
    record = HostCompletionRecord(verdict=verdict, host="athena", **facts)
    world.research_clan.seed_clan(
        clan, lead_name=lead, lead=record, researchers={f"{clan}.cld": record}
    )


def _researched(world: World) -> None:
    """A research swarm at work."""
    world.block |= {"enforcement": {"enabled": True}, "modes": {"research": True}}
    world.gated()
    assert world.answer() == GateOutcome("ok", "launched 1")
    # Intake knows a swarm by a macro that not every sase here has installed.
    ledger = world.ledger()
    ledger._conn.execute("UPDATE requests SET mode = 'research'")
    ledger.close()
    world.beads.set_status(BEAD, "in_progress")
    _seed_swarm(world, "running")
    world.tick()
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")


def test_a_canceled_swarm_never_reads_as_failed(world: World) -> None:
    _researched(world)
    world.sase.rounds[BEAD] = 2
    world.cancel_task()
    for _ in range(3):
        world.tick()
    _seed_swarm(world, "failed", outcome="killed")
    world.sase.rounds[BEAD] = 2
    world.tick()
    assert world.note == ("running", "") and world.failures() == []
    world.tick()
    world.assert_dropped()


# --------------------------------------------------------------------------- #
# A bead that a person canceled in SASE
# --------------------------------------------------------------------------- #


def test_a_bead_canceled_in_sase_drops_the_card_and_leaves_the_task(
    world: World,
) -> None:
    world.running()
    task = replace(world.task)
    world.sase.close(BOB_CLI, BEAD)
    world.tick()
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")
    world.sase.stop(BEAD)
    world.tick()
    world.assert_dropped(BEAD_CANCELED)
    assert world.sase.cancels == [] and world.task == task


def test_commits_of_a_bead_canceled_in_sase_show_too(world: World) -> None:
    world.running()
    world.sase.commits[BEAD] = 1
    world.sase.close(BOB_CLI, BEAD)
    world.sase.stop(BEAD)
    world.tick()
    world.assert_dropped("1 commit landed")


def test_a_killed_agent_waits_for_the_answer_about_its_bead(world: World) -> None:
    """SASE stopped the agent, but a look at the rest failed. That is no failure."""
    world.running()
    world.sase.close(BOB_CLI, BEAD)
    world.sase.stop(BEAD)
    world.sase.fail_next = True
    world.tick()
    assert world.failures() == [] and world.request.state is S.LAUNCHED
    world.tick()
    world.assert_dropped(BEAD_CANCELED)


MODES = ("direct", "enforced", "plan", "research")


def _ended_badly(world: World, mode: str) -> None:
    """The work of one mode ends the way it does when somebody kills it."""
    if mode == "plan":
        epic = _planned(world)
        epic.status, epic.resolution = "closed", "canceled"
    elif mode == "research":
        _researched(world)
        _seed_swarm(world, "failed", outcome="killed")
    else:
        if mode == "enforced":
            world.block["enforcement"] = {"enabled": True}
            world.host_completion.seed(BEAD, "running")
        world.running()
        world.sase.stop(BEAD)
        world.host_completion.seed(BEAD, "failed", outcome="killed")


@pytest.mark.parametrize("mode", MODES)
def test_a_cancel_newer_than_the_bead_that_harvest_read_is_no_failure(
    world: World, mode: str
) -> None:
    """The run is over, but this machine's bead store still says that it is open."""
    _ended_badly(world, mode)
    world.sase.by_person.add(BEAD)
    world.sase.fail_next = True
    world.tick()  # SASE cannot say why it ended, so nothing is decided yet.
    assert world.request.state is S.LAUNCHED and world.failures() == []
    world.tick()
    assert world.bead.status == "in_progress"
    assert (world.request.state, world.request.reason) == (S.DROPPED, BEAD_CANCELED)
    assert world.note == ("dropped", BEAD_CANCELED) and world.failures() == []


@pytest.mark.parametrize("mode", MODES)
def test_the_same_end_without_a_cancel_is_a_failure(world: World, mode: str) -> None:
    _ended_badly(world, mode)
    world.tick()
    assert world.request.state is S.FAILED and world.note[0] == "failed"


def test_an_agent_that_canceled_its_own_bead_is_no_persons_cancel(
    world: World,
) -> None:
    world.running()
    world.beads.close_done(BEAD, resolution="canceled")
    world.tick()
    assert world.sase.inspects == [BEAD]
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")
    # Harvest's own rule for a canceled bead applies once the agent has ended.
    world.kill_agent()
    world.tick()
    assert world.request.state is not S.LAUNCHED and world.sase.cancels == []


# --------------------------------------------------------------------------- #
# An older sase
# --------------------------------------------------------------------------- #


def test_an_older_sase_lets_the_agent_of_a_canceled_task_finish(world: World) -> None:
    world.sase.available = False
    world.running()
    world.cancel_task()
    for _ in range(5):
        world.tick()
    assert world.sase.cancels == [] and world.request.cancel_seen_at is None
    assert world.request.state is S.LAUNCHED and world.note == ("running", "")
    world.kill_agent()
    world.tick()
    assert world.request.state is S.FAILED


def test_an_older_sase_drops_a_canceled_task_before_launch_at_once(
    world: World,
) -> None:
    world.sase.available = False
    world.gated()
    world.cancel_task()
    world.tick()
    assert (world.request.state, world.request.reason) == (S.DROPPED, TASK_CLOSED)
    assert world.sase.cancels == []


def test_a_sase_that_can_no_longer_stop_anyone_frees_the_request(world: World) -> None:
    """After a downgrade a waiting request goes back to today's behavior."""
    world.gated()
    world.cancel_task()
    world.tick()
    world.sase.available = False
    world.tick()
    assert (world.request.state, world.request.reason) == (S.DROPPED, TASK_CLOSED)


# --------------------------------------------------------------------------- #
# The stage by itself
# --------------------------------------------------------------------------- #


@pytest.fixture
def desk(world: World) -> Iterator[CancelDesk]:
    ledger = world.ledger()
    yield CancelDesk(ledger=ledger, bob=world.vault, sase=world.sase)
    ledger.close()


def test_an_unfinished_claim_belongs_to_its_worker(
    world: World, desk: CancelDesk
) -> None:
    world.gated()
    desk.ledger._conn.execute("UPDATE requests SET claim_source = 'cli'")
    world.cancel_task()
    assert desk.run() == {}
    assert world.request.cancel_seen_at is None


def test_a_claimed_run_is_canceled_like_a_launched_one(world: World) -> None:
    world.running()
    ledger = world.ledger()
    ledger._conn.execute("UPDATE requests SET claim_source = 'cli'")
    ledger.close()
    world.cancel_task()
    for _ in range(3):
        world.tick()
    world.assert_dropped()


def test_unreadable_notes_decide_nothing(
    world: World, desk: CancelDesk, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.gated()
    world.cancel_task()

    def refuse() -> Any:
        raise world.vault._error("list", "io_error", "injected", exit=1)

    monkeypatch.setattr(world.vault, "list_agents", refuse)
    assert desk.run() == {"deferred": 1}
    assert world.request.cancel_seen_at is None


def test_a_slow_stage_leaves_the_rest_to_the_next_tick(
    world: World, desk: CancelDesk
) -> None:
    world.gated()
    world.cancel_task()
    times = iter((0.0, STAGE_SECONDS))
    desk.monotonic = lambda: next(times)
    assert desk.run() == {}
    assert world.request.cancel_seen_at is None


def test_a_slow_cancel_never_keeps_a_new_one_waiting(
    world: World, desk: CancelDesk
) -> None:
    world.gated()
    old = world.request
    world.vault.add("bob.md", tagged("Mow the lawn"))
    for _ in range(2):
        world.tick()
    new = next(row for row in world.requests if row.request_id != old.request_id)
    desk.ledger.annotate(
        old.request_id,
        expect=old.state,
        cancel_seen_at=NOON,
        bead_settled=CANCELING,
    )
    for task in world.vault.notes["bob.md"]:
        task.lane = "cancelled"
    times = iter((0.0, 0.0, STAGE_SECONDS))
    desk.monotonic = lambda: next(times)
    assert desk.run() == {"cancel_seen": 1}
    found = desk.ledger.request(new.request_id)
    assert found is not None and found.cancel_seen_at is not None


def test_the_sync_time_is_read_before_any_task(world: World) -> None:
    """Else a task could be older than the sync that is said to confirm it."""
    world.running()
    world.cancel_task()
    world.tick()
    world.vault.calls.clear()
    world.tick()
    kinds = [call[:2] for call in world.vault.calls]
    assert kinds.index(("vault-sync", "status")) < kinds.index(("requests", "--task"))


def test_a_cancel_asks_for_the_sync_time_only_while_it_is_waiting(world: World) -> None:
    world.running()
    world.vault.calls.clear()
    world.tick()
    assert world.vault.calls.count(("vault-sync", "status")) == 1  # intake's own
    world.block["dispatch"]["enabled"] = False
    world.vault.calls.clear()
    world.tick()
    assert ("vault-sync", "status") not in world.vault.calls


def test_the_gate_command_builds_its_own_desk(world: World) -> None:
    """``sase bob gate`` runs outside a tick and must honor the wait as well."""
    world.gated()
    world.cancel_task()
    world.tick()
    assert world.answer().detail == "launched 0; queued 1 for the next ticks"
    assert world.launcher.submits == [] and world.request.state is not S.HELD


@pytest.mark.parametrize("cancel", [False, True])
def test_an_interrupted_draft_is_recovered_with_intake_off_then_reopens(
    world: World, cancel: bool
) -> None:
    _reserved(world)
    world.beads.crash_after_create = True
    world.tick(stages=(DRAFT,))
    assert world.request.bead_id is None and world.bead.status == "open"
    world.block["dispatch"]["enabled"] = False
    if cancel:
        world.cancel_task()
    else:
        world.task.closed = True
    for _ in range(4):
        world.tick()
    assert world.request.never_claimed and world.request.bead_id == BEAD
    assert world.bead.resolution == "canceled"
    assert world.sase.cancels == ([(BEAD, BEAD_REASON)] if cancel else [])
    world.block["dispatch"]["enabled"] = True
    world.task.closed = False
    world.reopen_task()
    for _ in range(3):
        world.tick()
    assert world.requests[1].state is S.GATED and world.task.row is None


# --------------------------------------------------------------------------- #
# What the short lane takes from the last full scan
# --------------------------------------------------------------------------- #


def _lane(world: World, **options: Any) -> TickResult:
    """The cancels stage as the lane runs it, 20 seconds and a sync later."""
    world.now += timedelta(seconds=20)
    world.vault.synced_at = world.now - timedelta(seconds=5)
    world.beads.ops.clear()
    clients = Clients(
        bob=world.vault,
        directory=world.directory,
        beads=world.beads,
        gates=world.gates,
        launcher=world.launcher,
        agents=world.agents,
        notifier=world.notifier,
        admission=world.admission,
        cancels=world.sase,
    )
    options = {"trust_unlinked": True} | options
    result = run_pass(
        world.config, clients, stages=(CANCELS,), clock=world.clock, **options
    )
    assert result.errors == ()
    return result


def _reads(world: World) -> int:
    return sum(op[0] == "bead" for op in world.beads.ops)


def _meta(world: World, value: str | None = None) -> str | None:
    """What the ledger keeps about runs without a link, after setting it."""
    ledger = world.ledger()
    try:
        if value is not None:
            ledger.set_meta(UNLINKED_KEY, value)
        return ledger.get_meta(UNLINKED_KEY)
    finally:
        ledger.close()


def _known(world: World) -> set[tuple[str, str, str]]:
    ledger = world.ledger()
    try:
        return set(load_unlinked(ledger))
    finally:
        ledger.close()


def test_the_lane_reads_no_bead_of_a_run_known_to_have_no_link(world: World) -> None:
    request = world.running()
    world.tick()
    assert _known(world) == {(request.request_id, BOB_CLI, BEAD)}
    _lane(world)
    assert _reads(world) == 0
    _lane(world, trust_unlinked=False)  # as in the tick
    assert _reads(world) == 1


@pytest.mark.parametrize(
    "value",
    ["", "{", "null", "7", '{"a": 1}', "[1]", '[["a", "b"]]', '[["a", 1, "c"]]', "[]"],
)
def test_the_lane_looks_when_it_cannot_tell(world: World, value: str) -> None:
    world.running()
    world.tick()
    _meta(world, value)
    assert _known(world) == set()
    _lane(world)
    assert _reads(world) == 1
    # Only a full scan says so again.
    assert _meta(world) == value
    world.tick()
    assert len(_known(world)) == 1


def test_another_generation_is_looked_up(world: World) -> None:
    request = world.running()
    world.tick()
    _meta(world, f'[["an-older-request", "{BOB_CLI}", "{BEAD}"]]')
    _lane(world)
    assert _reads(world) == 1
    world.tick()
    assert _known(world) == {(request.request_id, BOB_CLI, BEAD)}


def test_an_older_sase_or_another_run_proves_no_missing_link(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.running()
    world.bead.external_ref = "bob:req:another"
    world.tick(stages=(CANCELS,))
    assert _known(world) == set()
    world.bead.external_ref = world.request.external_ref
    monkeypatch.setattr("bob_sase.cancel.bead_attach_available", lambda: False)
    world.tick(stages=(CANCELS,))
    assert _known(world) == set()


def test_a_scan_that_runs_out_of_time_keeps_what_was_known(
    world: World, desk: CancelDesk
) -> None:
    world.running()
    world.tick()
    known = _known(world)
    desk.beads = world.beads
    times = iter((0.0, STAGE_SECONDS))
    desk.monotonic = lambda: next(times)
    desk.run()
    assert known and _known(world) == known


def test_the_lane_stops_a_linked_run_that_is_canceled_between_two_ticks(
    world: World,
) -> None:
    """Its first pass marks the stop, and the second keeps the reason for it."""
    world.running()
    _link(world)
    world.tick()
    assert _known(world) == set()
    world.sase.close(BOB_CLI, TARGET)
    world.sase.rounds[BEAD] = 2
    _lane(world)
    assert world.request.bead_settled == CANCELING
    _lane(world)
    reason = f"{TARGET} was canceled"
    world.assert_dropped(reason)
    assert world.sase.cancels == [(BEAD, reason)] * 2


def test_a_stop_under_way_is_looked_up_even_if_the_run_was_known(world: World) -> None:
    world.running()
    world.tick()
    ledger = world.ledger()
    ledger.annotate(
        world.request.request_id,
        expect=S.LAUNCHED,
        cancel_seen_at=world.now,
        bead_settled=CANCELING,
    )
    ledger.close()
    world.sase.rounds[BEAD] = 2
    _lane(world)
    assert _reads(world) >= 1


def test_the_lane_withdraws_a_gate_whose_target_is_canceled(world: World) -> None:
    world.gated()
    _link(world)
    world.tick(stages=(CANCELS,))
    world.sase.close(BOB_CLI, TARGET)
    _lane(world)
    world.assert_dropped(f"{TARGET} was canceled")


def test_the_lane_still_settles_a_canceled_task(world: World) -> None:
    world.running()
    world.tick()
    world.cancel_task()
    assert _lane(world).counts["cancel_seen"] == 1
    assert _reads(world) == 0
    world.now += SETTLE
    assert _lane(world).counts["canceled"] == 1
    world.assert_dropped()
