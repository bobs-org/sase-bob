"""The dispatch ledger's typed state machine.

A tagged task line moves through the **observation** states while intake
works on it (observe, settle, qualify, anchor). Reserving it draws a request
ID and hands it to the **request** states, one row per generation, which the
later stages (draft, claim, gate, launch, harvest) move on to a terminal
state. :func:`check_transition` is the only judge of a legal move; the ledger
calls it inside the same transaction as its compare-and-set.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from bob_sase.errors import BobSaseError


class LedgerState(StrEnum):
    """Every state the ledger records, in pipeline order."""

    # Observation states (no request ID yet).
    OBSERVED = "observed"
    SETTLED = "settled"
    REFUSED = "refused"
    ANCHORED = "anchored"
    # Request states (one row per generation).
    RESERVED = "reserved"
    DRAFTED = "drafted"
    CLAIMED = "claimed"
    GATED = "gated"
    LAUNCHING = "launching"
    LAUNCHED = "launched"
    HELD = "held"
    REVOKED = "revoked"
    # Terminal request states.
    REVIEW = "review"
    REVIEW_THIN = "review_thin"
    DECLINED = "declined"
    FAILED = "failed"
    DROPPED = "dropped"
    ACCEPTED = "accepted"


S = LedgerState

#: A re-tag, redo or restart after withdrawal can replace a terminal generation.
TERMINAL_STATES: Final = frozenset(
    {S.REVIEW, S.REVIEW_THIN, S.DECLINED, S.FAILED, S.DROPPED, S.ACCEPTED}
)
#: States whose rows must carry a reason (``Held · reason``, a refusal row).
REASON_REQUIRED: Final = frozenset({S.REFUSED, S.HELD, S.REVOKED})
#: States a held request can return to: only the one it was held from.
HOLDABLE: Final = frozenset({S.RESERVED, S.DRAFTED, S.CLAIMED, S.GATED})
#: Leaving ``launching`` for one of these counts a failed launch.
LAUNCH_FAILURES: Final = frozenset({S.GATED, S.REVOKED, S.FAILED})

_HARVESTED: Final = frozenset({S.REVIEW, S.REVIEW_THIN, S.DECLINED, S.FAILED})

#: Legal moves. A self-move (``refused -> refused``, ``anchored -> anchored``,
#: ``held -> held``) rewrites the reason without changing state.
OBSERVATION_FLOW: Final[Mapping[LedgerState, frozenset[LedgerState]]] = (
    MappingProxyType(
        {
            S.OBSERVED: frozenset({S.SETTLED}),
            S.SETTLED: frozenset({S.OBSERVED, S.REFUSED, S.ANCHORED}),
            S.REFUSED: frozenset({S.OBSERVED, S.REFUSED, S.ANCHORED}),
            S.ANCHORED: frozenset({S.OBSERVED, S.REFUSED, S.ANCHORED, S.RESERVED}),
            S.RESERVED: frozenset({S.OBSERVED}),
        }
    )
)
REQUEST_FLOW: Final[Mapping[LedgerState, frozenset[LedgerState]]] = MappingProxyType(
    {
        S.RESERVED: frozenset({S.DRAFTED, S.HELD, S.DROPPED}),
        S.DRAFTED: frozenset({S.CLAIMED, S.HELD, S.DROPPED}),
        S.CLAIMED: frozenset({S.GATED, S.HELD, S.DROPPED, S.LAUNCHED, S.REVOKED}),
        S.GATED: frozenset({S.LAUNCHING, S.HELD, S.REVOKED, S.DROPPED}),
        S.LAUNCHING: frozenset(
            {S.LAUNCHED, S.GATED, S.HELD, S.REVOKED, S.FAILED, S.DROPPED}
        ),
        S.LAUNCHED: _HARVESTED | {S.DROPPED},
        # Grant-backed holds resume at claimed, or become launched once
        # harvest proves the generation, without passing through launching.
        S.HELD: HOLDABLE | {S.HELD, S.REVOKED, S.DROPPED, S.LAUNCHED},
        # A request handed to triage can still be launched from its bead.
        S.REVOKED: _HARVESTED | {S.LAUNCHED, S.DROPPED},
        **{state: frozenset() for state in TERMINAL_STATES},
        # Card reactions: Accept moves a reviewed generation to accepted;
        # Drop moves a reviewed (or declined/failed) generation to dropped.
        # `Ledger.take_over`, `resume_swarm` and `correct_coderless` make the other
        # moves from declined and failed, each behind its own proof.
        S.REVIEW: frozenset({S.ACCEPTED, S.DROPPED}),
        S.REVIEW_THIN: frozenset({S.ACCEPTED, S.DROPPED}),
        S.DECLINED: frozenset({S.DROPPED}),
        S.FAILED: frozenset({S.REVIEW, S.REVIEW_THIN, S.DECLINED, S.DROPPED}),
    }
)
#: States an observation row can hold. ``RESERVED`` marks an observation
#: handed to a request; its ``request_id`` names that request.
OBSERVATION_STATES: Final = frozenset(OBSERVATION_FLOW)
#: States a request row can hold.
REQUEST_STATES: Final = frozenset(REQUEST_FLOW)


class LedgerError(BobSaseError):
    """The dispatch ledger refused an operation."""


class IllegalTransitionError(LedgerError):
    """A move the state machine does not allow."""


class StaleStateError(LedgerError):
    """Compare-and-set lost: the row is no longer in the expected state."""


def check_transition(
    flow: Mapping[LedgerState, frozenset[LedgerState]],
    current: LedgerState,
    target: LedgerState,
    *,
    held_from: LedgerState | None = None,
    reason: str | None = None,
) -> None:
    """Raise :class:`IllegalTransitionError` unless ``current -> target`` is legal."""
    if current not in flow:
        raise IllegalTransitionError(f"{current} is not a state of this row")
    if target not in flow[current]:
        raise IllegalTransitionError(f"{current} -> {target} is not a legal move")
    if current is S.HELD and target in HOLDABLE and target is not held_from:
        raise IllegalTransitionError(
            f"a request held from {held_from} cannot resume at {target}"
        )
    if target in REASON_REQUIRED and not (reason and reason.strip()):
        raise IllegalTransitionError(f"{target} needs a reason")


__all__ = [
    "HOLDABLE",
    "LAUNCH_FAILURES",
    "OBSERVATION_FLOW",
    "OBSERVATION_STATES",
    "REASON_REQUIRED",
    "REQUEST_FLOW",
    "REQUEST_STATES",
    "TERMINAL_STATES",
    "IllegalTransitionError",
    "LedgerError",
    "LedgerState",
    "StaleStateError",
    "check_transition",
]
