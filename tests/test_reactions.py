"""Bridge reactions: accept, drop, redo, and size/visibility backfill."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.block_reservation import STORE_VISIBILITY_UNKNOWN
from bob_sase.config import parse_config
from bob_sase.draft import run_claim, run_draft
from bob_sase.harvest import run_harvest
from bob_sase.intake import CHANGED, run_intake
from bob_sase.launch_gate import run_gates
from bob_sase.ledger import Ledger, LedgerState, Request
from bob_sase.models import sase_block_digest
from bob_sase.reactions import run_reactions
from bob_sase.sase_api import (
    BeadDraftLink,
    FakeAdmission,
    FakeSaseBlockAnalyzer,
    SaseApiError,
    SaseBlockAnalysisFacts,
)
from bob_sase.sase_client import SaseProject
from bob_sase.store import MemoryUploader
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_host_completion import FakeHostCompletion
from fakes.fake_vault import (
    UNANSWERED,
    FakeVault,
    answered,
    link_mirror,
    present_block,
    tagged,
    told,
    untellable,
)
from fakes.sase_data import PROJECTS

S = LedgerState
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")
PUBLIC = StoreVisibility("o/r", "public", "gh")
UNKNOWN = StoreVisibility(None, "unknown", "none", "no remote")


class Clock:
    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class Directory:
    """Every fixture project, each with a private store unless told otherwise."""

    def __init__(self) -> None:
        self.stores: dict[str, StoreVisibility] = {}
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return self.stores.get(project.name, PRIVATE)


class Harness:
    def __init__(self, path: Path, clock: Clock) -> None:
        self.clock = clock
        self.vault = FakeVault()
        self.beads = FakeBeads()
        self.image_uploader = MemoryUploader()
        self.gates = FakeGates()
        self.launcher = FakeLauncher()
        self.agents = FakeAgents()
        self.notifier = FakeNotifier()
        self.host_completion = FakeHostCompletion()
        self.admission = FakeAdmission()
        self.directory = Directory()
        self.analyzer: Any | None = None
        self.block: dict[str, Any] = {
            "dispatch": {"enabled": True, "settle_seconds": 60},
        }
        self.ledger = Ledger.connect(path, clock=clock, synchronous="OFF")

    @property
    def config(self):  # type: ignore[no-untyped-def]
        return parse_config(self.block, source="test")

    def intake(self, *, advance: float = 60) -> None:
        self.clock.advance(seconds=advance)
        run_intake(
            ledger=self.ledger,
            bob=self.vault,
            directory=self.directory,
            config=self.config,
            analyzer=self.analyzer,
        )

    def draft_and_claim(self) -> None:
        kw: dict[str, Any] = {
            "ledger": self.ledger,
            "bob": self.vault,
            "directory": self.directory,
            "config": self.config,
            "beads": self.beads,
            "image_uploader": self.image_uploader,
            "analyzer": self.analyzer,
        }
        run_draft(**kw)
        run_claim(**kw)

    def claim_one(
        self, title: str = "Fix the leak", path: str = "bob.md", **changes: Any
    ) -> Request:
        self.intake(advance=0)
        self.vault.add(path, tagged(title, **changes))
        self.intake()
        self.intake()
        self.draft_and_claim()
        claimed = self.ledger.requests(S.CLAIMED)
        assert len(claimed) == 1
        return claimed[0]

    def react(self) -> dict[str, int]:
        return run_reactions(
            ledger=self.ledger,
            bob=self.vault,
            directory=self.directory,
            config=self.config,
            beads=self.beads,
            gates=self.gates,
            agents=self.agents,
            admission=self.admission,
            image_uploader=self.image_uploader,
            analyzer=self.analyzer,
        )

    def tick(self) -> None:
        """Run the real non-intake stages in tick.py order."""
        run_gates(
            ledger=self.ledger,
            bob=self.vault,
            directory=self.directory,
            config=self.config,
            beads=self.beads,
            gates=self.gates,
            launcher=self.launcher,
            admission=self.admission,
        )
        self.react()
        run_harvest(
            ledger=self.ledger,
            bob=self.vault,
            config=self.config,
            beads=self.beads,
            gates=self.gates,
            agents=self.agents,
            notifier=self.notifier,
            host_completion=self.host_completion,
            admission=self.admission,
            directory=self.directory,
            launcher=self.launcher,
        )

    def to_review(self, request: Request) -> Request:
        rid = request.request_id
        self.ledger.transition(rid, expect=request.state, to=S.LAUNCHED)
        self.ledger.transition(rid, expect=S.LAUNCHED, to=S.REVIEW)
        found = self.ledger.request(rid)
        assert found is not None
        return found


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path / "ledger.sqlite", Clock())


def test_claim_writes_size_and_visibility(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    stored = h.vault.claims[request.bead_id]
    assert stored["size"] == "medium"
    assert stored["visibility"] == "private"


def test_backfill_writes_missing_size_and_visibility(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.vault.claims[request.bead_id].pop("size", None)
    h.vault.claims[request.bead_id].pop("visibility", None)
    counts = h.react()
    assert counts["backfilled"] == 1
    assert h.vault.claims[request.bead_id]["size"] == "medium"
    assert h.vault.claims[request.bead_id]["visibility"] == "private"


def test_accept_moves_review_to_accepted(h: Harness) -> None:
    request = h.claim_one()
    request = h.to_review(request)
    assert request.bead_id is not None
    h.vault.set_note_state(request.bead_id, "accepted")
    counts = h.react()
    assert counts["accepted"] == 1
    assert h.ledger.request(request.request_id).state is S.ACCEPTED


def test_accept_ignores_non_review(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.vault.set_note_state(request.bead_id, "accepted")
    counts = h.react()
    assert counts.get("accepted", 0) == 0
    assert h.ledger.request(request.request_id).state is S.CLAIMED


def test_drop_before_launch_closes_bead_and_ledger(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.vault.set_note_state(request.bead_id, "dropped")
    counts = h.react()
    assert counts["dropped"] == 1
    assert h.ledger.request(request.request_id).state is S.DROPPED
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and bead.is_closed


def test_drop_after_review_moves_ledger_only(h: Harness) -> None:
    request = h.claim_one()
    request = h.to_review(request)
    assert request.bead_id is not None
    bead_before = h.beads.bead(request.destination.key, request.bead_id)
    assert bead_before is not None
    h.vault.set_note_state(request.bead_id, "dropped")
    h.tick()
    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and not bead.is_closed
    h.tick()
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and not bead.is_closed


def _stamp_attached(
    h: Harness,
    request: Request,
    *,
    agent: str,
    run: str,
    source: str = "cli",
) -> Request:
    h.ledger._conn.execute(
        "UPDATE requests SET worker_agent = ?, worker_run = ?, claim_source = ? "
        "WHERE request_id = ?",
        (agent, run, source, request.request_id),
    )
    found = h.ledger.request(request.request_id)
    assert found is not None
    return found


def test_drop_with_live_worker_never_kills_it(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.agents.seed(request.bead_id, is_live=True)
    h.beads.set_status(request.bead_id, "in_progress")
    h.vault.set_note_state(request.bead_id, "dropped")
    h.tick()
    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.bead_settled == "left_open"
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and not bead.is_closed
    h.tick()
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and bead.in_progress
    assert len([op for op in h.beads.ops if op[0] == "close"]) == 0


def test_drop_with_unavailable_worker_leaves_bead_open_across_ticks(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.agents.unavailable = True
    h.vault.set_note_state(request.bead_id, "dropped")

    h.tick()
    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.bead_settled == "left_open"
    h.tick()

    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and not bead.is_closed
    assert not any(op[0] == "close" for op in h.beads.ops)


def test_drop_with_unavailable_bead_facts_leaves_bead_open(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.beads.fail_ops = True
    h.vault.set_note_state(request.bead_id, "dropped")

    h.tick()

    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.note_state == "dropped"
    assert dropped.bead_settled == "left_open"


def test_drop_retries_a_failed_bead_close_without_rewriting_card(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.vault.set_note_state(request.bead_id, "dropped")
    real_close = h.beads.close

    def _close_fails(*_args, **_kwargs):
        raise SaseApiError("bead_close", RuntimeError("store unavailable"))

    monkeypatch.setattr(h.beads, "close", _close_fails)
    h.tick()
    pending = h.ledger.request(request.request_id)
    assert pending is not None and pending.state is S.CLAIMED
    assert pending.note_state == "dropped"
    assert not any(op[0] == "close" for op in h.beads.ops)

    monkeypatch.setattr(h.beads, "close", real_close)
    h.tick()
    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.bead_settled == "closed"
    assert h.beads.get(request.bead_id).status == "closed"


def test_drop_under_approved_revokes_grant(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.admission.grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
    )
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    h.vault.set_note_state(request.bead_id, "dropped")
    counts = h.react()
    assert counts["dropped"] == 1
    assert h.ledger.request(request.request_id).state is S.DROPPED
    assert (
        h.admission.grants[(request.destination.key, request.request_id)]["state"]
        == "revoked"
    )


def test_drop_retries_revoke_before_closing_bead(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.admission.grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
    )
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    h.admission.fail_next["revoke"] = True
    h.vault.set_note_state(request.bead_id, "dropped")

    h.tick()
    pending = h.ledger.request(request.request_id)
    assert pending is not None and pending.state is S.CLAIMED
    assert (
        h.admission.grants[(request.destination.key, request.request_id)]["state"]
        == "granted"
    )
    assert not any(op[0] == "close" for op in h.beads.ops)

    h.tick()
    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.bead_settled == "closed"
    assert (
        h.admission.grants[(request.destination.key, request.request_id)]["state"]
        == "revoked"
    )
    h.tick()
    assert len([op for op in h.beads.ops if op[0] == "close"]) == 1


def test_drop_recovers_lost_revoke_reply_from_owned_status(
    h: Harness, monkeypatch
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.admission.grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
    )
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    real_revoke = h.admission.revoke

    def _revoke_then_lose_reply(project: str, request_id: str):
        real_revoke(project, request_id)
        raise RuntimeError("reply lost")

    monkeypatch.setattr(h.admission, "revoke", _revoke_then_lose_reply)
    h.vault.set_note_state(request.bead_id, "dropped")

    h.tick()

    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert (
        h.admission.grants[(request.destination.key, request.request_id)]["state"]
        == "revoked"
    )
    assert h.beads.get(request.bead_id).status == "closed"


def test_drop_refuses_to_act_on_foreign_grant(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    grant = h.admission.grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
    )
    grant["by"] = "bridge:other"
    h.admission.grants[(request.destination.key, request.request_id)] = grant
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    h.vault.set_note_state(request.bead_id, "dropped")

    h.tick()

    unchanged = h.ledger.request(request.request_id)
    assert unchanged is not None and unchanged.state is S.CLAIMED
    assert h.beads.get(request.bead_id).status == "open"
    assert not any(call[0] == "revoke" for call in h.admission.calls)


def test_drop_waits_while_approved_reservation_is_active(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.admission.grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
    )
    h.admission.seed_reservation(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
    )
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    h.vault.set_note_state(request.bead_id, "dropped")

    h.tick()

    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.bead_settled == "left_open"
    assert (
        h.admission.reservations[(request.destination.key, request.request_id)]["state"]
        == "reserved"
    )
    assert h.beads.get(request.bead_id).status == "open"


def test_drop_waits_when_approved_journal_facts_are_unavailable(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.admission.grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
    )
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    h.admission.fail_next["status"] = True
    h.vault.set_note_state(request.bead_id, "dropped")

    counts = h.react()

    pending = h.ledger.request(request.request_id)
    assert counts["deferred"] == 1
    assert pending is not None and pending.state is S.CLAIMED
    assert pending.note_state == "dropped"
    assert not any(op[0] == "close" for op in h.beads.ops)


def test_drop_retries_when_post_revoke_status_is_unavailable(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.admission.grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
    )
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    h.vault.set_note_state(request.bead_id, "dropped")
    real_status = h.admission.status
    calls = 0

    def _status_unavailable_after_revoke():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise SaseApiError("admission_status", RuntimeError("store unavailable"))
        return real_status()

    monkeypatch.setattr(h.admission, "status", _status_unavailable_after_revoke)

    first = h.react()
    pending = h.ledger.request(request.request_id)
    assert first["deferred"] == 1
    assert pending is not None and pending.state is S.CLAIMED
    assert (
        h.admission.grants[(request.destination.key, request.request_id)]["state"]
        == "revoked"
    )

    monkeypatch.setattr(h.admission, "status", real_status)
    second = h.react()
    dropped = h.ledger.request(request.request_id)
    assert second["dropped"] == 1
    assert dropped is not None and dropped.state is S.DROPPED
    assert h.beads.get(request.bead_id).status == "closed"


def test_drop_refuses_duplicate_approved_reservation_facts(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.admission.grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
    )
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    real_status = h.admission.status

    def _duplicate_reservation_status():
        snapshot = real_status()
        reservation = {
            "project": request.destination.key,
            "request_id": request.request_id,
            "state": "released",
        }
        snapshot["reservations"] = [reservation, dict(reservation)]
        return snapshot

    monkeypatch.setattr(h.admission, "status", _duplicate_reservation_status)
    h.vault.set_note_state(request.bead_id, "dropped")

    counts = h.react()

    pending = h.ledger.request(request.request_id)
    assert counts["deferred"] == 1
    assert pending is not None and pending.state is S.CLAIMED
    assert not any(call[0] == "revoke" for call in h.admission.calls)
    assert h.beads.get(request.bead_id).status == "open"


def test_drop_defers_when_approved_grant_client_is_unavailable(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="intent")
    h.vault.set_note_state(request.bead_id, "dropped")
    h.admission = None

    counts = h.react()

    pending = h.ledger.request(request.request_id)
    assert counts["deferred"] == 1
    assert pending is not None and pending.state is S.CLAIMED
    assert pending.note_state == "dropped"
    assert h.beads.get(request.bead_id).status == "open"


def test_drop_refuses_unknown_approved_grant_state(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.admission.seed_grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
        state="unknown",
    )
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    h.vault.set_note_state(request.bead_id, "dropped")

    counts = h.react()

    pending = h.ledger.request(request.request_id)
    assert counts["deferred"] == 1
    assert pending is not None and pending.state is S.CLAIMED
    assert not any(call[0] == "revoke" for call in h.admission.calls)
    assert h.beads.get(request.bead_id).status == "open"


def test_drop_closes_after_owned_grant_was_retired(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.admission.seed_grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
        state="retired",
    )
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="granted")
    h.vault.set_note_state(request.bead_id, "dropped")

    counts = h.react()

    dropped = h.ledger.request(request.request_id)
    assert counts["dropped"] == 1
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.grant_state == "retired"
    assert not any(call[0] == "revoke" for call in h.admission.calls)
    assert h.beads.get(request.bead_id).status == "closed"


def test_drop_closes_an_unpersisted_grant_intent_with_no_journal_row(
    h: Harness,
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.ledger._set_launch_authority("approved")
    h.ledger.annotate(request.request_id, expect=request.state, grant_state="intent")
    h.vault.set_note_state(request.bead_id, "dropped")

    counts = h.react()

    dropped = h.ledger.request(request.request_id)
    assert counts["dropped"] == 1
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.grant_state == "intent"
    assert h.beads.get(request.bead_id).status == "closed"


def test_card_drop_does_not_cancel_other_shared_gate_members(h: Harness) -> None:
    first = h.claim_one("first request", "first.md")
    h.vault.add("second.md", tagged("second request"))
    h.intake()
    h.intake()
    h.draft_and_claim()
    second = next(
        request
        for request in h.ledger.requests(S.CLAIMED)
        if request.request_id != first.request_id
    )
    assert first.bead_id is not None and second.bead_id is not None
    gate_id = "shared-gate"
    for request in (first, second):
        h.ledger.stage_gate(
            request.request_id,
            expect=S.CLAIMED,
            gate_request_id=gate_id,
        )
    h.gates.create({"request_id": gate_id})
    h.vault.set_note_state(first.bead_id, "dropped")

    h.tick()

    assert h.ledger.request(first.request_id).state is S.DROPPED
    assert h.ledger.request(second.request_id).state is S.GATED
    assert gate_id not in h.gates.cancels
    assert h.gates.state(gate_id) == "pending"


def test_card_drop_cancels_its_pending_gate_before_closing_bead(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    gate_id = "drop-pending-gate"
    h.ledger.stage_gate(request.request_id, expect=S.CLAIMED, gate_request_id=gate_id)
    h.gates.create({"request_id": gate_id})
    h.vault.set_note_state(request.bead_id, "dropped")

    counts = h.react()

    dropped = h.ledger.request(request.request_id)
    assert counts["dropped"] == 1
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.gate_state == "closed"
    assert h.gates.cancels == [gate_id]
    assert h.gates.state(gate_id) == "cancelled"
    assert h.beads.get(request.bead_id).status == "closed"


@pytest.mark.parametrize("gate_state", ["pending", "answered"])
def test_card_drop_keeps_bead_open_when_gate_cancel_is_uncertain(
    h: Harness, monkeypatch: pytest.MonkeyPatch, gate_state: str
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    gate_id = f"drop-{gate_state}-gate"
    h.ledger.stage_gate(request.request_id, expect=S.CLAIMED, gate_request_id=gate_id)
    h.gates.create({"request_id": gate_id})
    if gate_state == "answered":
        h.gates.answer(gate_id)
    monkeypatch.setattr(h.gates, "cancel", lambda *_args, **_kwargs: False)
    h.vault.set_note_state(request.bead_id, "dropped")

    counts = h.react()

    dropped = h.ledger.request(request.request_id)
    assert dropped is not None
    assert h.beads.get(request.bead_id).status == "open"
    if gate_state == "pending":
        assert counts.get("dropped", 0) == 0
        assert dropped.state is S.GATED
    else:
        assert counts["dropped"] == 1
        assert dropped.state is S.DROPPED
        assert dropped.bead_settled == "left_open"
        assert h.gates.state(gate_id) == "answered"


def test_drop_retries_when_gate_cancel_raises(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    gate_id = "drop-gate-cancel-error"
    h.ledger.stage_gate(request.request_id, expect=S.CLAIMED, gate_request_id=gate_id)
    h.gates.create({"request_id": gate_id})
    real_cancel = h.gates.cancel

    def _cancel_raises(*_args, **_kwargs):
        raise RuntimeError("gate store unavailable")

    monkeypatch.setattr(h.gates, "cancel", _cancel_raises)
    h.vault.set_note_state(request.bead_id, "dropped")

    first = h.react()
    pending = h.ledger.request(request.request_id)
    assert first["deferred"] == 1
    assert pending is not None and pending.state is S.GATED
    assert pending.note_state == "dropped"
    assert h.beads.get(request.bead_id).status == "open"

    monkeypatch.setattr(h.gates, "cancel", real_cancel)
    second = h.react()
    dropped = h.ledger.request(request.request_id)
    assert second["dropped"] == 1
    assert dropped is not None and dropped.state is S.DROPPED
    assert h.beads.get(request.bead_id).status == "closed"


def test_drop_recovers_when_gate_cancel_commits_before_ledger_write(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    gate_id = "drop-gate-ledger-error"
    h.ledger.stage_gate(request.request_id, expect=S.CLAIMED, gate_request_id=gate_id)
    h.gates.create({"request_id": gate_id})
    real_annotate = h.ledger.annotate

    def _annotate_fails_for_gate_state(request_id: str, *, expect, **values):
        if "gate_state" in values:
            raise RuntimeError("ledger unavailable")
        return real_annotate(request_id, expect=expect, **values)

    monkeypatch.setattr(h.ledger, "annotate", _annotate_fails_for_gate_state)
    h.vault.set_note_state(request.bead_id, "dropped")

    first = h.react()
    pending = h.ledger.request(request.request_id)
    assert first["deferred"] == 1
    assert pending is not None and pending.state is S.GATED
    assert h.gates.state(gate_id) == "cancelled"
    assert h.beads.get(request.bead_id).status == "open"

    monkeypatch.setattr(h.ledger, "annotate", real_annotate)
    second = h.react()
    dropped = h.ledger.request(request.request_id)
    assert second["dropped"] == 1
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.gate_state == "closed"
    assert h.beads.get(request.bead_id).status == "closed"


def test_a_redo_counts_the_todos_the_task_has_now(h: Harness) -> None:
    request = h.to_review(h.claim_one("Pictures copy into img/"))
    assert request.bead_id is not None
    assert "TODO" not in h.beads.get(request.bead_id).description
    _path, task = h.vault.resolve(request.anchor)
    task.todo_count = 1
    h.vault.set_note_state(request.bead_id, "review")
    h.vault.set_change_request(request.bead_id, "change-1", "make it blue")
    assert h.react()["redo_claimed"] == 1
    current = h.ledger.current_request(request.anchor)
    assert current is not None and current.bead_id is not None
    redo = h.beads.get(current.bead_id)
    assert "This task still has 1 TODO. Treat it as an open" in redo.description


@pytest.mark.parametrize("was_question", [True, False])
def test_a_redo_of_an_answered_question_says_how_to_replace_it(
    h: Harness, was_question: bool
) -> None:
    """A redo reads the task again, so it also follows a change of type."""
    asked = UNANSWERED if was_question else None
    request = h.to_review(h.claim_one("How do I pair the gateway?", question=asked))
    assert request.bead_id is not None
    prior = h.beads.get(request.bead_id)
    _path, task = h.vault.resolve(request.anchor)
    task.question = answered()
    h.vault.set_note_state(request.bead_id, "review")
    h.vault.set_change_request(request.bead_id, "change-1", "name the port too")
    assert h.react()["redo_claimed"] == 1
    current = h.ledger.current_request(request.anchor)
    assert current is not None and current.bead_id is not None
    redo = h.beads.get(current.bead_id)
    assert redo.fields["question"] == "true"
    assert "sase bob answer <this-bead-id>" in redo.description
    assert "add `-r <digest>` if yours should replace it" in redo.description
    assert ("question" in prior.fields) is was_question


def test_a_redo_reads_the_instructions_again(h: Harness) -> None:
    h.intake(advance=0)
    prior = _prepare_redo(h)
    assert "agent_instructions" not in h.beads.get(prior.bead_id).fields
    h.vault.instruct("bob.md", "dev", told("Added since."))
    assert h.react()["redo_claimed"] == 1
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.bead_id is not None
    redo = h.beads.get(made.bead_id)
    assert redo.fields["agent_instructions"] == "From dev:\n- Added since."
    assert "Follow this bead's Instructions section too" in redo.description


def test_a_redo_gathers_the_linked_tasks_again(h: Harness) -> None:
    h.intake(advance=0)
    prior = _prepare_redo(h)
    assert h.beads.get(prior.bead_id).bob_links == ()
    peer = tagged("Peer", mode=None, block_id="peer", links=["agents/2026/bob-cli-7"])
    h.vault.add("peers.md", peer)
    h.vault.claimed_elsewhere("bob-cli-7", "private")
    _path, task = h.vault.resolve(prior.anchor)
    target = h.vault.target(peer, "the peer")
    link_mirror(task, ("linked-from", {**target, "label": "tested by"}), text=[target])

    assert h.react()["redo_claimed"] == 1
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.bead_id is not None
    redo = h.beads.get(made.bead_id)
    assert redo.bob_links == (
        BeadDraftLink("bead:bob-cli-7", "tested by", incoming=True),
    )
    assert "the peer (bead:bob-cli-7)" in redo.fields["bob_task"]
    assert "“Peer” — tested by → this task\n" in redo.fields["linked_tasks"]
    assert "linked_tasks" not in h.beads.get(prior.bead_id).fields
    assert h.beads.get(prior.bead_id).bob_links == ()


def test_a_redo_of_a_bead_with_copies_makes_its_own(h: Harness) -> None:
    def says(text: str) -> list[dict[str, Any]]:
        return [{"text": text, "depth": 1}]

    peer = tagged("Peer", mode=None, block_id="peer", notes=says("The roses."))
    h.vault.add("peers.md", peer)
    linking = tagged("Pictures copy into img/")
    link_mirror(linking, ("links", h.vault.target(peer)))
    prior = _prepare_redo(h, mirror=linking.mirror)
    first = h.beads.get(prior.bead_id)
    peer.notes = says("The ferns.")

    # The first try stops between the new bead and the ledger.
    h.beads.crash_after_create = True
    assert h.react()["deferred"] == 1
    peer.notes = says("The moss.")
    assert h.react()["redo_claimed"] == 1
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.generation == 2
    redo = h.beads.get(made.bead_id)
    assert len(h.beads.all()) == 2 and h.image_uploader.uploads == 2
    for bead in (first, redo):
        assert [wire["name"] for wire in bead.copies] == ["linked-peer.md"]
        assert bead.fields["linked_tasks"].endswith("ready · snapshot: linked-peer.md")
    assert first.copies[0]["sha256"] != redo.copies[0]["sha256"]


def test_a_redo_waits_for_unreadable_instructions(h: Harness) -> None:
    """The bead under review is untouched, and the next one waits for the fix."""
    prior = _prepare_redo(h)
    h.vault.instruct("bob.md", "dev", untellable())
    assert h.react()["held"] == 1
    assert [bead.id for bead in h.beads.all()] == [prior.bead_id]

    # The same mistake, made after generation 2 was reserved.
    h.vault.instruct("bob.md", "dev", None)
    h.beads.fail_next = True
    h.react()
    h.vault.instruct("bob.md", "dev", untellable())
    h.react()
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.generation == 2
    assert (made.state, made.reason) == (S.HELD, "agent instructions unreadable")
    assert made.bead_id is None

    h.vault.instruct("bob.md", "dev", told("Fixed."))
    assert h.react()["redo_claimed"] == 1
    (bead,) = _beads_for(h, made)
    assert bead.fields["agent_instructions"] == "From dev:\n- Fixed."


def test_redo_mints_n_plus_one_with_feedback_and_link(h: Harness) -> None:
    request = h.claim_one("Pictures copy into img/")
    request = h.to_review(request)
    assert request.bead_id is not None
    prior_bead = request.bead_id
    h.vault.set_note_state(prior_bead, "review")
    h.vault.set_change_request(prior_bead, "change-1", "make it blue SENTINEL-xyz")
    counts = h.react()
    assert counts["redo_reserved"] == 1
    assert counts["redo_drafted"] == 1
    assert counts["redo_claimed"] == 1
    current = h.ledger.current_request(request.anchor)
    assert current is not None and current.generation == 2
    assert current.request_id != request.request_id
    assert current.bead_id is not None
    nxt = h.beads.get(current.bead_id)
    prior_fields = h.beads.get(prior_bead).fields
    assert nxt.fields["requested_changes"] == "make it blue SENTINEL-xyz"
    assert nxt.fields["bob_task"] == prior_fields["bob_task"]
    assert "requested_changes" not in prior_fields
    assert "SENTINEL-xyz" not in nxt.description
    assert nxt.derives_from == prior_bead
    assert ("derives-from", prior_bead, "redo") in nxt.links
    # Prior note keeps history and points forward; task has one agent link.
    assert h.vault.claims[prior_bead]["next"] == current.bead_id
    _path, task = h.vault.resolve(request.anchor)
    assert len(task.links) == 1 and current.bead_id in task.links[0]
    # Prior bead and return are intact; only N+1 advances.
    assert h.beads.get(prior_bead).fields == prior_fields
    assert h.ledger.request(request.request_id).state is S.REVIEW


def test_a_redo_uses_the_current_default_model(h: Harness) -> None:
    h.block["dispatch"]["default_model"] = "@large"
    prior = _prepare_redo(h, "change-model")
    h.block["dispatch"]["default_model"] = "@xlarge"
    h.beads.crash_after_create = True
    h.react()  # generation 2's bead is stored, but the ledger never hears

    # Recovery adopts that bead as it is, whatever the default says by then.
    h.block["dispatch"]["default_model"] = "@small"
    assert h.react()["redo_claimed"] == 1
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.generation == 2
    (bead,) = _beads_for(h, made)
    assert made.bead_id == bead.id and bead.model == "@xlarge"
    assert h.beads.get(prior.bead_id).model == "@large"


def _prepare_redo(
    h: Harness, change_id: str = "change-safety", **changes: Any
) -> Request:
    request = h.claim_one("Pictures copy into img/", **changes)
    request = h.to_review(request)
    assert request.bead_id is not None
    h.vault.set_note_state(request.bead_id, "review")
    h.vault.set_change_request(request.bead_id, change_id, "keep this feedback")
    return request


@pytest.mark.parametrize("crashed", [True, False])
def test_a_redo_waits_for_publication_before_claiming(
    h: Harness, crashed: bool
) -> None:
    prior = _prepare_redo(h)
    h.beads.published = False
    h.beads.crash_after_create = crashed
    assert h.react()["deferred"] == 1
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.generation == 2
    assert made.state is (S.RESERVED if crashed else S.DRAFTED)
    (bead,) = _beads_for(h, made)
    assert bead.local_only and bead.works_on is None
    assert h.react()["deferred"] == 1
    assert h.ledger.current_request(prior.anchor).state is made.state

    h.beads.published = True
    bead.stale = True
    assert h.react()["redo_claimed"] == 1
    claimed = h.ledger.current_request(prior.anchor)
    assert claimed is not None and claimed.state is S.CLAIMED
    assert not bead.local_only and claimed.bead_id == bead.id
    assert len(h.beads.all()) == 2


def test_redo_holds_for_pause_and_trip(h: Harness) -> None:
    prior = _prepare_redo(h)
    h.block["dispatch"]["enabled"] = False
    assert h.react().get("held") == 1
    assert h.ledger.current_request(prior.anchor).generation == 1

    h.block["dispatch"]["enabled"] = True
    h.ledger.trip("incident")
    assert h.react().get("held") == 1
    assert h.ledger.current_request(prior.anchor).generation == 1

    h.ledger.clear_trip()
    assert h.react().get("redo_claimed") == 1
    assert h.ledger.current_request(prior.anchor).generation == 2


def test_redo_ignores_the_days_count_and_the_review_backlog(h: Harness) -> None:
    prior = _prepare_redo(h)
    h.vault.agent_states = ["review", "review_thin"] * 6
    h.ledger._conn.execute("UPDATE budget SET reservations = 40")
    counts = h.react()
    assert counts.get("redo_claimed") == 1 and not counts.get("held")
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.generation == 2
    assert h.ledger.budget_used(made.budget_day) == 41


def test_redo_holds_when_core_admission_is_paused(h: Harness) -> None:
    prior = _prepare_redo(h)
    h.ledger._set_launch_authority("approved")
    h.admission.paused = True

    assert h.react().get("held") == 1
    assert h.ledger.current_request(prior.anchor).generation == 1

    h.admission.paused = False
    assert h.react().get("redo_claimed") == 1


@pytest.mark.parametrize("machine", ["apollo", "auto"])
def test_a_redo_on_a_moved_task_starts_nothing(h: Harness, machine: str) -> None:
    h.vault.machines = ("athena", "apollo")
    prior = _prepare_redo(h)
    _path, task = h.vault.resolve(prior.anchor)
    task.machine = machine
    beads = len(h.beads.all())

    assert h.react() == {"held": 1}
    assert h.ledger.current_request(prior.anchor).generation == 1
    assert len(h.beads.all()) == beads and h.launcher.submits == []

    task.machine = None
    assert h.react()["redo_claimed"] == 1


def test_a_reserved_redo_reports_that_its_task_moved(h: Harness) -> None:
    h.vault.machines = ("athena", "apollo")
    prior = _prepare_redo(h)
    h.beads.fail_next = True
    assert h.react()["redo_reserved"] == 1
    _path, task = h.vault.resolve(prior.anchor)
    task.machine = "apollo"

    assert h.react()["held"] == 1
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.generation == 2 and made.state is S.HELD
    assert made.reason == "moved to apollo · add #agent to run there"
    assert _beads_for(h, made) == [] and not _claimed_by(h, made)
    assert h.launcher.submits == []


def test_redo_rechecks_route_before_retrying_failed_draft(h: Harness) -> None:
    prior = _prepare_redo(h)
    h.beads.fail_next = True
    first = h.react()
    assert first["redo_reserved"] == 1
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.state is S.RESERVED
    payloads_before_hold = len(h.beads.payloads)
    budget_after_reserve = h.ledger.budget_used(made.budget_day)
    h.directory.stores["bob-cli"] = UNKNOWN

    held = h.react()

    made = h.ledger.current_request(prior.anchor)
    assert held.get("held") == 1
    assert made is not None and made.state is S.HELD
    assert made.reason == STORE_VISIBILITY_UNKNOWN
    assert len(h.beads.payloads) == payloads_before_hold
    assert not any(
        claim.get("request") == made.request_id for claim in h.vault.claims.values()
    )

    h.directory.stores.pop("bob-cli", None)
    resumed = h.react()
    made = h.ledger.current_request(prior.anchor)
    assert resumed["redo_claimed"] == 1
    assert made is not None and made.state is S.CLAIMED
    assert h.ledger.budget_used(made.budget_day) == budget_after_reserve
    assert (
        len([bead for bead in h.beads.all() if bead.external_ref == made.external_ref])
        == 1
    )
    assert h.beads.get(made.bead_id).derives_from == prior.bead_id


@pytest.mark.parametrize("field", ["request_digest", "generation"])
def test_redo_refuses_adoption_with_digest_or_generation_mismatch(
    h: Harness, field: str
) -> None:
    prior = _prepare_redo(h, f"change-{field}")
    h.beads.crash_after_create = True
    h.react()
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.state is S.RESERVED
    stored = next(
        bead for bead in h.beads.all() if bead.external_ref == made.external_ref
    )
    stored.fields[field] = "wrong-value"

    h.react()

    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.state is S.HELD
    assert made.reason == "conflicting_generation"
    assert made.bead_id is None
    assert (
        len([bead for bead in h.beads.all() if bead.external_ref == made.external_ref])
        == 1
    )


def test_redo_refuses_ambiguous_adoption(h: Harness) -> None:
    prior = _prepare_redo(h, "change-ambiguous")
    h.beads.crash_after_create = True
    h.react()
    made = h.ledger.current_request(prior.anchor)
    assert made is not None
    import copy

    duplicate = copy.deepcopy(
        next(bead for bead in h.beads.all() if bead.external_ref == made.external_ref)
    )
    duplicate.id = f"{duplicate.id}-duplicate"
    h.beads.stores[made.destination.key].append(duplicate)

    h.react()

    assert h.ledger.current_request(prior.anchor).state is S.HELD
    assert h.ledger.current_request(prior.anchor).reason == "conflicting_generation"
    assert (
        len([bead for bead in h.beads.all() if bead.external_ref == made.external_ref])
        == 2
    )


def test_redo_refuses_bead_owned_by_another_generation(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    prior = _prepare_redo(h, "change-owned")
    h.beads.crash_after_create = True
    h.react()
    made = h.ledger.current_request(prior.anchor)
    assert made is not None
    monkeypatch.setattr(h.ledger, "request_for_bead", lambda _bead_id: prior)

    h.react()

    assert h.ledger.current_request(prior.anchor).state is S.RESERVED
    assert not any(
        claim.get("request") == made.request_id for claim in h.vault.claims.values()
    )


def test_redo_is_idempotent_across_crashes(h: Harness) -> None:
    request = h.claim_one()
    request = h.to_review(request)
    assert request.bead_id is not None
    h.vault.set_note_state(request.bead_id, "review")
    h.vault.set_change_request(request.bead_id, "change-9", "again please")
    first = h.react()
    assert first["redo_reserved"] == 1
    current = h.ledger.current_request(request.anchor)
    assert current is not None
    # A second tick with the same change ID reuses the generation.
    second = h.react()
    assert second.get("redo_reserved", 0) == 0
    assert h.ledger.current_request(request.anchor).request_id == current.request_id


def test_redo_of_non_terminal_is_ignored(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.vault.set_change_request(request.bead_id, "change-2", "too early")
    counts = h.react()
    assert counts.get("redo_reserved", 0) == 0
    assert h.ledger.current_request(request.anchor).request_id == request.request_id


def test_redo_under_gate_and_approved_claims_for_gates_stage(h: Harness) -> None:
    # Both authorities leave N+1 CLAIMED; the gates stage gates or grants it.
    for authority in ("gate", "approved"):
        h.ledger._set_launch_authority(authority)
    request = h.claim_one()
    request = h.to_review(request)
    assert request.bead_id is not None
    h.vault.set_note_state(request.bead_id, "review")
    h.vault.set_change_request(request.bead_id, "change-3", "feedback here")
    h.react()
    nxt = h.ledger.current_request(request.anchor)
    assert nxt is not None and nxt.state is S.CLAIMED


# --------------------------------------------------------------------------- #
# Research mode redo and drop
# --------------------------------------------------------------------------- #


def test_research_redo_preserves_mode_size_linker_and_derives_from(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"research": True}
    h.block["research"] = {"linker": True}
    monkeypatch.setattr(
        "bob_sase.enforcement.detect_research_swarm_macro", lambda: True
    )
    h.intake(advance=0)
    h.vault.add(
        "bob.md",
        tagged(
            "Compare SQLite engines",
            sase_block=present_block("#research_swarm(linker=true)\n"),
        ),
    )
    h.intake()
    h.intake()
    h.draft_and_claim()
    claimed = h.ledger.requests(S.CLAIMED)
    assert len(claimed) == 1
    first = h.to_review(claimed[0])
    assert first.mode == "research"
    assert first.bead_id is not None

    h.vault.set_note_state(first.bead_id, "review")
    h.vault.set_change_request(first.bead_id, "chg-research-1", "Include WAL stats")
    counts = h.react()
    assert counts["redo_reserved"] == 1
    assert counts["redo_drafted"] == 1
    assert counts["redo_claimed"] == 1

    nxt = h.ledger.current_request(first.anchor)
    assert nxt is not None and nxt.state is S.CLAIMED
    assert nxt.mode == "research"
    assert nxt.generation == 2
    assert nxt.bead_id is not None and nxt.bead_id != first.bead_id

    bead = h.beads.get(nxt.bead_id)
    assert bead.fields["mode"] == "research"
    assert bead.fields["research_linker"] == "true"
    assert bead.size == "medium"
    assert bead.derives_from == first.bead_id
    assert bead.fields["requested_changes"] == "Include WAL stats"
    assert h.vault.claims[nxt.bead_id]["mode"] == "research"
    assert h.vault.claims[nxt.bead_id]["size"] == "medium"


@pytest.mark.parametrize("clan", ["bob-cli-1", "research.bob-cli-1", None])
@pytest.mark.parametrize("plans", [False, True])
def test_research_drop_checks_the_bead_owners_live_status(
    h: Harness, monkeypatch: pytest.MonkeyPatch, plans: bool, clan: str | None
) -> None:
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"research": True, "plan": True}
    monkeypatch.setattr(
        "bob_sase.enforcement.detect_research_swarm_macro", lambda: True
    )
    h.intake(advance=0)
    h.vault.add(
        "bob.md",
        tagged(
            "Survey vector stores",
            sase_block=present_block(
                "#research_swarm(plan=true)\n" if plans else "#research_swarm\n"
            ),
        ),
    )
    h.intake()
    h.intake()
    h.draft_and_claim()
    req = h.ledger.requests(S.CLAIMED)[0]
    assert req.bead_id is not None
    # Nothing recorded an owner yet, so it may run under either name.
    assert req.bead_id == "bob-cli-1" and req.lead_agent is None
    role = "plan" if plans else "final"
    names = [f"bob-cli-1.{role}", f"research.bob-cli-1.{role}"]
    if clan is not None:
        h.agents.seed(f"{clan}.{role}", is_live=True)
        names = names[: names.index(f"{clan}.{role}") + 1]
    h.vault.set_note_state(req.bead_id, "dropped")
    counts = h.react()
    assert counts["dropped"] == 1
    assert h.agents.finds == names
    updated = h.ledger.request(req.request_id)
    assert updated is not None
    assert updated.state is S.DROPPED
    assert updated.lead_agent is None
    # A live owner leaves the bead open (`left_open`) instead of closing it.
    assert updated.bead_settled == ("closed" if clan is None else "left_open")
    assert h.beads.get(req.bead_id).status == ("closed" if clan is None else "open")


def test_drop_with_attached_live_worker_never_kills_it(
    h: Harness, tmp_path: Path
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    arts = tmp_path / "20261215170000"
    arts.mkdir()
    request = _stamp_attached(h, request, agent="1o3", run=arts.name)
    h.agents.seed("1o3", is_live=True, artifacts_dir=arts)
    h.vault.set_note_state(request.bead_id, "dropped")
    h.tick()
    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.bead_settled == "left_open"
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and not bead.is_closed
    assert request.bead_id not in h.agents.finds
    assert "1o3" in h.agents.finds


def test_drop_ignores_recycled_short_name(h: Harness, tmp_path: Path) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    spoof = tmp_path / "other-run"
    spoof.mkdir()
    request = _stamp_attached(h, request, agent="1o3", run="orig-run")
    h.agents.seed("1o3", is_live=True, artifacts_dir=spoof)
    h.vault.set_note_state(request.bead_id, "dropped")
    h.tick()
    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.bead_settled == "closed"
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and bead.is_closed


def test_drop_attached_later_turn_matches_bound_bead(
    h: Harness, tmp_path: Path
) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    later = tmp_path / "20261215180000"
    later.mkdir()
    (later / "agent_meta.json").write_text(
        f'{{"bead_id": "{request.bead_id}"}}', encoding="utf-8"
    )
    request = _stamp_attached(h, request, agent="1o3", run="20261215170000")
    h.agents.seed("1o3", is_live=True, artifacts_dir=later)
    h.vault.set_note_state(request.bead_id, "dropped")
    h.tick()
    dropped = h.ledger.request(request.request_id)
    assert dropped is not None and dropped.state is S.DROPPED
    assert dropped.bead_settled == "left_open"
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and not bead.is_closed


def test_redo_of_claimed_generation_holds_when_not_dispatchable(h: Harness) -> None:
    request = h.claim_one()
    request = h.to_review(request)
    assert request.bead_id is not None
    request = _stamp_attached(h, request, agent="worker-1", run="20261215170000")
    h.vault.set_note_state(request.bead_id, "review")
    h.vault.set_change_request(request.bead_id, "change-claimed", "please fix")
    h.directory.stores["bob-cli"] = UNKNOWN
    counts = h.react()
    assert counts.get("held") == 1
    current = h.ledger.current_request(request.anchor)
    assert current is not None
    assert current.request_id == request.request_id
    assert current.generation == 1
    assert current.state is S.REVIEW
    assert h.launcher.submits == []


@pytest.mark.parametrize("fresh", [PUBLIC, UNKNOWN], ids=["public", "unknown"])
def test_text_only_redo_never_drafts_a_private_scope_on_fresh_public_beads(
    h: Harness, fresh: StoreVisibility
) -> None:
    """The cached mode stays private while the actual bead store moved."""
    prior = _prepare_redo(h)
    h.block["allow_public"] = True
    h.directory.beads_store = lambda _project: fresh  # type: ignore[attr-defined]

    h.react()

    # Only the prior bead exists: the redo created and uploaded nothing.
    assert [bead.id for bead in h.beads.all()] == [prior.bead_id]
    assert h.image_uploader.uploads == 0
    current = h.ledger.current_request(prior.anchor)
    assert current is not None and current.state is not S.CLAIMED
    assert h.launcher.submits == []


def _live(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h.block["live_updates"] = {"enabled": True}
    monkeypatch.setattr(
        "bob_sase.sase_api.task_updates_available", lambda: True, raising=True
    )


@pytest.mark.parametrize("live", [False, True])
def test_a_redo_whose_task_is_edited_meanwhile(
    h: Harness, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    prior = _prepare_redo(h)
    if live:
        _live(h, monkeypatch)
    _, task = h.vault.resolve(prior.anchor)
    task.images = ["one.png"]
    real = h.vault.request_image

    def export(*args: Any, **values: Any) -> Any:
        monkeypatch.setattr(h.vault, "request_image", real)
        task.title = "Fix every leak"
        return real(*args, **values)

    monkeypatch.setattr(h.vault, "request_image", export)
    h.react()
    current = h.ledger.current_request(prior.anchor)
    assert current is not None and len(h.beads.all()) == 1
    # Only the next draft has the new words, so there is nothing to ask about.
    assert current.state is (S.RESERVED if live else S.HELD)
    if live:
        assert h.react()["redo_claimed"] == 1
        assert "Fix every leak" in h.beads.all()[1].fields["bob_task"]


@pytest.mark.parametrize("live", [False, True])
def test_a_redo_bead_that_a_crash_left_is_adopted_after_an_edit(
    h: Harness, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    prior = _prepare_redo(h)
    if live:
        _live(h, monkeypatch)
    h.beads.crash_after_create = True
    h.react()
    _, task = h.vault.resolve(prior.anchor)
    task.images = ["one.png"]
    h.react()
    current = h.ledger.current_request(prior.anchor)
    assert current is not None and len(h.beads.all()) == 2
    if live:
        assert current.state is S.CLAIMED and current.mirror_digest is None
    else:
        assert (current.state, current.reason) == (S.HELD, "manifest_mismatch")


def test_redo_drafts_flicker_video_in_generation_two(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fakes.fake_bob import fixture_json
    from fakes.fake_vault import enable_video_export

    prior = _prepare_redo(h)
    enable_video_export(h.vault, monkeypatch)
    _, task = h.vault.resolve(prior.anchor)
    task.mirror = fixture_json("mirror_flicker.json")["snapshot"]
    assert h.react()["redo_claimed"] == 1
    current = h.ledger.current_request(prior.anchor)
    assert current and current.generation == 2 and current.bead_id != prior.bead_id
    assert current.bead_id and current.mirror_digest
    bead = h.beads.get(current.bead_id)
    assert [item["name"] for item in bead.attachments] == ["video-1.mp4"]
    assert "Notes:\n- video-1.mp4" in bead.fields["bob_task"]
    assert "@attachment:video-1.mp4" in bead.initial_note
    assert len(h.beads.all()) == 2 and h.image_uploader.uploads == 1


def test_redo_holds_the_new_generation_until_the_mirror_is_complete(h: Harness) -> None:
    from fakes.fake_bob import fixture_json

    prior = _prepare_redo(h)
    _, task = h.vault.resolve(prior.anchor)
    task.mirror = fixture_json("mirror_flicker.json")["snapshot"]
    task.mirror["attachments"][0].update(
        kind="file", ext="zip", path="file/private.zip"
    )
    assert h.react()["held"] == 1
    current = h.ledger.current_request(prior.anchor)
    assert current and current.state is S.HELD and current.generation == 2
    assert current.reason == "attachment_unsupported"
    assert len(h.beads.all()) == 1 and h.image_uploader.uploads == 0
    task.mirror = None
    assert h.react()["redo_claimed"] == 1
    assert len(h.beads.all()) == 2


# --------------------------------------------------------------------------- #
# Redo keeps its reserved sase recipe intact
# --------------------------------------------------------------------------- #

ONE = "echo one\n"
TWO = "echo two\n"


def _block_redo(h: Harness, change_id: str, *, block: str | None) -> Request:
    """A reviewed generation whose redo will capture ``block`` (or none)."""
    h.analyzer = FakeSaseBlockAnalyzer(default=SaseBlockAnalysisFacts())
    prior = _prepare_redo(h, change_id)
    _path, task = h.vault.resolve(prior.anchor)
    task.sase_block = None if block is None else present_block(block)
    return prior


def _set_block(h: Harness, prior: Request, block: str | None) -> None:
    _path, task = h.vault.resolve(prior.anchor)
    task.sase_block = None if block is None else present_block(block)


def _beads_for(h: Harness, made: Request) -> list[Any]:
    return [bead for bead in h.beads.all() if bead.external_ref == made.external_ref]


def _claimed_by(h: Harness, made: Request) -> bool:
    return any(
        claim.get("request") == made.request_id for claim in h.vault.claims.values()
    )


@pytest.mark.parametrize(
    ("reserved", "drifted"),
    [(ONE, TWO), (ONE, None), (None, TWO)],
    ids=["edit", "remove", "add"],
)
def test_redo_holds_when_the_live_recipe_drifts_after_reservation(
    h: Harness, reserved: str | None, drifted: str | None
) -> None:
    prior = _block_redo(h, "change-drift", block=reserved)
    h.beads.fail_next = True
    first = h.react()
    assert first["redo_reserved"] == 1
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.state is S.RESERVED
    assert made.sase_block_digest == (
        None if reserved is None else sase_block_digest(reserved)
    )
    budget = h.ledger.budget_used(made.budget_day)
    payloads = len(h.beads.payloads)

    _set_block(h, prior, drifted)
    for _ in range(2):
        h.react()
        made = h.ledger.current_request(prior.anchor)
        assert made is not None and made.state is S.HELD
        assert made.reason == CHANGED
        assert made.bead_id is None
        assert len(h.beads.payloads) == payloads
        assert _beads_for(h, made) == []
        assert not _claimed_by(h, made)
        assert h.ledger.budget_used(made.budget_day) == budget
        assert h.ledger.current_request(prior.anchor).generation == 2

    # Restoring the reserved recipe resumes the same generation once.
    _set_block(h, prior, reserved)
    resumed = h.react()
    made = h.ledger.current_request(prior.anchor)
    assert resumed["redo_claimed"] == 1
    assert made is not None and made.state is S.CLAIMED and made.generation == 2
    assert h.ledger.budget_used(made.budget_day) == budget
    (bead,) = _beads_for(h, made)
    if reserved is None:
        assert "sase_block" not in bead.fields
    else:
        assert bead.fields["sase_block"] == reserved
        assert bead.fields["sase_block_digest"] == sase_block_digest(reserved)


def test_redo_with_an_unchanged_recipe_recovers_after_a_failed_draft(
    h: Harness,
) -> None:
    prior = _block_redo(h, "change-steady", block=ONE)
    h.beads.fail_next = True
    h.react()
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.state is S.RESERVED
    budget = h.ledger.budget_used(made.budget_day)

    counts = h.react()

    made = h.ledger.current_request(prior.anchor)
    assert counts["redo_claimed"] == 1
    assert made is not None and made.state is S.CLAIMED
    assert made.sase_block_digest == sase_block_digest(ONE)
    assert h.ledger.budget_used(made.budget_day) == budget
    (bead,) = _beads_for(h, made)
    assert bead.fields["sase_block"] == ONE
    assert bead.derives_from == prior.bead_id


@pytest.mark.parametrize("field", ["text", "digest", "none"])
def test_redo_recovered_bead_must_carry_the_reserved_recipe(
    h: Harness, field: str
) -> None:
    prior = _block_redo(h, f"change-crash-{field}", block=ONE)
    h.beads.crash_after_create = True
    h.react()
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.state is S.RESERVED
    budget = h.ledger.budget_used(made.budget_day)
    (stored,) = _beads_for(h, made)
    if field == "text":
        stored.fields["sase_block"] = "echo tampered\n"
    elif field == "digest":
        stored.fields["sase_block_digest"] = "sha256:" + "0" * 64

    counts = h.react()

    made = h.ledger.current_request(prior.anchor)
    assert made is not None
    assert len(_beads_for(h, made)) == 1
    assert h.ledger.budget_used(made.budget_day) == budget
    if field == "none":
        # An untouched recovered bead is adopted once and bound.
        assert counts["redo_claimed"] == 1
        assert made.state is S.CLAIMED and made.bead_id == stored.id
        return
    assert made.state is S.HELD and made.reason == CHANGED
    assert made.bead_id is None
    assert not _claimed_by(h, made)


def test_redo_never_binds_a_drafted_bead_whose_recipe_was_tampered(
    h: Harness,
) -> None:
    prior = _block_redo(h, "change-drafted", block=ONE)
    h.vault.fail_next["claim"] = "lock_busy"
    h.react()
    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.state is S.DRAFTED
    assert made.bead_id is not None
    h.beads.get(made.bead_id).fields["sase_block"] = "echo tampered\n"

    h.react()

    made = h.ledger.current_request(prior.anchor)
    assert made is not None and made.state is S.HELD
    assert made.reason == CHANGED
    assert not _claimed_by(h, made)
    assert len(_beads_for(h, made)) == 1


@pytest.mark.parametrize("stopped", [None, "reserved", "drafted", "bound"])
def test_an_interrupted_redo_follows_its_task_and_leaves_a_new_one_alone(
    h: Harness, monkeypatch: pytest.MonkeyPatch, stopped: str | None
) -> None:
    """The task moves, and a new one takes its block ID, before the redo is bound."""
    prior = _prepare_redo(h)
    assert prior.bead_id is not None
    _path, old = h.vault.resolve(prior.anchor)
    with monkeypatch.context() as crash:
        if stopped == "reserved":
            crash.setattr(h.beads, "draft", _fail)
        else:
            claim = h.vault.claim

            def bind(**kwargs: Any) -> Any:
                if stopped == "bound":
                    claim(**kwargs)
                raise h.vault._error("bind", "lock_busy", "busy", exit=1)

            crash.setattr(h.vault, "claim", bind)
        if stopped is not None:
            h.react()
    redo = h.ledger.request_for_change("change-safety")
    if stopped is None:
        assert redo is None
    else:
        assert redo is not None
        assert redo.state is (S.RESERVED if stopped == "reserved" else S.DRAFTED)

    h.vault.notes["bob.md"].remove(old)
    h.vault.add("garden.md", old)
    at = h.vault.locator("garden.md", old)
    for bead in (prior.bead_id, redo and redo.bead_id):
        if bead in h.vault.claims:
            h.vault.claims[bead]["task"] = at
    (new,) = h.vault.add("bob.md", tagged("Buy a hose", block_id=old.block_id))
    for _ in range(2):
        # The redo comes first, while its address still names the new task.
        h.react()
        assert new.links == [] and "hose" not in _bead_text(h)
        h.intake()
    h.react()
    h.draft_and_claim()

    made = h.ledger.request_for_change("change-safety")
    assert made is not None
    assert redo is None or made.request_id == redo.request_id
    assert (made.anchor, made.generation, made.state) == (at, 2, S.CLAIMED)
    assert old.links == [f"agents/2026/{made.bead_id}"]
    assert h.beads.get(made.bead_id).derives_from == prior.bead_id
    assert "Pictures copy" in h.beads.get(made.bead_id).fields["bob_task"]
    own = h.ledger.current_request(prior.anchor)
    assert own is not None and own.generation == 1 and own.redo_change_id is None
    assert new.links == [f"agents/2026/{own.bead_id}"]
    assert "requested_changes" not in h.beads.get(own.bead_id).fields
    assert len(h.beads.all()) == 3


def _fail(*_args: Any, **_kwargs: Any) -> Any:
    raise SaseApiError("bead_draft")


def _bead_text(h: Harness) -> str:
    return "\n".join(f"{bead.title}\n{bead.fields}" for bead in h.beads.all())
