"""Recovery at the two writes of a dispatch bind.

A bead commit can precede its ledger entry. Bob writes the note before the
link, and the link before we record the claim. A task needs the previous
agent's link only once Bob has written it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from bob_sase.errors import BobCommandError
from bob_sase.ledger import Ledger, Request
from bob_sase.ledger import LedgerState as S
from bob_sase.models import CLOSED_LANES, AgentList, AgentNote, AgentRequest
from bob_sase.sase_api import BeadRecord, Beads, SaseApiError
from bob_sase.task_types import BOB_TASK_TYPE

GONE_CODES: Final = frozenset(
    {"task_not_found", "task_closed", "not_a_task", "invalid_locator"}
)


class Notes(Protocol):
    def list_agents(self) -> AgentList: ...

    def request_for_task(self, locator: str) -> AgentRequest: ...


class Conflict(SaseApiError):
    """Neither close this bead nor overwrite this note."""

    def __init__(self) -> None:
        super().__init__("draft_identity")


def owns(request: Request, bead: BeadRecord) -> bool:
    from bob_sase.block_reservation import bead_recipe_matches

    return (
        request.digest_ok
        and bead.issue_type == "task"
        and bead.task_type == BOB_TASK_TYPE
        and bead.external_ref == request.external_ref
        and bead.fields.get("request_digest") == request.digest12
        and bead.fields.get("generation") == str(request.generation)
        and bead.fields.get("mode", "direct") == request.mode
        and bead_recipe_matches(request, bead)
    )


def adoptable(
    ledger: Ledger, request: Request, matches: Sequence[BeadRecord]
) -> BeadRecord | None:
    if len(matches) != 1 or not owns(request, matches[0]):
        return None
    owner = ledger.request_for_bead(matches[0].id)
    if owner is not None and owner.request_id != request.request_id:
        return None
    return matches[0]


def unused(request: Request, bead: BeadRecord) -> bool:
    """Also accept our canceled draft on a retry after the store commit."""
    return (
        owns(request, bead)
        and not bead.assignee
        and bead.return_record is None
        and (
            bead.status == "open" or (bead.is_closed and bead.resolution == "canceled")
        )
    )


def note_for(bob: Notes, request: Request, bead_id: str | None) -> AgentNote | None:
    report = bob.list_agents()
    if report.warnings:
        raise SaseApiError("agent_list")
    matches = [
        note
        for note in report.agents
        if note.request == request.request_id
        or (bead_id and bead_id in (note.stem, note.bead))
    ]
    if len(matches) == 1:
        note = matches[0]
        if (
            note.origin == "dispatch"
            and note.request == request.request_id
            and note.stem == note.bead == bead_id
        ):
            return note
    if matches:
        raise Conflict
    return None


@dataclass(frozen=True)
class Recovery:
    bead: BeadRecord | None
    note: AgentNote | None
    linked: AgentRequest | None

    @property
    def bead_id(self) -> str | None:
        return self.bead.id if self.bead else None

    def withdraw(
        self,
        ledger: Ledger,
        request: Request,
        reason: str,
        *,
        intent: str | None = None,
        closed: bool = False,
    ) -> Request:
        if self.linked:
            raise Conflict
        return ledger.withdraw(
            request.request_id,
            expect=request.state,
            reason=reason,
            intent_digest=intent,
            bead_id=self.bead_id,
            note_state=self.note.state if self.note else None,
            closed=closed
            or bool(
                request.bead_settled == "closed" and self.bead and self.bead.is_closed
            ),
        )


def recover(
    ledger: Ledger,
    bob: Notes,
    beads: Beads,
    request: Request,
    line: AgentRequest | None,
    *,
    canceling: bool = False,
) -> Recovery:
    """Resolve the draft at its original destination, even after an edit.

    Only a cancel that counts (``canceling``) may commit a close of the draft that an
    earlier attempt left in the store. For everyone else this writes nothing there.
    """
    if not request.digest_ok:
        raise Conflict
    project = request.destination.key
    matches = beads.draft(project, request.external_ref, None).matches
    bead = adoptable(ledger, request, matches)
    if bead is None:
        if matches or request.bead_id is not None:
            raise Conflict
    else:
        if request.bead_id not in (None, bead.id) or not unused(request, bead):
            raise Conflict
        if request.bead_id:
            # The lookup by external ref can use a snapshot from early in
            # the tick. Recheck the recorded draft before retiring its owner.
            try:
                fresh = beads.bead(project, request.bead_id, fresh=True)
            except SaseApiError:
                if not canceling or not bead.is_closed:
                    raise
                # A store with an uncommitted close refuses every refresh.
                beads.commit_canceled_draft(project, request)
                fresh = beads.bead(project, request.bead_id, fresh=True)
            if fresh is None or fresh.id != bead.id or not unused(request, fresh):
                raise Conflict
            bead = fresh
        elif bead.works_on and not bead.is_closed:
            confirmed = beads.confirm_run(project, bead)
            if confirmed != bead.id:
                matches = beads.draft(project, request.external_ref, None).matches
                bead = adoptable(ledger, request, matches)
                if bead is None or bead.id != confirmed or not unused(request, bead):
                    raise Conflict
    bead_id = bead.id if bead else None
    note = note_for(bob, request, bead_id)
    linked = line if line and bead_id in line.link_stems else None
    if not linked and note and note.task and note.task != request.anchor:
        # Bob updates the note's backlink when the task moves. The original
        # anchor can be gone or even point at a different task after a sync.
        try:
            other = bob.request_for_task(note.task)
        except BobCommandError as exc:
            if exc.error_code not in GONE_CODES or line is not None:
                raise
        else:
            if bead_id in other.link_stems:
                linked = other
            elif not line or other.locator != line.locator:
                raise Conflict
    if linked and note is None:
        raise Conflict
    if (
        note
        and not linked
        and (
            # Without an open line, a missing link may be a lost claim.
            line is None
            or line.lane in CLOSED_LANES
            or note.state != "claimed"
            or note.next
            or note.gate_id
            or note.launched_at
        )
    ):
        raise Conflict
    return Recovery(bead, note, linked)


def record_claim(ledger: Ledger, request: Request) -> Request:
    """Reconcile a bind whose task write beat the ledger, before handling drift."""
    if request.state is S.HELD and request.held_from is S.DRAFTED:
        request = ledger.transition(request.request_id, expect=S.HELD, to=S.DRAFTED)
    if request.state is not S.DRAFTED:
        raise Conflict
    return ledger.transition(request.request_id, expect=S.DRAFTED, to=S.CLAIMED)


def prior_claim(
    ledger: Ledger, bob: Notes, beads: Beads, current: Request | None
) -> Request | None:
    """Look through consecutive withdrawals, keeping ambiguous legacy links."""
    while current and current.never_claimed:
        if not current.withdrawn:
            if not current.digest_ok:
                return current
            try:
                note = note_for(bob, current, current.bead_id)
            except Conflict:
                return current
            if note is not None:
                return current
        if current.cleanup_pending:
            raise SaseApiError("withdrawal_pending")
        if not current.withdrawn:
            matches = beads.draft(
                current.destination.key, current.external_ref, None
            ).matches
            if matches or current.bead_id:
                bead = adoptable(ledger, current, matches)
                if (
                    bead is None
                    or bead.id != current.bead_id
                    or not bead.is_closed
                    or bead.close_provenance
                    or not unused(current, bead)
                ):
                    return current
        current = ledger.previous(current)
    return current
