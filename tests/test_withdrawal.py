"""Whole dispatch passes over interrupted intake, through the real on-disk ledger."""

from __future__ import annotations

from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.intake import CHANGED
from bob_sase.launch_gate import answer_gate
from bob_sase.ledger import LedgerState as S
from bob_sase.sase_api import FakeSaseBlockAnalyzer
from bob_sase.tick import CANCELS, CLAIM, DRAFT, INTAKE
from fakes.fake_vault import FakeVault, present_block, tagged, waits_on
from fakes.tick_world import BEAD, World

OLD = "%model:opus"
NEW = "%model:haiku"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setattr(
        "bob_sase.sase_api.SaseBlockAnalyzerImpl", FakeSaseBlockAnalyzer
    )
    world = World(tmp_path)
    world.tick()
    world.vault.add("bob.md", tagged("Water the plants", sase_block=present_block(OLD)))
    world.tick()
    world.tick(stages=(CANCELS, INTAKE, DRAFT))
    assert world.request.state is S.DRAFTED
    return world


def _legacy_hold(world: World, *, forget: bool = False) -> None:
    with closing(world.ledger()) as ledger:
        ledger.transition(
            world.request.request_id, expect=S.DRAFTED, to=S.HELD, reason=CHANGED
        )
        if forget:
            for obs in ledger.observations():
                ledger.forget(obs.id, expect=obs.state)


def _launch_new(world: World, block: str = NEW) -> None:
    world.tick()
    world.tick()
    first, new = world.requests
    assert first.never_claimed and first.bead_settled == "closed"
    assert world.bead.resolution == "canceled"
    assert new.generation == 2 and new.state is S.GATED and new.bead_id
    assert world.beads.get(new.bead_id).fields["sase_block"] == block
    (gate,) = world.gates.pending()
    world.gates.answer(gate)
    answer_gate(
        "launch",
        gate,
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
    assert world.launcher.beads() == [new.bead_id]
    assert world.task.pickups == 1


@pytest.mark.parametrize(
    "edit,failed_close", [(False, False), (True, False), (True, True)]
)
def test_untag_and_retag(world: World, edit: bool, failed_close: bool) -> None:
    world.task.mode = None
    if failed_close:
        world.beads.fail_op = "close"
    world.tick()
    assert world.request.never_claimed
    if edit:
        world.task.sase_block = present_block(NEW)
    world.task.mode = "agent"
    if failed_close:
        for _ in range(3):
            world.tick()
            assert world.request.cleanup_pending and world.bead.status == "open"
        world.beads.fail_op = None
        world.tick()
        assert world.request.bead_settled == "closed"
    _launch_new(world, NEW if edit else OLD)


@pytest.mark.parametrize("held", [False, True])
def test_tagged_edit_restarts_once(world: World, held: bool) -> None:
    if held:
        _legacy_hold(world)
    world.task.sase_block = present_block(NEW)
    world.tick()
    assert world.request.never_claimed
    _launch_new(world)


def test_unchanged_old_hold_resumes_its_own_draft(world: World) -> None:
    _legacy_hold(world)
    world.tick()
    assert world.request.state is S.GATED
    assert world.request.bead_id == BEAD


@pytest.mark.parametrize("forget", [True, False])
def test_untag_beats_triage_even_without_an_observation(
    world: World, forget: bool
) -> None:
    _legacy_hold(world, forget=forget)
    world.task.mode = None
    world.now += timedelta(hours=25)
    world.tick()
    world.tick()
    assert world.request.never_claimed and world.bead.resolution == "canceled"
    assert not world.gates.pending() and not world.launcher.submits


def test_cancel_waits_even_at_the_handoff_deadline(world: World) -> None:
    _legacy_hold(world, forget=True)
    world.cancel_task()
    world.now += timedelta(hours=25)
    world.tick()
    assert world.request.state is S.HELD and world.request.cancel_seen_at
    assert world.bead.status == "open" and not world.gates.pending()


@pytest.mark.parametrize(
    "kind,reason",
    [
        ("destination", "destination changed"),
        ("visibility", "visibility changed"),
        ("settings", "dispatch settings changed"),
    ],
)
def test_old_hold_explains_drift_without_restarting(
    world: World,
    kind: str,
    reason: str,
) -> None:
    _legacy_hold(world)
    since = world.request.held_since
    if kind == "destination":
        world.vault.chains["bob.md"][0]["sase_project"] = "sase"
        world.task.sase_block = present_block(NEW)
    elif kind == "visibility":
        world.block["allow_public"] = True
        world.directory.audience = "public"
        world.task.title = "Trim the hedge"
    else:
        with closing(world.ledger()) as ledger:
            ledger._conn.execute("UPDATE requests SET bead_size = 'large'")
    world.vault.calls.clear()
    for _ in range(3):
        world.tick()
        assert world.request.held_since == since and world.request.reason == reason
        assert world.task.row == (
            f"⚠️ AGENT: {reason} · remove the tag, wait for this warning "
            "to clear, then tag again"
        )
    assert sum(call[0] == "refuse" for call in world.vault.calls) == 1
    assert not world.launcher.submits


def test_warning_retries_then_a_new_tag_qualifies_and_waits(world: World) -> None:
    _legacy_hold(world)
    world.vault.chains["bob.md"][0]["sase_project"] = "sase"
    world.vault.fail_next["refuse"] = "lock_busy"
    world.tick()
    assert not world.task.row
    world.tick()
    assert world.task.row and "destination changed" in world.task.row
    world.task.mode = None
    world.vault.fail_next["refuse"] = "lock_busy"
    world.now += timedelta(hours=25)
    world.tick()
    assert world.task.row and world.request.state is S.HELD
    world.tick()
    assert world.task.row is None and world.request.never_claimed
    world.vault.wait_labels = ("starts after",)
    world.task.waits_for = [waits_on("waiting", "agent_active")]
    world.task.mode = "agent"
    world.directory.audience = "public"
    world.tick()
    world.tick()
    assert world.task.row and "public" in world.task.row
    world.directory.audience = "private"
    assert world.tick().counts["waiting"] == 1
    assert world.request.never_claimed and not world.task.row
    world.task.waits_for = [waits_on("finished", "landed")]
    world.tick()
    assert world.requests[-1].state is S.GATED
    assert world.requests[-1].destination.name == "sase"


@pytest.mark.parametrize("link", [True, False])
@pytest.mark.parametrize("edit", ["recipe", "restored", "missing"])
def test_an_interrupted_bind_needs_an_open_unlinked_task_to_restart(
    world: World, link: bool, edit: str
) -> None:
    req = world.request
    world.vault.claim(task=req.anchor, bead=BEAD, request=req.request_id)
    if not link:
        world.task.links.clear()
        world.task.lane, world.task.mode, world.task.pickups = "ready", "agent", 0
    if edit == "recipe":
        world.task.sase_block = present_block(NEW)
    elif edit == "restored":
        world.task.block_id = None
        world.task.mode, world.task.lane, world.task.pickups = "agent", "ready", 0
    else:
        world.vault.notes["bob.md"].clear()
    if not link and edit == "recipe":
        world.tick()
        assert world.request.withdrawn and world.bead.resolution == "canceled"
        assert world.vault.note(BEAD) == ("dropped", CHANGED)
        _launch_new(world)
        return
    for _ in range(3):
        world.tick()
        # A restored link in a different location defers the targeted read.
        expected = S.DRAFTED if link and edit == "restored" else S.HELD
        assert world.request.state is expected
        assert world.bead.status == "open"
    assert not world.launcher.submits and not world.gates.pending()


def test_inconsistent_targeted_read_keeps_the_same_draft(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gone(locator: str) -> Any:
        raise FakeVault._error("requests", "task_not_found", "gone")

    with monkeypatch.context() as patch:
        patch.setattr(world.vault, "request_for_task", gone)
        for _ in range(3):
            world.tick()
            assert world.request.state is S.DRAFTED
    world.tick()
    assert world.request.state is S.GATED and world.request.bead_id == BEAD


@pytest.mark.parametrize("change", ["status", "owner", "ref", "type"])
def test_only_our_unused_open_bead_may_be_withdrawn(world: World, change: str) -> None:
    if change == "status":
        world.bead.status = "in_progress"
    elif change == "owner":
        world.bead.assignee = "another"
    elif change == "type":
        world.bead.task_type = "bug"
    else:
        world.bead.external_ref = "other"
    world.task.mode = None
    world.tick()
    assert not world.request.never_claimed and not world.bead.resolution


def test_a_bead_taken_between_lookup_and_close_is_left_alone(world: World) -> None:
    world.task.mode = None

    world.tick(stages=(INTAKE, CLAIM))
    assert world.request.cleanup_pending
    world.bead.status = "in_progress"
    world.task.mode = "agent"
    for _ in range(3):
        world.tick()
    assert world.request.cleanup_pending and world.bead.status == "in_progress"


def test_a_handoff_warning_clears_when_triage_launches(world: World) -> None:
    _legacy_hold(world)
    world.vault.chains["bob.md"][0]["sase_project"] = "sase"
    world.now += timedelta(hours=25)
    world.tick()
    assert world.request.state is S.HELD and world.bead.status == "open"
    # A handoff from before the upgrade may already be in the ledger.
    with closing(world.ledger()) as ledger:
        ledger.transition(
            world.request.request_id,
            expect=S.HELD,
            to=S.REVOKED,
            reason="handed to triage",
        )
    world.tick()
    world.tick()
    assert world.request.state is S.REVOKED and world.bead.status == "ready"
    assert world.task.row and "handed to triage" in world.task.row
    with closing(world.ledger()) as ledger:
        ledger.transition(world.request.request_id, expect=S.REVOKED, to=S.LAUNCHED)
    world.tick()
    assert not world.task.row
    assert world.request.state is S.LAUNCHED


def test_no_claim_note_lookup_means_no_withdrawal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable() -> Any:
        raise FakeVault._error("list", "lock_busy", "busy")

    world.task.mode = None
    with monkeypatch.context() as patch:
        patch.setattr(world.vault, "list_agents", unavailable)
        world.tick(stages=(INTAKE, CLAIM))
        assert world.request.state is S.DRAFTED
    world.tick()
    assert world.request.never_claimed


def test_a_closed_task_with_an_orphan_note_is_not_canceled_by_harvest(
    world: World,
) -> None:
    req = world.request
    world.vault.claim(task=req.anchor, bead=BEAD, request=req.request_id)
    world.task.links.clear()
    world.task.lane = "done"
    for _ in range(2):
        world.tick()
        assert world.request.state is S.HELD and world.bead.status == "open"


def test_restored_idless_copy_waits_for_the_old_bead_to_close(world: World) -> None:
    world.task.block_id = None
    world.beads.fail_op = "close"
    for _ in range(3):
        world.tick()
        assert world.request.cleanup_pending and not world.task.block_id
    world.beads.fail_op = None
    world.tick()
    world.tick()
    assert world.bead.resolution == "canceled"
    assert world.requests[-1].state is S.GATED


def test_untag_clears_a_warning_even_when_the_draft_has_been_taken(
    world: World,
) -> None:
    _legacy_hold(world)
    world.vault.chains["bob.md"][0]["sase_project"] = "sase"
    world.tick()
    assert world.task.row
    world.bead.status = "in_progress"
    world.task.mode = None
    world.tick()
    assert not world.task.row
    assert world.request.state is S.HELD and world.bead.status == "in_progress"
