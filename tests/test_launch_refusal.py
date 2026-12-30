"""A launch that SASE refused before any agent started, on grants and gates."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from bob_sase.harvest import UNPROVEN
from bob_sase.launch_gate import TRIAGE_REASON
from bob_sase.launch_refusal import is_refusal_note, refusal_note
from bob_sase.ledger import LedgerState, Request
from bob_sase.sase_api import (
    FakeAdmission,
    LaunchRefusal,
    LaunchRefusalKind,
    SaseAdmission,
    SaseApiError,
    WorksOn,
)
from fakes.fake_beads import StoredBead
from test_grant_harvest import BOB_CLI, GATE, Harness, _meta
from test_grant_harvest import h as h

S = LedgerState
BEAD = "bob-cli-1"
TWICE = "the block sets the model twice"
CHECKPOINT = "could not publish the launch checkpoint"
REASONS: Mapping[LaunchRefusalKind, str] = {
    "recipe": TWICE,
    "environment": CHECKPOINT,
    "blocked": "waiting on bob-cli-9",
}
HELD_KINDS: tuple[LaunchRefusalKind, ...] = ("environment", "blocked")


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bob_sase.harvest.host_slug", lambda: "athena")


def refuse_grant(
    h: Harness, kind: LaunchRefusalKind, *, held: bool = False
) -> tuple[Request, str]:
    """An approved launch that was submitted, and refused by its own proc."""
    h.claim("Water")
    h.approve()
    h.gates_stage()
    request = h.request()
    proc = f"proc-{request.request_id}"
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=request.request_id,
        bead_id=BEAD,
        state="submitted",
        proc_id=proc,
        reserved_at=int(h.clock.now.timestamp()),
        submit_phase="submitting",
    )
    if held:
        h.admission.seed_proc_status(proc, "finished")
        h.harvest()
        assert h.request().reason == UNPROVEN
        h.notifier.posts.clear()
    h.admission.seed_refusal(
        project=BOB_CLI, bead_id=BEAD, proc_id=proc, kind=kind, reason=REASONS[kind]
    )
    return h.request(), proc


def refuse_gate(h: Harness, kind: LaunchRefusalKind) -> tuple[Request, str]:
    h.claim("Water")
    h.gates_stage()
    assert h.desk().answer("launch", GATE).status == "ok"
    request = h.request()
    assert request.state is S.LAUNCHING and request.acknowledged
    proc = str(request.launch_proc_id)
    h.admission.seed_refusal(
        project=BOB_CLI, bead_id=BEAD, proc_id=proc, kind=kind, reason=REASONS[kind]
    )
    return request, proc


def alerts(h: Harness) -> list[Mapping[str, Any]]:
    return [p for p in h.notifier.posts if p["key"].startswith("launch_refused:")]


def closes(h: Harness) -> int:
    return sum(1 for op, *_ in h.beads.ops if op == "close")


def assert_dropped(h: Harness) -> None:
    ended = h.request()
    assert ended.state is S.DROPPED
    assert ended.reason == f"not started: {TWICE}"
    assert ended.bead_settled == "closed"
    assert h.vault.note(BEAD) == ("dropped", f"not started: {TWICE}")
    bead = h.beads.get(BEAD)
    assert (bead.status, bead.resolution) == ("closed", "canceled")
    (alert,) = alerts(h)
    assert alert["title"] == f"{BEAD} did not start"
    assert list(alert["notes"]) == [
        f"Not started: {TWICE}. Fix the sase block, then add #agent again."
    ]


# --------------------------------------------------------------------------- #
# Approved launches
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("held", [False, True])
def test_a_bad_block_waits_for_admission_then_drops_the_run(
    h: Harness, held: bool
) -> None:
    request, _ = refuse_grant(h, "recipe", held=held)
    h.harvest()
    waiting = h.request()
    assert waiting.state is S.HELD
    assert h.vault.note(BEAD) == ("held", f"not started: {TWICE}")
    assert alerts(h) == []
    assert h.beads.get(BEAD).status == "open"

    h.admission.settle_refusal(BOB_CLI, request.request_id)
    h.harvest()
    assert_dropped(h)
    for _ in range(2):
        h.gates_stage()
        h.harvest()
    assert_dropped(h)
    assert closes(h) == 1
    assert h.launcher.submits == [] and h.gates.creates == []


def test_admission_that_settled_before_the_first_harvest(h: Harness) -> None:
    request, _ = refuse_grant(h, "recipe")
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    assert request.grant_state == "granted"  # the ledger is behind the journal
    h.harvest()
    assert_dropped(h)
    assert h.request().grant_state == "retired"
    assert not any(call[0] == "revoke" for call in h.admission.calls)


@pytest.mark.parametrize("settled_first", [False, True])
@pytest.mark.parametrize("kind", HELD_KINDS)
def test_other_refusals_are_held_with_their_reason(
    h: Harness, kind: LaunchRefusalKind, settled_first: bool
) -> None:
    request, _ = refuse_grant(h, kind)
    if settled_first:
        h.admission.settle_refusal(BOB_CLI, request.request_id)
    h.harvest()
    held = h.request()
    assert held.state is S.HELD
    state, note = h.vault.note(BEAD)
    assert state == "held" and is_refusal_note(note) and len(note) <= 60
    since = held.held_since

    if not settled_first:
        h.admission.settle_refusal(BOB_CLI, request.request_id)
    h.gates_stage()
    h.harvest()
    assert h.request().held_since == since
    assert h.beads.get(BEAD).status == "open"
    (alert,) = alerts(h)
    assert f"Not started on athena: {REASONS[kind]}." in alert["notes"][0]
    assert f"`sase bead work {BEAD}`" in alert["notes"][0]
    assert h.launcher.submits == [] and h.gates.creates == []


@pytest.mark.parametrize("kind", HELD_KINDS)
def test_a_held_refusal_goes_to_triage_with_its_grant_retired(
    h: Harness, kind: LaunchRefusalKind
) -> None:
    request, _ = refuse_grant(h, kind)
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    h.harvest()
    h.clock.advance(hours=23)
    h.gates_stage()
    h.harvest()
    assert h.request().state is S.HELD

    h.clock.advance(hours=1)
    h.gates_stage()
    h.harvest()
    revoked = h.request()
    assert (revoked.state, revoked.reason) == (S.REVOKED, TRIAGE_REASON)
    h.gates_stage()
    h.harvest()
    assert h.beads.get(BEAD).status == "ready"
    assert h.request().state is S.REVOKED
    key = (BOB_CLI, request.request_id)
    assert h.admission.grants[key]["state"] == "retired"
    assert not any(call[0] == "revoke" for call in h.admission.calls)


def test_a_pending_drop_is_never_handed_to_triage(h: Harness) -> None:
    refuse_grant(h, "recipe")
    h.harvest()
    h.clock.advance(hours=30)
    h.gates_stage()
    h.harvest()
    assert h.request().state is S.HELD
    assert h.beads.get(BEAD).status == "open"


def test_a_release_without_a_refusal_proves_nothing(h: Harness) -> None:
    request, proc = refuse_grant(h, "recipe")
    h.admission.refusals.clear()
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    before = h.vault.note(BEAD)
    assert h.harvest()["deferred"] == 1
    assert h.request().state is S.CLAIMED
    assert h.vault.note(BEAD) == before
    assert h.notifier.posts == []
    # Another attempt's refusal is no evidence either.
    h.admission.seed_refusal(
        project=BOB_CLI, bead_id=BEAD, proc_id=f"{proc}-x", kind="recipe", reason=TWICE
    )
    h.harvest()
    assert h.request().state is S.CLAIMED


def test_an_older_sase_keeps_the_unproven_hold(h: Harness) -> None:
    _, proc = refuse_grant(h, "recipe")
    h.admission.refusals.clear()
    h.harvest()
    assert h.request().reason == UNPROVEN
    (alert,) = h.notifier.posts
    (detail,) = alert["notes"]
    assert "on athena" in detail and f"`sase proc show {proc}`" in detail
    assert f"`sase bead approved-launch resolve {BEAD}`" in detail
    assert "`--launched`" in detail


@pytest.mark.parametrize("settled", [False, True])
def test_proof_that_arrives_on_the_recheck_wins(
    h: Harness, tmp_path: Path, settled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, _ = refuse_grant(h, "recipe", held=True)
    if settled:
        h.admission.settle_refusal(BOB_CLI, request.request_id)
    reads = 0
    real = h.agents.lookup

    def lookup(name: str) -> Any:
        nonlocal reads
        reads += 1
        if reads == 2:
            h.agents.seed(BEAD, is_live=True, artifacts_dir=_meta(tmp_path / "run"))
        return real(name)

    monkeypatch.setattr(h.agents, "lookup", lookup)
    h.harvest()
    assert h.request().state is S.LAUNCHED
    assert h.vault.note(BEAD)[0] == "running"
    assert alerts(h) == []


def test_a_started_bead_clears_a_stale_refusal(h: Harness) -> None:
    request, _ = refuse_grant(h, "environment")
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    h.harvest()
    bead = h.beads.get(BEAD)
    bead.status, bead.assignee = "in_progress", BEAD
    h.harvest()
    assert h.request().state is S.LAUNCHED
    assert h.vault.note(BEAD) == ("queued", "")


@pytest.mark.parametrize("change", ["status", "generation", "project", "grant", "proc"])
def test_a_missing_or_conflicting_journal_row_defers(h: Harness, change: str) -> None:
    request, _ = refuse_grant(h, "recipe")
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    key = (BOB_CLI, request.request_id)
    grant = h.admission.grants[key]
    if change == "status":
        real = h.admission.status
        h.admission.status = lambda: {**real(), "reservations": None}
    elif change == "generation":
        h.admission.grants[key] = {**grant, "generation": 9}
    elif change == "project":
        h.admission.grants[key] = {**grant, "by": "bridge:other"}
    elif change == "grant":
        del h.admission.grants[key]
    else:
        row = h.admission.reservations[key]
        real_status = h.admission.status
        h.admission.status = lambda: {
            **real_status(),
            "reservations": [{**row, "proc_id": "proc-other"}],
        }
    counts = h.harvest()
    assert counts["deferred"] >= 1
    assert h.request().state is S.CLAIMED
    assert h.beads.get(BEAD).status == "open"
    assert alerts(h) == []


def test_a_failed_read_defers(h: Harness) -> None:
    request, _ = refuse_grant(h, "recipe")
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    h.agents.seed(BEAD, unavailable=True)
    h.harvest()
    assert h.request().state is S.CLAIMED
    assert h.beads.get(BEAD).status == "open"


@pytest.mark.parametrize("use", ["assigned", "ready", "generation"])
def test_only_an_unused_run_of_this_generation_is_closed(h: Harness, use: str) -> None:
    request, _ = refuse_grant(h, "recipe")
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    bead = h.beads.get(BEAD)
    if use == "assigned":
        bead.assignee = "someone"
    elif use == "ready":
        bead.status = "ready"
    else:
        bead.fields["generation"] = "7"
    h.harvest()
    assert closes(h) == 0
    assert h.request().state is not S.DROPPED
    assert alerts(h) == []


def test_an_interrupted_close_is_retried(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, _ = refuse_grant(h, "recipe")
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    real = h.beads.close

    def unpublished(*args: Any, **kwargs: Any) -> Any:
        real(*args, **kwargs)
        raise SaseApiError("withdrawal_unpublished")

    monkeypatch.setattr(h.beads, "close", unpublished)
    h.harvest()
    assert h.request().state is S.HELD
    assert h.request().bead_settled is None
    assert alerts(h) == []

    monkeypatch.setattr(h.beads, "close", real)
    h.harvest()
    assert_dropped(h)


def test_a_crash_after_the_close_does_not_close_again(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, _ = refuse_grant(h, "recipe")
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    real = type(h.ledger).transition

    def crash(self: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("to") is S.DROPPED:
            raise KeyboardInterrupt
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(h.ledger), "transition", crash)
    with pytest.raises(KeyboardInterrupt):
        h.harvest()
    monkeypatch.setattr(type(h.ledger), "transition", real)
    h.reopen()
    h.harvest()
    assert_dropped(h)
    assert closes(h) == 1


def test_a_revoked_grant_with_a_refusal_gets_no_fresh_gate(h: Harness) -> None:
    request, _ = refuse_grant(h, "environment")
    key = (BOB_CLI, request.request_id)
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    h.admission.grants[key] = {**h.admission.grants[key], "state": "revoked"}
    h.gates_stage()
    h.harvest()
    h.gates_stage()
    assert h.gates.creates == []
    assert h.request().state is S.HELD


def test_the_bead_that_the_run_works_on_stays_open(h: Harness) -> None:
    request, _ = refuse_grant(h, "recipe")
    target = h.beads.seed(BOB_CLI, StoredBead("bob-cli-7", "Bug", "", "", {}, "small"))
    h.beads.get(BEAD).works_on = WorksOn(target.id, "with_run")
    h.admission.settle_refusal(BOB_CLI, request.request_id)
    h.harvest()
    assert_dropped(h)
    assert target.status == "open"


# --------------------------------------------------------------------------- #
# Launch gates
# --------------------------------------------------------------------------- #


def test_a_bad_block_ends_a_gate_launch(h: Harness) -> None:
    refuse_gate(h, "recipe")
    h.harvest()
    assert_dropped(h)
    h.gates_stage()
    h.harvest()
    assert_dropped(h)
    assert closes(h) == 1
    assert len(h.launcher.submits) == 1


@pytest.mark.parametrize("kind", HELD_KINDS)
def test_other_refusals_hold_a_gate_launch_until_triage(
    h: Harness, kind: LaunchRefusalKind
) -> None:
    refuse_gate(h, kind)
    h.harvest()
    held = h.request()
    assert (held.state, held.held_from) == (S.HELD, S.LAUNCHING)
    assert h.vault.note(BEAD) == (
        "held",
        refusal_note(LaunchRefusal(kind, REASONS[kind])),
    )
    h.gates_stage()
    h.harvest()
    assert h.request().held_since == held.held_since
    assert len(alerts(h)) == 1

    h.clock.advance(hours=24)
    h.gates_stage()
    assert h.request().state is S.HELD  # harvest checks for a worker first
    h.harvest()
    assert h.request().state is S.REVOKED
    h.gates_stage()
    assert h.beads.get(BEAD).status == "ready"


def test_a_worker_clears_a_held_gate_refusal(h: Harness, tmp_path: Path) -> None:
    refuse_gate(h, "environment")
    h.harvest()
    h.agents.seed(BEAD, is_live=True, artifacts_dir=_meta(tmp_path / "run"))
    h.harvest()
    assert h.request().state is S.LAUNCHED
    assert h.vault.note(BEAD)[0] == "running"


def test_a_failed_close_of_a_gate_launch_is_not_handed_to_triage(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_gate(h, "recipe")
    real = h.beads.close

    def busy(*_args: Any, **_kwargs: Any) -> Any:
        raise SaseApiError("bead_close")

    monkeypatch.setattr(h.beads, "close", busy)
    h.harvest()
    assert h.vault.note(BEAD) == ("held", f"not started: {TWICE}")
    h.clock.advance(hours=30)
    h.gates_stage()
    assert h.request().state is S.HELD
    monkeypatch.setattr(h.beads, "close", real)
    h.harvest()
    assert_dropped(h)


def test_a_gate_launch_without_a_proc_id_stays_unproven(h: Harness) -> None:
    h.claim("Water")
    h.gates_stage()
    h.launcher.fail_next = True
    h.desk().answer("launch", GATE)
    assert h.request().launch_proc_id is None
    h.harvest()
    assert h.request().reason == UNPROVEN
    assert not any(call[0] == "launch_refusal" for call in h.admission.calls)
    (alert,) = h.notifier.posts
    (detail,) = alert["notes"]
    assert "on athena" in detail
    assert "proc show" not in detail and "resolve" not in detail


# --------------------------------------------------------------------------- #
# The sase adapter
# --------------------------------------------------------------------------- #


def test_the_adapter_reads_only_a_known_refusal() -> None:
    def adapter(found: object) -> LaunchRefusal | None:
        return SaseAdmission(_launch_refusal=lambda *_: found).launch_refusal(
            "p", "b", "proc"
        )

    assert adapter({"kind": "blocked", "reason": "waiting\n on x"}) == LaunchRefusal(
        "blocked", "waiting on x"
    )
    for junk in (None, "x", {}, {"kind": "odd", "reason": "x"}, {"kind": "recipe"}):
        assert adapter(junk) is None

    def broken(*_: object) -> object:
        raise ImportError("an older sase has no launch_refusal")

    assert SaseAdmission(_launch_refusal=broken).launch_refusal("p", "b", "c") is None
    assert FakeAdmission().launch_refusal("p", "b", "c") is None


def test_the_note_fits_bobs_limit_with_its_prefix() -> None:
    note = refusal_note(LaunchRefusal("environment", "x" * 300))
    assert len(note) == 60 and note.startswith("not started: x") and note.endswith("…")
