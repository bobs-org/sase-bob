"""Logged runs: the owner stops what is left, settles the note, and ends the request.

Like the tests of canceled tasks, most of these run whole ticks, a minute apart. The
point is that one stage finishes a logged run and all the others leave it alone.
"""

from __future__ import annotations

import copy
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase import sase_api
from bob_sase.cancel import (
    CANCELING,
    FINISHED,
    STAGE_SECONDS,
    STOPS_KEY,
    CancelDesk,
    Stop,
)
from bob_sase.enforcement import REASON_NO_RETURN
from bob_sase.harvest import dispatch_status
from bob_sase.health import _logged_runs_check, _stopping_check
from bob_sase.ledger import Ledger, LedgerError, LedgerState, Request, ledger_path
from bob_sase.ledger.schema import MIGRATIONS, migrate, schema_version
from bob_sase.logged_runs import LOG_REASON, LogDesk
from bob_sase.sase_api import BeadReturnFacts, HostCompletionRecord, WorksOn
from bob_sase.tick import REACTIONS
from fakes.fake_cancels import Crash
from fakes.fake_vault import calls_of
from fakes.tick_world import BEAD, BOB_CLI, World
from tests.test_for_bead import _bead
from tests.test_lane import LaneWorld

S = LedgerState
REASON = "why it ended"

#: Each ledger state a logged run can have, with the state of its note. A run that waits
#: for an answer is still open in the ledger.
STATES = {
    S.LAUNCHED: "needs_you",
    S.REVIEW: "review",
    S.REVIEW_THIN: "review_thin",
    S.DECLINED: "declined",
    S.FAILED: "failed",
    S.DROPPED: "dropped",
}


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setattr(sase_api, "task_updates_available", lambda: True)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _ended(
    world: World,
    state: LedgerState = S.FAILED,
    bead: str = "open",
    reason: str = REASON,
) -> None:
    """A run that got as far as ``state``, whose agent is gone."""
    if not world.requests:
        world.running()
    world.finish_agent()
    ledger = world.ledger()
    try:
        row = world.request
        if state is not S.LAUNCHED:
            ledger.transition(row.request_id, expect=row.state, to=state, reason=reason)
        note = {"note_state": STATES[state], "note_reason": reason}
        ledger.annotate(row.request_id, expect=state, **note)
        if state is S.DROPPED:  # As the card's Drop leaves it.
            ledger.annotate(row.request_id, expect=state, bead_settled="left_open")
    finally:
        ledger.close()
    world.vault.set_note_state(BEAD, STATES[state], reason)
    if bead == "done":
        world.bead.status, world.bead.resolution = "closed", "done"
    elif bead == "canceled":
        world.sase.close(BOB_CLI, BEAD)
    elif bead == "canceled by its agent":
        world.bead.status, world.bead.resolution = "closed", "canceled"


def _assert_settled(world: World, bead_settled: str = "closed") -> None:
    note = world.vault.claims[BEAD]
    assert (note["state"], note["reason"]) == ("dropped", REASON)
    assert note["log_settled_at"]
    assert world.request.state is S.DROPPED and world.request.reason == REASON
    assert world.request.bead_settled == bead_settled


def _assert_waits(world: World) -> None:
    assert "log_settled_at" not in world.vault.claims[BEAD]
    assert world.request.bead_settled == CANCELING


# --------------------------------------------------------------------------- #
# Every state
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("state", STATES)
def test_an_open_bead_is_canceled_and_the_run_settled(
    world: World, state: LedgerState
) -> None:
    _ended(world, state)
    world.vault.log_run(BEAD)
    result = world.tick()
    assert result.counts["log_settled"] == 1 and result.outcome == "ok"
    assert world.sase.cancels == [(BEAD, LOG_REASON)]
    assert (world.bead.status, world.bead.resolution) == ("closed", "canceled")
    _assert_settled(world)
    assert world.vault.claims[BEAD]["logged_state"] == STATES[state]

    writes = len(calls_of(world.vault, "update"))
    assert "log_settled" not in world.tick().counts
    assert len(calls_of(world.vault, "update")) == writes
    assert len(world.sase.cancels) == 1


@pytest.mark.parametrize("state", STATES)
def test_a_done_bead_keeps_its_result(world: World, state: LedgerState) -> None:
    _ended(world, state, "done")
    world.vault.log_run(BEAD)
    world.tick()
    assert world.sase.cancels == [] and world.bead.resolution == "done"
    _assert_settled(world, FINISHED)


@pytest.mark.parametrize("bead", ["canceled", "canceled by its agent"])
@pytest.mark.parametrize("state", STATES)
def test_a_canceled_bead_settles_too(
    world: World, state: LedgerState, bead: str
) -> None:
    _ended(world, state, bead)
    world.vault.log_run(BEAD)
    world.tick()
    _assert_settled(world)
    assert world.bead.close_reason != LOG_REASON


def test_what_the_run_returned_stays_on_the_note(world: World) -> None:
    world.running()
    world.finish_agent()
    world.bead.status, world.bead.resolution = "closed", "done"
    world.tick()
    assert world.note[0] in ("review", "review_thin")
    before = copy.deepcopy(world.vault.claims[BEAD])
    world.vault.log_run(BEAD)
    world.tick()
    after = world.vault.claims[BEAD]
    assert after["state"] == "dropped" and after["log_settled_at"]
    assert after["facts"] == before["facts"] and after["reason"] == before["reason"]
    # An update without these leaves what bob has.
    assert not {"outcome", "summary", "verify", "evidence"} & set(after["return"])


def test_a_note_says_what_became_of_the_bead_the_run_worked_on(world: World) -> None:
    world.running()
    target = _bead("bob-cli-bug", dependencies=[("bob-cli-bug", BEAD)])
    world.beads.stores[BOB_CLI].append(target)
    world.bead.works_on = WorksOn("bob-cli-bug", "when_done")
    _ended(world)
    world.vault.log_run(BEAD)
    world.tick()
    _assert_settled(world)
    assert target.status == "open"
    assert world.vault.claims[BEAD]["for_bead_state"] == "open"


# --------------------------------------------------------------------------- #
# Agents that are left
# --------------------------------------------------------------------------- #


def test_a_failed_run_is_stopped_over_several_ticks(world: World) -> None:
    _ended(world)
    world.sase.rounds[BEAD] = 3
    world.vault.log_run(BEAD)
    for _ in range(2):
        assert world.tick().counts["canceling"] == 1
        _assert_waits(world)
        assert world.note == ("failed", REASON) and world.request.state is S.FAILED
    world.tick()
    _assert_settled(world)
    assert len(world.sase.cancels) == 3


@pytest.mark.parametrize("trouble", ["live", "unreadable"])
def test_a_done_bead_waits_for_its_agent(world: World, trouble: str) -> None:
    _ended(world, S.REVIEW, "done")
    if trouble == "live":
        world.agents.seed(BEAD, is_live=True, artifacts_dir=world.artifacts)
    else:
        world.agents.unavailable = True
    world.vault.log_run(BEAD)
    for _ in range(2):
        world.tick()
        _assert_waits(world)
    world.agents.unavailable = False
    world.finish_agent()
    world.tick()
    _assert_settled(world, FINISHED)


@pytest.mark.parametrize("member", ["final", "linker", "cld", "plan"])
def test_a_done_swarm_waits_for_each_member(world: World, member: str) -> None:
    _ended(world, S.REVIEW, "done")
    ledger = world.ledger()
    ledger._conn.execute("UPDATE requests SET mode = 'research'")
    ledger.close()
    done = HostCompletionRecord(verdict="done")
    world.research_clan.seed_clan(
        BEAD,
        lead_name=f"{BEAD}.final",
        lead=done,
        linker_name=f"{BEAD}.linker",
        linker=done,
        researchers={f"{BEAD}.cld": done},
    )
    world.agents.seed(f"{BEAD}.{member}", is_live=True)
    world.vault.log_run(BEAD)
    world.tick()
    _assert_waits(world)
    world.agents.seed(f"{BEAD}.{member}", is_done=True)
    world.tick()
    _assert_settled(world, FINISHED)


def test_a_done_bead_waits_for_the_epic_that_its_plan_became(world: World) -> None:
    _ended(world, S.REVIEW, "done")
    epic = _bead(f"{BEAD}.1", issue_type="plan", parent_id=BEAD)
    world.beads.stores[BOB_CLI].append(epic)
    world.agents.seed(f"{BEAD}.1.land", is_live=True)
    world.vault.log_run(BEAD)
    world.tick()
    _assert_waits(world)
    world.agents.seed(f"{BEAD}.1.land", is_done=True)
    world.tick()
    _assert_settled(world, FINISHED)


def test_a_bead_that_its_agent_closes_first_keeps_its_result(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stage read the bead as open, and the store knows better."""
    _ended(world)
    world.vault.log_run(BEAD)
    cancel = world.sase.cancel

    def closed_first(*args: Any, **options: Any) -> Any:
        world.bead.status, world.bead.resolution = "closed", "done"
        return cancel(*args, **options)

    monkeypatch.setattr(world.sase, "cancel", closed_first)
    world.tick()
    assert world.bead.resolution == "done"
    _assert_settled(world, FINISHED)


# --------------------------------------------------------------------------- #
# Everything else leaves it alone
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("state", STATES)
def test_no_stage_touches_a_run_that_cannot_be_settled_yet(
    world: World, state: LedgerState
) -> None:
    """The agent answers late, the task is edited, and this sase can stop nobody."""
    _ended(world, state)
    world.sase.available = False
    world.vault.log_run(BEAD)
    before = copy.deepcopy(world.vault.claims[BEAD])
    fields = dict(world.bead.fields)
    world.task.title = "Water the plants twice"
    for _ in range(4):
        world.tick()
    assert world.vault.claims[BEAD] == before
    assert world.bead.status == "in_progress" and world.bead.fields == fields
    assert world.request.state is state and world.request.bead_settled == CANCELING
    assert calls_of(world.vault, "task_changes") == []
    assert world.notifier.posts == []

    world.sase.available = True
    world.tick()
    _assert_settled(world)


def _return_late(world: World) -> None:
    """The agent of a failed card lands its work after all."""
    world.finish_agent()
    world.host_completion.seed(BEAD, "settled", recovery="none")
    world.bead.return_record = BeadReturnFacts("done", "Watered", "Look", ("abc1234",))
    world.bead.status, world.bead.resolution = "closed", "done"


def test_a_late_answer_does_not_turn_a_logged_failure_into_a_review(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Logged after harvest read the notes, and before it writes."""
    _ended(world, S.FAILED, reason=REASON_NO_RETURN)
    show = world.vault.show_agent

    def logged_now(stem: str) -> Any:
        if "logged_at" not in world.vault.claims[BEAD]:
            world.vault.log_run(BEAD)
        return show(stem)

    monkeypatch.setattr(world.vault, "show_agent", logged_now)
    _return_late(world)
    world.tick()
    assert "logged_at" in world.vault.claims[BEAD]
    assert world.note == ("failed", REASON_NO_RETURN)
    assert world.request.state is S.FAILED
    world.tick()
    assert world.note == ("dropped", REASON_NO_RETURN)
    assert world.vault.claims[BEAD]["logged_state"] == "failed"


def test_the_same_answer_without_the_log_is_a_review(world: World) -> None:
    _ended(world, S.FAILED, reason=REASON_NO_RETURN)
    _return_late(world)
    world.tick()
    assert world.note[0] in ("review", "review_thin")


def test_a_run_logged_during_a_tick_is_no_card_drop(world: World) -> None:
    """Reactions would leave the bead open, for good."""
    _ended(world)
    world.vault.set_note_state(BEAD, "dropped", REASON)
    world.vault.log_run(BEAD)
    world.tick(stages=[REACTIONS])
    assert world.request.state is S.FAILED and world.request.bead_settled is None
    world.tick()
    _assert_settled(world)


def test_with_an_older_bob_a_drop_is_what_it_was(world: World) -> None:
    _ended(world)
    world.vault.log_facts = False
    world.vault.set_note_state(BEAD, "dropped", REASON)
    world.vault.log_run(BEAD)
    world.tick()
    assert world.request.state is S.DROPPED
    assert world.request.bead_settled == "left_open"
    assert world.sase.cancels == [] and world.bead.status == "in_progress"
    assert "log_settled_at" not in world.vault.claims[BEAD]


# --------------------------------------------------------------------------- #
# Crashes and trouble
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("step", ["bead", "note", "annotate", "transition"])
def test_a_crash_at_any_step_is_finished_by_the_next_tick(
    world: World, monkeypatch: pytest.MonkeyPatch, state: LedgerState, step: str
) -> None:
    _ended(world, state)
    world.vault.log_run(BEAD)

    def crash(*_args: Any, **_options: Any) -> Any:
        raise Crash

    with monkeypatch.context() as patch:
        if step == "bead":
            world.sase.crash_next = True
        elif step == "note":
            patch.setattr(world.vault, "dispatch_update", crash)
        elif step == "transition":
            patch.setattr(Ledger, "transition", crash)
        else:
            patch.setattr(LogDesk, "_end", crash)
        if step == "transition" and state is S.DROPPED:
            world.tick()  # It has nothing to move.
        else:
            with pytest.raises(Crash):
                world.tick()
    world.tick()
    _assert_settled(world)
    assert (world.bead.status, world.bead.resolution) == ("closed", "canceled")
    writes = len(calls_of(world.vault, "update"))
    world.tick()
    assert len(calls_of(world.vault, "update")) == writes


@pytest.mark.parametrize("trouble", ["sase", "bob", "list"])
def test_a_failure_is_tried_again(
    world: World, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    _ended(world)
    world.vault.log_run(BEAD)
    with monkeypatch.context() as patch:
        if trouble == "sase":
            world.sase.fail_next = True
        elif trouble == "bob":
            world.vault.fail_next["update"] = "vault_busy"
        else:

            def refuse() -> Any:
                raise world.vault._error("list", "io_error", "injected", exit=1)

            patch.setattr(world.vault, "list_agents", refuse)
        assert world.tick().counts["deferred"]
    assert "log_settled_at" not in world.vault.claims[BEAD]
    assert world.request.state is S.FAILED
    world.tick()
    _assert_settled(world)


def test_a_host_that_may_not_write_settles_nothing(world: World) -> None:
    _ended(world, S.REVIEW, "done")
    world.vault.log_run(BEAD)
    world.vault.writer_ok = False
    assert world.tick(clean=False).outcome == "refused"
    _assert_waits(world)


def test_a_run_that_would_not_stop_never_keeps_a_new_one_waiting(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ended(world)
    world.sase.rounds[BEAD] = 9
    world.vault.log_run(BEAD)
    world.tick()
    row = world.request
    seen: list[str] = []
    ledger = world.ledger()
    try:
        cancels = CancelDesk(ledger, world.vault, world.sase, beads=world.beads)
        cancels.ends_at = cancels.monotonic() + STAGE_SECONDS
        desk = LogDesk(ledger, world.vault, world.beads, world.agents, cancels)

        def one(run: Any) -> bool:
            seen.append(run.note.stem)
            return True

        monkeypatch.setattr(desk, "_one", one)
        world.vault.claims["bob-cli-9"] = {
            **world.vault.claims[BEAD],
            "bead": "bob-cli-9",
            "request": "another",
            "logged_at": "2026-12-24T23:00:00+00:00",
        }
        desk.run()
        assert seen == ["bob-cli-9", BEAD]
        cancels.ends_at = cancels.monotonic()
        desk.run()
        assert len(seen) == 2
    finally:
        ledger.close()
    assert row.bead_settled == CANCELING


# --------------------------------------------------------------------------- #
# A run that this ledger does not know
# --------------------------------------------------------------------------- #


def _forget(world: World) -> None:
    ledger = world.ledger()
    ledger._conn.execute("PRAGMA foreign_keys = OFF")
    ledger._conn.execute("DELETE FROM requests")
    ledger.close()


@pytest.mark.parametrize("bead", ["open", "done"])
def test_a_missing_row_is_settled_from_the_bead(
    world: World, monkeypatch: pytest.MonkeyPatch, bead: str
) -> None:
    _ended(world, S.FAILED, bead)
    world.vault.log_run(BEAD)
    _forget(world)
    keys = frozenset({"gh_other", BOB_CLI})
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda _bead: keys)
    world.beads.stores.setdefault("gh_other", [])
    world.tick()
    assert world.requests == []
    assert world.note == ("dropped", REASON)
    assert world.vault.claims[BEAD]["log_settled_at"]
    assert world.bead.resolution == ("done" if bead == "done" else "canceled")
    assert calls_of(world.vault, "owns") == []


@pytest.mark.parametrize("why", ["no project", "no bead", "another run's bead"])
def test_the_doctor_names_a_run_whose_bead_nobody_finds(
    world: World, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    _ended(world)
    world.vault.log_run(BEAD)
    _forget(world)
    keys = frozenset() if why == "no project" else frozenset({BOB_CLI})
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda _bead: keys)
    ref = world.bead.external_ref
    kept = list(world.beads.stores[BOB_CLI])
    if why == "no bead":
        world.beads.stores[BOB_CLI].clear()
    elif why == "another run's bead":
        world.bead.external_ref = "bob:req:000000000000"
    for _ in range(2):
        world.tick()
    assert "log_settled_at" not in world.vault.claims[BEAD]
    assert world.sase.cancels == []
    status = dispatch_status(world.config)
    assert status.lost_runs == (BEAD,) and status.to_json()["lost_runs"] == 1
    check = _logged_runs_check(status.lost_runs)
    assert check.status == "warn" and BEAD in check.summary

    world.beads.stores[BOB_CLI][:] = kept
    world.bead.external_ref = ref
    found = frozenset({BOB_CLI})
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda _bead: found)
    world.tick()
    assert world.vault.claims[BEAD]["log_settled_at"]
    assert dispatch_status(world.config).lost_runs == ()
    assert _logged_runs_check(()).status == "ok"


def test_another_machines_run_is_left_to_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ended(world)
    world.vault.log_run(BEAD)
    _forget(world)
    world.vault.machines = ("athena", "apollo")
    world.vault.claims[BEAD]["dispatch_host"] = "apollo"
    monkeypatch.setattr(
        sase_api, "bead_project_keys", lambda _bead: frozenset({BOB_CLI})
    )
    for _ in range(2):
        world.tick()
    assert world.sase.cancels == [] and world.bead.status == "in_progress"
    assert "log_settled_at" not in world.vault.claims[BEAD]
    assert dispatch_status(world.config).lost_runs == ()
    assert calls_of(world.vault, "owns") == []


@pytest.mark.parametrize("verdict", ["missing", "null"])
@pytest.mark.parametrize("owned", [True, False])
def test_missing_and_null_verdicts_still_probe_ownership(
    world: World, monkeypatch: pytest.MonkeyPatch, verdict: str, owned: bool
) -> None:
    _ended(world)
    world.vault.log_run(BEAD)
    _forget(world)
    world.vault.machines = ("athena", "apollo")
    world.vault.claims[BEAD]["dispatch_host"] = "athena" if owned else "apollo"
    if verdict == "missing":
        world.vault.owner_facts = False
    else:
        list_agents = world.vault.list_agents

        def with_null_verdict() -> Any:
            listed = list_agents()
            return replace(
                listed,
                agents=tuple(
                    replace(note, owner=None, owned=None) for note in listed.agents
                ),
            )

        monkeypatch.setattr(world.vault, "list_agents", with_null_verdict)
    monkeypatch.setattr(
        sase_api, "bead_project_keys", lambda _bead: frozenset({BOB_CLI})
    )
    world.tick()
    assert len(calls_of(world.vault, "owns")) == 1
    if owned:
        assert world.note == ("dropped", REASON)
        assert world.vault.claims[BEAD]["log_settled_at"]
        assert world.bead.resolution == "canceled"
    else:
        assert world.sase.cancels == [] and world.bead.status == "in_progress"
        assert "log_settled_at" not in world.vault.claims[BEAD]
        assert dispatch_status(world.config).lost_runs == ()


@pytest.mark.parametrize("trouble", ["invalid_routing", "transient_error"])
def test_a_failed_ownership_probe_defers_settlement(
    world: World, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    _ended(world)
    world.vault.log_run(BEAD)
    _forget(world)
    if trouble == "invalid_routing":
        world.vault.invalid_routing = True
    else:
        world.vault.owner_facts = False
        world.vault.fail_next["owns"] = "vault_busy"
    monkeypatch.setattr(
        sase_api, "bead_project_keys", lambda _bead: frozenset({BOB_CLI})
    )
    result = world.tick()
    assert len(calls_of(world.vault, "owns")) == 1
    assert result.counts["deferred"] >= 1
    assert "log_settled_at" not in world.vault.claims[BEAD]
    assert world.bead.status == "in_progress"
    assert dispatch_status(world.config).lost_runs == ()

    world.vault.invalid_routing = False
    world.tick()
    assert world.note == ("dropped", REASON)
    assert world.vault.claims[BEAD]["log_settled_at"]
    assert world.bead.resolution == "canceled"


# --------------------------------------------------------------------------- #
# The doctor names a run that will not stop
# --------------------------------------------------------------------------- #


def _stopping(world: World, kind: str) -> datetime:
    """A stop that never ends, and when the first pass saw it."""
    if kind == "logged":
        _ended(world)
        world.vault.log_run(BEAD)
    else:
        world.running()
        world.cancel_task()
        for _ in range(2):  # Seen, and not confirmed yet.
            world.tick()
        assert world.request.bead_settled is None
    world.sase.rounds[BEAD] = 99
    world.tick()
    assert world.request.bead_settled == CANCELING
    assert world.request.is_terminal is (kind == "logged")
    return world.now


def _slow(world: World) -> tuple[Stop, ...]:
    return dispatch_status(world.config, clock=world.clock).slow_stops


@pytest.mark.parametrize("kind", ["logged", "canceled"])
def test_the_doctor_names_a_run_that_will_not_stop(world: World, kind: str) -> None:
    since = _stopping(world, kind)
    for minutes in (5, 15):
        world.now = since + timedelta(minutes=minutes)
        assert _slow(world) == ()
        assert _stopping_check(()).status == "ok"
    world.tick()  # 16 minutes, and still at it
    # A write that has nothing to do with the stop moves ``updated_at``.
    row = world.request
    with closing(world.ledger()) as ledger:
        ledger.annotate(row.request_id, expect=row.state, grant_state="retired")
    assert world.request.updated_at == world.now
    assert _slow(world) == (Stop(BEAD, since),)
    check = _stopping_check(_slow(world))
    assert (check.id, check.status) == ("dispatch.stopping", "warn")
    assert f"{BEAD} since {since:%Y-%m-%d %H:%M} UTC" in check.summary
    assert "bob_dispatch" in (check.hint or "")
    status = dispatch_status(world.config, clock=world.clock)
    assert status.stopping == () and "slow_stops" not in status.to_json()

    world.sase.rounds[BEAD] = 0
    world.tick()
    assert world.request.bead_settled == "closed" and _slow(world) == ()
    with closing(world.ledger()) as ledger:
        assert ledger.get_meta(STOPS_KEY) == "{}"


def test_a_stop_that_began_before_this_version_counts_from_its_first_sighting(
    world: World,
) -> None:
    _stopping(world, "logged")
    with closing(world.ledger()) as ledger:
        ledger.set_meta(STOPS_KEY, "not json")
    world.now += timedelta(hours=3)
    assert _slow(world) == ()  # No pass has seen it yet.
    world.tick()
    since = world.now
    world.now += timedelta(minutes=16)
    assert _slow(world) == (Stop(BEAD, since),)


def test_a_pass_that_learns_nothing_writes_no_times(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stopping(world, "logged")
    written: list[str] = []
    set_meta = Ledger.set_meta

    def spy(ledger: Ledger, key: str, value: str) -> None:
        written.append(key)
        set_meta(ledger, key, value)

    monkeypatch.setattr(Ledger, "set_meta", spy)
    world.tick()
    assert written and STOPS_KEY not in written


def test_a_look_never_makes_or_migrates_a_ledger(world: World) -> None:
    path = ledger_path()
    assert not path.exists()
    assert dispatch_status(world.config).counts == {}
    assert not path.exists()

    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        migrate(conn, MIGRATIONS[:4])
    before = path.read_bytes()
    status = dispatch_status(world.config)
    assert status.counts == {} and status.slow_stops == ()
    assert path.read_bytes() == before
    with closing(sqlite3.connect(path)) as conn:
        assert schema_version(conn) == 4


def test_a_ledger_that_cannot_be_read_is_not_an_empty_one(world: World) -> None:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("this is no database, and it is longer than a header " * 9)
    with pytest.raises(LedgerError):
        dispatch_status(world.config)


# --------------------------------------------------------------------------- #
# The short lane
# --------------------------------------------------------------------------- #


def _lane_world(tmp_path: Path) -> LaneWorld:
    world = LaneWorld(tmp_path)
    world.approved()
    world.gated_by_hand()
    world.answer()
    world.run_agent()
    world.tick()
    _ended(world)
    return world


def test_the_lane_settles_a_finished_run_in_one_pass(tmp_path: Path) -> None:
    world = _lane_world(tmp_path)
    world.vault.log_run(BEAD)
    result = world.lane()
    assert result.counts["log_settled"] == 1 and result.passes == 1
    _assert_settled(world)


def test_the_lane_follows_a_run_that_is_still_stopping(tmp_path: Path) -> None:
    world = _lane_world(tmp_path)
    world.sase.rounds[BEAD] = 3
    world.vault.log_run(BEAD)
    began = world.now
    assert world.lane().passes == 3
    assert world.now - began <= timedelta(seconds=10)
    _assert_settled(world)


def test_the_lane_leaves_a_run_that_will_not_stop_to_the_tick(tmp_path: Path) -> None:
    world = _lane_world(tmp_path)
    world.sase.rounds[BEAD] = 99
    world.vault.log_run(BEAD)
    assert world.lane().passes == 4
    row: Request = world.request
    assert row.bead_settled == CANCELING and row.state is S.FAILED
