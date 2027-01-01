"""Which cards a new agent may take over, as far as the ledger knows.

Harvest (:mod:`bob_sase.harvest`) and a claim by bead (:mod:`bob_sase.claim_bead`) ask
the same questions here, so that they never disagree about a card.
"""

from __future__ import annotations

from typing import Final

from bob_sase.gateway import bob_supports_coderless_resume, bob_supports_resume
from bob_sase.ledger import Ledger, LedgerState, Request
from bob_sase.models import ACTIVE_AGENT_STATES, AgentNote

S = LedgerState

#: The reason on a Declined card whose plan was approved without starting its coder.
CODERLESS: Final = "plan committed without coder"
_REVIEWED: Final = frozenset({"review", "review_thin"})
#: What the card of a coderless request can say once a takeover or a return has reached
#: it, but not the ledger. Nothing else moves the card of a declined request to these.
_CARD_MOVED_ON: Final = ACTIVE_AGENT_STATES | _REVIEWED


def is_coderless(request: Request) -> bool:
    """Whether the request is declined only because nobody started its coder.

    An agent that declines the task leaves its own reason. The card moves before the
    ledger does, so a stop between the two leaves a declined request whose card is
    already past that reason.
    """
    if request.state is not S.DECLINED or not request.single_worker:
        return False
    if request.note_state == "declined":
        return request.note_reason == CODERLESS
    return request.note_state in _CARD_MOVED_ON


def is_current(ledger: Ledger, request: Request) -> bool:
    """Whether the card is the task's current one, and nobody canceled the task."""
    if (
        request.bead_id is None
        or not request.has_note
        or request.note_state == "dropped"
        or request.cancel_seen_at is not None
    ):
        return False
    current = ledger.current_request(request.anchor)
    return current is not None and current.request_id == request.request_id


def may_resume(ledger: Ledger, request: Request) -> bool:
    """Whether a new run may move this ended card back to work."""
    ended = request.state is S.FAILED or (
        is_coderless(request) and request.note_state not in _REVIEWED
    )
    return ended and is_current(ledger, request)


def note_may_resume(request: Request, note: AgentNote | None) -> bool:
    """Whether the card itself, as bob has it, allows what the ledger does."""
    if note is None:
        return True
    if note.state == "dropped" or note.is_logged or note.next is not None:
        return False
    if request.state is not S.DECLINED or note.is_active:
        return True
    # An older bob does not list the reason. The ledger has it either way.
    return (
        note.state == "declined"
        and note.outcome is None
        and note.reason in (None, CODERLESS)
    )


def bob_can_resume(bob: object | None, request: Request) -> bool:
    """Whether this bob can move this card back to work."""
    if request.state is S.DECLINED:
        return bob_supports_coderless_resume(bob)
    return bob_supports_resume(bob)


__all__ = [
    "CODERLESS",
    "bob_can_resume",
    "is_coderless",
    "is_current",
    "may_resume",
    "note_may_resume",
]
