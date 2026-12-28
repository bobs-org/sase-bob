"""Crash-boundary recovery against a real debug ``bob``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bob_sase.bob_client import BobClient
from bob_sase.harvest import UNPROVEN
from bob_sase.intake import CHANGED, Intake
from bob_sase.ledger import LedgerState, only_run
from bob_sase.scan import Refusal
from bob_sase.tick import TICK_RUN
from e2e.harness import (
    LINK_RE,
    OTHER_HOST,
    PROJECT_KEY,
    SENTINEL_SIBLING,
    WRITER,
    CrashInjected,
    Suite,
)

pytestmark = pytest.mark.e2e

S = LedgerState
ROOT = Path(__file__).resolve().parents[2]


def _gated(e2e: Suite) -> None:
    result = e2e.observe_and_settle()
    assert result.counts.get("claimed", 0) == 1
    assert result.counts.get("gated", 0) == 1
    assert e2e.request().state is S.GATED


def test_crash_after_draft_adopts_the_same_bead(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    e2e.tick()
    e2e.advance(60)
    e2e.crash_before_draft_record()
    with pytest.raises(CrashInjected):
        e2e.tick()
    assert e2e.beads.all()
    reqs = e2e.requests()
    assert len(reqs) == 1 and reqs[0].state is S.RESERVED
    assert reqs[0].bead_id is None
    e2e.scan_outputs()
    result = e2e.tick()
    assert result.counts.get("adopted", 0) == 1
    assert result.counts.get("drafted", 0) == 0
    assert len(e2e.beads.all()) == 1
    e2e.assert_joined(e2e.request())
    e2e.assert_quiet(e2e.tick())


def _add_recipe(e2e: Suite, recipe: str) -> None:
    head = e2e.tagged_line()
    e2e.replace_note(
        e2e.read_note().replace(head, f"{head}\n  ```sase\n  {recipe}\n  ```", 1)
    )


def test_untag_edit_and_retag_after_draft(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    _add_recipe(e2e, "%model:opus")
    e2e.tick()
    e2e.advance(60)

    def stop_before_bind(*_args: object, **_kwargs: object) -> None:
        raise CrashInjected("before bind")

    with e2e.monkeypatch.context() as patch:
        patch.setattr(BobClient, "claim", stop_before_bind)
        with pytest.raises(CrashInjected):
            e2e.tick()
    draft = e2e.request()
    assert draft.state is S.DRAFTED and draft.bead_id
    original = e2e.read_note()
    e2e.replace_note(original.replace(" #agent", "", 1))
    e2e.tick()
    assert e2e.request().never_claimed
    assert e2e.beads.get(draft.bead_id).resolution == "canceled"
    e2e.replace_note(original.replace("%model:opus", "%model:haiku"))
    e2e.tick()
    e2e.advance(60)
    e2e.tick()
    _, new = e2e.requests()
    assert new.state is S.GATED and new.bead_id
    assert e2e.beads.get(new.bead_id).fields["sase_block"] == "%model:haiku"
    e2e.answer_launch()
    e2e.tick()
    assert e2e.launcher.beads() == [new.bead_id]
    assert len(e2e.agent_notes()) == 1
    e2e.scan_outputs()


def _edit_after_bind(e2e: Suite, edit: str) -> None:
    if edit == "restored":
        e2e.restore_idless()
    else:
        _add_recipe(e2e, "%model:haiku")
    for _ in range(3):
        e2e.advance(60)
        assert e2e.tick().errors == ()
        assert e2e.request().state is S.HELD
        assert len(e2e.beads.all()) == 1 and e2e.beads.all()[0].status == "open"
        assert len(e2e.agent_notes()) == 1 and not e2e.launcher.submits
    e2e.scan_outputs()


@pytest.mark.parametrize("edit", [None, "recipe", "restored"])
def test_crash_between_bob_writes_reuses_the_orphan_note(
    e2e: Suite, edit: str | None
) -> None:
    e2e.write_note(tagged=True)
    e2e.tick()
    e2e.advance(60)
    e2e.set_fault("BOB_AGENTS_TEST_FAIL_AFTER_NOTE_WRITE", "1")
    result = e2e.tick()
    assert e2e.fault_fired()
    assert result.counts.get("drafted", 0) == 1
    assert result.counts.get("claimed", 0) == 0
    req = e2e.request()
    assert req.state is S.DRAFTED
    notes = e2e.orphan_notes()
    assert len(notes) == 1
    note = e2e.read_note()
    assert "#agent" in note
    assert "🤖" not in note
    e2e.scan_outputs()
    e2e.set_fault("BOB_AGENTS_TEST_FAIL_AFTER_NOTE_WRITE", None)
    if edit == "recipe":
        _add_recipe(e2e, "%model:haiku")
        e2e.tick()
        assert e2e.request().withdrawn
        assert e2e.beads.get(notes[0].stem).resolution == "canceled"
        (orphan,) = e2e.bob().list_agents().agents
        assert orphan.state == "dropped"
        assert not e2e.launcher.submits
        e2e.scan_outputs()
        return
    if edit:
        _edit_after_bind(e2e, edit)
        return
    claimed = e2e.tick()
    assert claimed.counts.get("claimed", 0) == 1
    stems = [path.stem for path in e2e.agent_notes()]
    assert stems == [notes[0].stem]
    assert not any(stem.endswith("-2") for stem in stems)
    e2e.assert_joined(e2e.request())


@pytest.mark.parametrize("edit", [None, "recipe", "restored"])
def test_crash_after_claim_keeps_the_link_and_records_once(
    e2e: Suite, edit: str | None
) -> None:
    e2e.write_note(tagged=True)
    e2e.tick()
    e2e.advance(60)
    before = e2e.read_note()
    e2e.crash_before_claimed()
    with pytest.raises(CrashInjected):
        e2e.tick()
    req = e2e.request()
    assert req.state is S.DRAFTED
    note = e2e.read_note()
    claimed_half = note.split(SENTINEL_SIBLING, 1)[0]
    assert "🤖" in claimed_half
    assert "#agent" not in claimed_half
    assert req.bead_id
    identity = note
    e2e.scan_outputs()
    if edit:
        _edit_after_bind(e2e, edit)
        return
    result = e2e.tick()
    assert result.counts.get("claimed", 0) == 1
    assert e2e.request().state is S.GATED
    assert e2e.read_note() == identity
    e2e.assert_joined(e2e.request())
    e2e.assert_control_untouched(before)


@pytest.mark.parametrize("boundary", ["draft", "note", "link"])
def test_block_edit_at_an_interrupted_claim(e2e: Suite, boundary: str) -> None:
    e2e.live_updates = True
    e2e.write_tasks(
        "- [ ] #task Water the ferns #agent ^ferns\n  ```sase\n  %model:opus\n  ```"
    )
    e2e.tick()
    e2e.advance(60)
    fault = "BOB_AGENTS_TEST_FAIL_AFTER_NOTE_WRITE"
    if boundary == "note":
        e2e.set_fault(fault, "1")
        e2e.tick()
        assert e2e.fault_fired()
        e2e.set_fault(fault, None)
    else:
        if boundary == "draft":
            e2e.crash_before_draft_record()
        else:
            e2e.crash_before_claimed()
        with pytest.raises(CrashInjected):
            e2e.tick()
    (original,) = e2e.beads.all()
    e2e.edit_title("%model:opus", "%model:haiku")
    e2e.tick()
    old = e2e.request()
    assert old.bead_id == original.id
    states = {note.stem: note.state for note in e2e.bob().list_agents().agents}
    if boundary == "link":
        assert old.held_from is S.CLAIMED and old.reason == CHANGED
        assert states == {original.id: "held"}
        linked_bead = original.id
    else:
        assert old.never_claimed and original.resolution == "canceled"
        assert states == ({original.id: "dropped"} if boundary == "note" else {})
        assert not LINK_RE.search(e2e.tagged_line())
        e2e.advance(60)
        e2e.sync()
        e2e.advance(1)
        assert e2e.tick().counts.get("claimed") == 1
        (replacement,) = e2e.requests(S.GATED)
        assert replacement.generation == 2 and replacement.bead_id
        assert (
            e2e.beads.get(replacement.bead_id).fields["sase_block"].strip()
            == "%model:haiku"
        )
        linked_bead = replacement.bead_id
        assert e2e.tick().counts.get("claimed", 0) == 0
    (link,) = LINK_RE.finditer(e2e.tagged_line())
    assert link.group("bead") == link.group("label") == linked_bead
    e2e.scan_outputs()


def test_launch_ack_crash_before_ack_harvest_recovers(e2e: Suite) -> None:
    _gated(e2e)
    req = e2e.request()
    assert req.bead_id
    e2e.crash_before_launch_ack()
    with pytest.raises(CrashInjected):
        e2e.answer_launch()
    launching = e2e.request()
    assert launching.state is S.LAUNCHING
    assert launching.launch_submitted_at is not None
    assert launching.launch_acked_at is None
    assert e2e.launcher.beads() == [req.bead_id]
    e2e.scan_outputs()
    e2e.start_worker(req.bead_id)
    recovered = e2e.tick()
    assert recovered.counts.get("acked", 0) == 1
    assert e2e.request().state is S.LAUNCHED
    assert e2e.launcher.submits == [(PROJECT_KEY, req.bead_id)]


def test_launch_ack_crash_after_ack_preserves_the_submit(e2e: Suite) -> None:
    _gated(e2e)
    req = e2e.request()
    assert req.bead_id
    e2e.crash_after_launch_ack()
    with pytest.raises(CrashInjected):
        e2e.answer_launch()
    acked = e2e.request()
    assert acked.state is S.LAUNCHING
    assert acked.acknowledged
    assert acked.launch_proc_id
    assert e2e.launcher.submits == [(PROJECT_KEY, req.bead_id)]
    e2e.start_worker(req.bead_id)
    e2e.tick()
    assert len(e2e.launcher.submits) == 1
    assert e2e.request().state is S.LAUNCHED


def test_lost_handoff_holds_unproven_once(e2e: Suite) -> None:
    _gated(e2e)
    e2e.crash_before_launch_ack()
    with pytest.raises(CrashInjected):
        e2e.answer_launch()
    # No worker evidence.
    held = e2e.tick()
    req = e2e.request()
    assert req.state is S.HELD
    assert req.reason == UNPROVEN
    assert held.counts.get("unproven", 0) == 1
    assert len(e2e.notifier.posts) == 1
    assert "unproven" in str(e2e.notifier.posts[0]["key"])
    e2e.scan_outputs()
    later = e2e.tick()
    assert later.counts.get("unproven", 0) == 0
    assert len(e2e.notifier.posts) == 1
    assert len(e2e.launcher.submits) == 1
    e2e.assert_quiet(e2e.tick())


def test_double_submit_is_a_noop(e2e: Suite) -> None:
    _gated(e2e)
    first = e2e.answer_launch()
    assert first.status in {"ok", "partial"}
    gate_id = e2e.request().gate_request_id
    assert gate_id
    second = e2e.answer_launch(gate_id)
    assert second.status == "refused"
    assert e2e.launcher.submits == [e2e.launcher.submits[0]]
    e2e.start_worker(e2e.request().bead_id or "")
    e2e.tick()
    e2e.tick()
    assert len(e2e.launcher.submits) == 1
    e2e.assert_joined(e2e.request(), worker=True)


def test_digest_race_then_fresh_settle(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    e2e.tick()
    e2e.advance(60)
    e2e.race_anchor_with_edit("Water the ferns", "Water the ferns now")
    raced = e2e.tick()
    codes = [
        (entry.get("payload") or {}).get("error", {}).get("code")
        if isinstance(entry.get("payload"), dict)
        else None
        for entry in e2e.bob_calls
    ]
    assert raced.counts.get("raced", 0) == 1
    assert "digest_mismatch" in codes
    assert e2e.requests() == ()
    e2e.tick()
    e2e.advance(60)
    settled = e2e.tick()
    assert settled.counts.get("reserved", 0) == 1
    e2e.assert_joined(e2e.request())


def test_claim_race_with_warning_reuses_the_draft(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    e2e.tick()
    e2e.advance(60)
    e2e.race_claim_with_warning()
    result = e2e.tick()
    # First bind sees a stale digest; the draft stays.
    assert result.counts.get("drafted", 0) == 1
    assert result.counts.get("claimed", 0) == 0 or result.counts.get("raced", 0) == 1
    bead = e2e.beads.all()[0].id
    retry = e2e.tick()
    assert retry.counts.get("claimed", 0) == 1 or e2e.request().state in {
        S.CLAIMED,
        S.GATED,
    }
    assert [item.id for item in e2e.beads.all()] == [bead]


def test_restored_tag_reclaims_without_a_new_generation(e2e: Suite) -> None:
    _gated(e2e)
    req = e2e.request()
    e2e.tick()  # forget the consumed tag
    e2e.restore_tagged_with_anchor()
    e2e.tick()
    e2e.advance(60)
    joined = e2e.tick()
    assert joined.counts.get("joined", 0) == 1 or joined.counts.get("reclaimed", 0) == 1
    live = e2e.request()
    assert live.request_id == req.request_id
    assert live.generation == 1
    assert len(e2e.requests()) == 1
    assert len(e2e.beads.all()) == 1


def test_restored_idless_block_holds_changed(e2e: Suite) -> None:
    _gated(e2e)
    req = e2e.request()
    e2e.restore_idless()
    e2e.tick()
    e2e.advance(60)
    held = e2e.tick()
    assert held.counts.get("held", 0) == 1
    assert held.counts.get("reserved", 0) == 0
    live = e2e.requests()
    assert len(live) == 1
    assert live[0].request_id == req.request_id
    assert live[0].state is S.HELD
    assert live[0].reason == CHANGED


def test_identical_twins_are_isolated(e2e: Suite) -> None:
    e2e.write_tasks(
        "- [ ] #task Twin ferns #agent",
        "- [ ] #task Twin ferns #agent",
        "- [ ] #task ZX9Q_SIBLING_TASK_PRIV",
    )
    e2e.tick()
    e2e.advance(60)
    e2e.tick()
    reqs = list(e2e.requests())
    assert len(reqs) == 2
    assert len({item.block_id for item in reqs}) == 2
    assert len({item.request_id for item in reqs}) == 2
    assert len(e2e.beads.all()) == 2
    gates = e2e.gates.pending()
    assert len(gates) == 2
    for gate_id in reversed(gates):
        e2e.answer_launch(gate_id)
    assert len(e2e.launcher.submits) == 2
    beads = [bead for _, bead in e2e.launcher.submits]
    assert len(set(beads)) == 2
    notes = e2e.agent_notes()
    assert len(notes) == 2
    pickups = e2e.read_note().count("picked up")
    assert pickups == 2


def test_two_writers_refuse_then_busy(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    e2e.tick()
    e2e.advance(60)
    before = e2e.note_bytes()
    e2e.set_host(OTHER_HOST)
    # A task without a machine is the default machine's: apollo skips it.
    skipped = e2e.tick()
    assert skipped.outcome == "ok"
    assert skipped.counts.get("foreign", 0) == 1
    assert e2e.note_bytes() == before
    assert e2e.requests() == ()
    assert e2e.beads.all() == []
    e2e.set_host(WRITER)
    e2e.tick()
    e2e.advance(60)
    code = (
        "import json, os, sys\n"
        "from bob_sase.config import parse_config\n"
        "from bob_sase.tick import run_tick\n"
        "print(json.dumps(run_tick(parse_config({}, source='t')).to_json()))\n"
    )
    child_env = {**os.environ, **e2e.env, "PYTHONPATH": str(ROOT / "src")}
    with only_run(TICK_RUN, e2e.env):
        proc = subprocess.run(
            [sys.executable, "-c", code],
            check=True,
            capture_output=True,
            text=True,
            env=child_env,
        )
    assert json.loads(proc.stdout)["outcome"] == "busy"
    result = e2e.tick()
    assert result.outcome != "busy"
    assert e2e.request().state in {S.CLAIMED, S.GATED, S.DRAFTED, S.RESERVED}


def test_a_gated_task_that_moves_is_dropped_and_never_launches(e2e: Suite) -> None:
    e2e.set_machines(WRITER, OTHER_HOST)
    _gated(e2e)
    req = e2e.request()
    assert req.bead_id and req.gate_request_id
    assert "dispatch_host: athena" in e2e.agent_note_text(req.bead_id)
    e2e.move_task(OTHER_HOST)
    moved = e2e.tick()
    assert moved.errors == ()
    assert moved.counts.get("dropped", 0) == 1
    dropped = e2e.request()
    assert dropped.state is S.DROPPED
    assert dropped.reason == "moved to apollo · add #agent to run there"
    assert e2e.gates.state(req.gate_request_id) == "cancelled"
    assert "state: dropped" in e2e.agent_note_text(req.bead_id)
    e2e.scan_outputs()
    after = e2e.tick()
    e2e.assert_quiet(after)
    bead = e2e.beads.bead(PROJECT_KEY, req.bead_id)
    assert bead is not None and bead.status == "closed"
    # Two days on, on either machine, nothing is held and nothing launches.
    e2e.advance(48 * 3600)
    e2e.assert_quiet(e2e.tick())
    e2e.set_host(OTHER_HOST)
    e2e.assert_quiet(e2e.tick())
    assert e2e.request().state is S.DROPPED
    assert e2e.launcher.submits == []


def test_requests_count_per_new_york_day_without_a_cap(e2e: Suite) -> None:
    e2e.write_tasks(
        *(f"- [ ] #task Fern {n} #agent ^fern-{n}" for n in range(1, 14)),
    )
    e2e.tick()
    e2e.advance(60)
    assert e2e.tick().counts.get("reserved", 0) == 13
    assert "⚠️ AGENT:" not in e2e.read_note()
    (day1,) = {item.budget_day for item in e2e.requests()}
    e2e.clock.now = datetime(2026, 12, 16, 5, 1, tzinfo=UTC)
    e2e._apply_env()
    e2e.replace_note(e2e.read_note() + "- [ ] #task Late fern #agent ^late-fern\n")
    e2e.tick()
    e2e.advance(60)
    assert e2e.tick().counts.get("reserved", 0) == 1
    (day2,) = {item.budget_day for item in e2e.requests()} - {day1}
    ledger = e2e.peek()
    try:
        assert ledger.budget_used(day1) == 13
        assert ledger.budget_used(day2) == 1
    finally:
        ledger.close()


@pytest.mark.parametrize(
    ("code", "row"),
    [
        ("daily_cap", "daily cap of 12 reached · runs after midnight"),
        ("unreviewed_hold", "12 returns await review · review one to resume"),
    ],
)
def test_an_older_builds_limit_row_clears_and_the_task_runs(
    e2e: Suite, monkeypatch: pytest.MonkeyPatch, code: str, row: str
) -> None:
    e2e.write_note(tagged=True)
    with monkeypatch.context() as older:
        older.setattr(Intake, "_qualify", lambda *_args: Refusal(code, row))
        e2e.tick()
        e2e.advance(60)
        e2e.tick()
    assert f"⚠️ AGENT: {row}" in e2e.read_note()
    assert e2e.requests() == ()
    e2e.advance(60)
    result = e2e.tick()
    assert result.counts.get("rows_cleared", 0) == 1
    assert result.counts.get("reserved", 0) == 1
    assert "⚠️ AGENT:" not in e2e.read_note()
    e2e.assert_joined(e2e.request())


def test_public_store_refuses_until_allow_public(e2e: Suite) -> None:
    e2e.store = e2e.store.__class__("e2e-org/garden-lab", "public", "metadata")
    e2e.directory.store = e2e.store
    e2e.allow_public = False
    e2e.write_note(tagged=True)
    e2e.tick()
    e2e.advance(60)
    refused = e2e.tick()
    assert refused.counts.get("reserved", 0) == 0
    assert refused.counts.get("rows_written", 0) == 1
    assert e2e.requests() == ()
    assert e2e.beads.all() == []
    assert e2e.gates.pending() == []
    assert e2e.launcher.submits == []
    row = e2e.read_note()
    e2e.tick()
    e2e.tick()
    assert e2e.read_note().count("⚠️ AGENT") == row.count("⚠️ AGENT") == 1
    e2e.allow_public = True
    cleared = e2e.tick()
    assert cleared.counts.get("rows_cleared", 0) == 1
    if cleared.counts.get("reserved", 0) != 1:
        e2e.advance(60)
        ok = e2e.tick()
        assert ok.counts.get("reserved", 0) == 1
    e2e.assert_joined(e2e.request())


def test_mid_flight_close_lets_the_worker_finish(e2e: Suite) -> None:
    _gated(e2e)
    req = e2e.request()
    assert req.bead_id
    e2e.answer_launch()
    e2e.start_worker(req.bead_id)
    e2e.tick()
    e2e.close_tagged_task()
    closed = e2e.note_bytes()
    e2e.start_worker(req.bead_id, done=True)
    finished = e2e.tick()
    assert e2e.note_bytes() == closed
    assert "[x]" in e2e.read_note() or "- [x]" in e2e.read_note()
    assert len(e2e.launcher.submits) == 1
    assert finished.counts.get("closed_tasks", 0) == 0
    live = e2e.request()
    assert live.state is not S.DROPPED
    e2e.tick()
    assert len(e2e.launcher.submits) == 1
