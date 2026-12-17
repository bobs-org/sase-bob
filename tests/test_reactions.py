"""Bridge reactions: accept, drop, redo, and size/visibility backfill."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.config import parse_config
from bob_sase.draft import run_claim, run_draft
from bob_sase.intake import run_intake
from bob_sase.ledger import Ledger, LedgerState, Request
from bob_sase.reactions import run_reactions
from bob_sase.sase_api import FakeAdmission
from bob_sase.sase_client import SaseProject
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_host_completion import FakeHostCompletion
from fakes.fake_vault import FakeVault, tagged
from fakes.sase_data import PROJECTS

S = LedgerState
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")


class Clock:
    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class Directory:
    def __init__(self) -> None:
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return PRIVATE


class Harness:
    def __init__(self, path: Path, clock: Clock) -> None:
        self.clock = clock
        self.vault = FakeVault()
        self.beads = FakeBeads()
        self.gates = FakeGates()
        self.launcher = FakeLauncher()
        self.agents = FakeAgents()
        self.notifier = FakeNotifier()
        self.host_completion = FakeHostCompletion()
        self.admission = FakeAdmission()
        self.directory = Directory()
        self.block: dict[str, Any] = {
            "dispatch_ok": ["bob-cli", "sase"],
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
        )

    def draft_and_claim(self) -> None:
        kw: dict[str, Any] = {
            "ledger": self.ledger,
            "bob": self.vault,
            "directory": self.directory,
            "config": self.config,
            "beads": self.beads,
        }
        run_draft(**kw)
        run_claim(**kw)

    def claim_one(self, title: str = "Fix the leak", path: str = "bob.md") -> Request:
        self.intake(advance=0)
        self.vault.add(path, tagged(title))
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
    counts = h.react()
    assert counts["dropped"] == 1
    assert h.ledger.request(request.request_id).state is S.DROPPED
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and not bead.is_closed


def test_drop_with_live_worker_never_kills_it(h: Harness) -> None:
    request = h.claim_one()
    assert request.bead_id is not None
    h.agents.seed(request.bead_id, is_live=True)
    h.beads.set_status(request.bead_id, "in_progress")
    h.vault.set_note_state(request.bead_id, "dropped")
    counts = h.react()
    assert counts["dropped"] == 1
    assert h.ledger.request(request.request_id).state is S.DROPPED
    bead = h.beads.bead(request.destination.key, request.bead_id)
    assert bead is not None and not bead.is_closed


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
    assert "SENTINEL-xyz" in nxt.description
    assert "Requested changes" in nxt.description
    assert nxt.derives_from == prior_bead
    assert ("derives-from", prior_bead, "redo") in nxt.links
    # Prior note keeps history and points forward; task has one agent link.
    assert h.vault.claims[prior_bead]["next"] == current.bead_id
    _path, task = h.vault.resolve(request.anchor)
    assert len(task.links) == 1 and current.bead_id in task.links[0]
    # Prior bead and return are intact; only N+1 advances.
    assert h.beads.get(prior_bead).description != nxt.description
    assert h.ledger.request(request.request_id).state is S.REVIEW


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
