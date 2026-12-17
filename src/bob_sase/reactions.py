"""Bridge reactions: accept, drop, redo, and size/visibility backfill.

The card acts through the human-only ``bob agents`` verbs; the bridge keeps
the ledger truthful. This stage runs every tick (intake on or off), before
harvest, so a dropped note never gets overwritten:

- **Accept.** An ``accepted`` note moves its generation to ledger ``accepted``.
  It no longer counts as unreviewed (only ``review``/``review_thin`` do).
- **Drop.** A ``dropped`` note moves its generation to ledger ``dropped``.
  Before launch the bridge closes a still-open bead ``canceled``, cancels the
  pending gate or revokes the grant, then moves the ledger. After Review it
  moves the ledger only. A live worker runs to completion and is never
  killed; the note stays dropped and harvest skips terminal rows.
- **Redo.** A ``change_request`` on a terminal generation mints N+1: reserve
  with ``supersedes``, draft a bead carrying the snapshot plus the feedback
  fenced as data with a ``derives-from`` link, claim with
  ``bind --supersedes``, then leave launch to the gates stage (a gate under
  ``gate``, a grant under ``approved``). Idempotent by change-request ID
  across crashes; a non-terminal generation's redo is ignored.
- **Size and visibility.** Claims already write both (see ``draft``); harvest
  backfills them on any non-terminal or review-state dispatch note that lacks
  them.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from bob_sase.config import BobSaseConfig
from bob_sase.draft import bead_redo_draft
from bob_sase.errors import BobCommandError, BobSaseError
from bob_sase.intake import DIRECT_MODE
from bob_sase.ledger import Ledger, LedgerState, Request
from bob_sase.ledger.store import BudgetExhaustedError, DigestCollisionError
from bob_sase.models import AgentList, AgentNote, AgentRequest
from bob_sase.sase_api import Admission, Beads, Gates, SaseApiError
from bob_sase.sase_api import Agents as SaseAgents
from bob_sase.sase_client import SaseProject
from bob_sase.scan import recheck_destination
from bob_sase.task_types import BOB_DEFAULT_SIZE, BOB_TASK_TYPE
from bob_sase.visibility import StoreVisibility

S = LedgerState

#: Ledger states a redo may start from (bob allows redo from these only).
REDOABLE: Final = frozenset({S.REVIEW, S.REVIEW_THIN, S.DECLINED, S.FAILED})
#: Note states a redo may start from (mirrors the bob-cli guard).
REDOABLE_NOTES: Final = frozenset({"review", "review_thin", "failed", "declined"})
#: Ledger states that count as "after Review" for a drop (terminal post-launch).
POST_REVIEW: Final = frozenset({S.REVIEW, S.REVIEW_THIN, S.DECLINED, S.FAILED})
#: The drop close reason the bead carries.
DROP_CLOSE_REASON: Final = "dropped from the card"
#: Counts this stage reports (``held``/``deferred``/``dropped`` shared with
#: intake and gates; they are omitted here so ``TICK_COUNT_KEYS`` stays unique).
REACTION_COUNT_KEYS: Final = (
    "accepted",
    "redo_reserved",
    "redo_drafted",
    "redo_claimed",
    "backfilled",
)

DROP_LANE_TRIP: Final = "unintended settlement"


class ReactionBob(Protocol):
    """The ``bob`` verbs reactions call."""

    def list_agents(self) -> AgentList: ...

    def request_for_task(self, locator: str) -> AgentRequest: ...

    def claim(
        self,
        *,
        task: str,
        bead: str,
        request: str,
        expect: str | None = None,
        project: str | None = None,
        mode: str | None = None,
        size: str | None = None,
        visibility: str | None = None,
        supersedes: str | None = None,
    ) -> object: ...

    def dispatch_update(
        self,
        *,
        agent: str,
        request: str,
        state: str,
        reason: str | None = None,
        size: str | None = None,
        visibility: str | None = None,
    ) -> object: ...


class ReactionDirectory(Protocol):
    """Projects and store visibility, read lazily like the tick."""

    def projects(self) -> Sequence[SaseProject]: ...

    def visibility(self, project: SaseProject) -> StoreVisibility: ...


@dataclass
class Reactor:
    """One reactions pass over the ledger (the caller holds the lock)."""

    ledger: Ledger
    bob: ReactionBob
    directory: ReactionDirectory | None
    config: BobSaseConfig
    beads: Beads
    gates: Gates
    agents: SaseAgents
    admission: Admission | None = None
    counts: Counter[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.counts is None:
            self.counts = Counter()

    def run(self) -> Mapping[str, int]:
        try:
            notes = self.bob.list_agents()
        except (BobCommandError, BobSaseError):
            self.counts["deferred"] += 1
            return dict(self.counts)
        by_stem = {note.stem: note for note in notes.agents}
        for request in self.ledger.requests():
            try:
                self._react_one(request, by_stem)
            except (BobCommandError, SaseApiError):
                self.counts["deferred"] += 1
            except Exception:
                self.counts["deferred"] += 1
        return dict(self.counts)

    # ------------------------------------------------------------------ #
    # One request
    # ------------------------------------------------------------------ #

    def _react_one(self, request: Request, by_stem: dict[str, AgentNote]) -> None:
        if request.bead_id is None:
            return
        note = by_stem.get(request.bead_id)
        if note is None:
            return
        # Never touch manual-bind notes: only dispatch claims react. A missing
        # origin (old bob) is treated as dispatch-owned when the ledger owns it.
        if note.origin is not None and note.origin != "dispatch":
            return
        if note.state == "accepted":
            self._accept(request)
            return
        if note.state == "dropped":
            self._drop(request, note)
            return
        # Size/visibility backfill for live and review-state notes.
        self._backfill(request, note)
        # Redo: a change request on a terminal generation.
        if note.change_request is not None:
            self._redo(request, note)

    # ------------------------------------------------------------------ #
    # Accept
    # ------------------------------------------------------------------ #

    def _accept(self, request: Request) -> None:
        if request.state in (S.REVIEW, S.REVIEW_THIN):
            self.ledger.transition(
                request.request_id, expect=request.state, to=S.ACCEPTED
            )
            self.counts["accepted"] += 1
        elif request.state is S.ACCEPTED:
            return
        elif request.state in POST_REVIEW:
            # Accept is only allowed from review states; anything else keeps
            # the ledger where harvest put it.
            return

    # ------------------------------------------------------------------ #
    # Drop
    # ------------------------------------------------------------------ #

    def _drop(self, request: Request, note: AgentNote) -> None:
        if request.state in (S.DROPPED, S.ACCEPTED):
            return
        if request.state in POST_REVIEW:
            self.ledger.transition(
                request.request_id, expect=request.state, to=S.DROPPED
            )
            self.counts["dropped"] += 1
            return
        # Before launch: close the bead, cancel the gate or revoke the grant,
        # then move the ledger. A live worker runs to completion instead.
        if not self._worker_live(request):
            self._close_bead(request)
        self._cancel_launch(request)
        try:
            self.ledger.transition(
                request.request_id, expect=request.state, to=S.DROPPED
            )
        except Exception:
            # The ledger moved under us (harvest raced the same row); the
            # note stays dropped and the next tick converges.
            self.counts["deferred"] += 1
            return
        self.counts["dropped"] += 1

    def _worker_live(self, request: Request) -> bool:
        if request.bead_id is None:
            return False
        try:
            bead = self.beads.bead(request.destination.key, request.bead_id)
        except SaseApiError:
            bead = None
        if bead is not None and bead.in_progress:
            return True
        try:
            lookup = self.agents.lookup(request.bead_id)
        except Exception:
            return False
        return bool(lookup.agent is not None and lookup.agent.is_live)

    def _close_bead(self, request: Request) -> None:
        if request.bead_id is None:
            return
        try:
            bead = self.beads.bead(request.destination.key, request.bead_id)
        except SaseApiError:
            self.counts["deferred"] += 1
            return
        if bead is None or bead.is_closed:
            return
        try:
            self.beads.close(
                request.destination.key, request.bead_id, reason=DROP_CLOSE_REASON
            )
        except SaseApiError:
            self.counts["deferred"] += 1

    def _cancel_launch(self, request: Request) -> None:
        if request.grant_state not in (None, "revoked", "retired"):
            if self.admission is None:
                self.counts["deferred"] += 1
                return
            try:
                self.admission.revoke(request.destination.key, request.request_id)
            except SaseApiError:
                self.counts["deferred"] += 1
                return
            try:
                self.ledger.annotate(
                    request.request_id, expect=request.state, grant_state="revoked"
                )
            except Exception:
                self.counts["deferred"] += 1
            return
        if request.gate_request_id:
            try:
                self.gates.cancel(request.gate_request_id, reason=DROP_CLOSE_REASON)
            except SaseApiError:
                self.counts["deferred"] += 1

    # ------------------------------------------------------------------ #
    # Redo
    # ------------------------------------------------------------------ #

    def _redo(self, request: Request, note: AgentNote) -> None:
        change = note.change_request
        if change is None:
            return
        if request.state not in REDOABLE:
            return
        if note.state not in REDOABLE_NOTES:
            return
        # Idempotency: a generation already minted for this change request
        # continues where it stopped (after reserve, draft, or claim).
        existing = self.ledger.request_for_change(change.id)
        if existing is not None:
            self._advance_redo(existing, request, note)
            return
        current = self.ledger.current_request(request.anchor)
        if current is None or current.request_id != request.request_id:
            return
        if not self._qualify_redo(request):
            return
        try:
            made = self.ledger.reserve_redo(
                request,
                destination=request.destination,
                visibility=request.visibility,
                fingerprint=request.fingerprint,
                daily_cap=self.config.dispatch.daily_cap,
                change_id=change.id,
            )
        except (BudgetExhaustedError, DigestCollisionError):
            self.counts["deferred"] += 1
            return
        except Exception:
            self.counts["deferred"] += 1
            return
        if made.created:
            self.counts["redo_reserved"] += 1
        self._advance_redo(
            self.ledger.request(made.request.request_id) or made.request, request, note
        )

    def _qualify_redo(self, request: Request) -> bool:
        # Caps: the daily budget and the unreviewed hold gate new generations.
        try:
            from bob_sase.ledger.rows import new_york_day

            if (
                self.ledger.budget_used(new_york_day(self.ledger.now()))
                >= self.config.dispatch.daily_cap
            ):
                return False
        except Exception:
            return False
        # Exposure and route re-check against the persisted destination.
        if self.directory is None:
            return True
        try:
            line = self.bob.request_for_task(request.anchor)
        except (BobCommandError, BobSaseError):
            return False
        try:
            projects = list(self.directory.projects())
            refusals = recheck_destination(
                line,
                request.destination,
                projects=projects,
                config=self.config,
                visibility=self.directory.visibility,
            )
        except Exception:
            return False
        if refusals:
            self.counts["held"] += 1
            return False
        return True

    def _advance_redo(self, made: Request, prior: Request, note: AgentNote) -> None:
        change = note.change_request
        if change is None or not change.feedback:
            return
        feedback = change.feedback
        # After reserve: draft the N+1 bead with feedback + derives-from.
        if made.state is S.RESERVED:
            if not self._draft_redo(made, prior, feedback):
                return
            made = self.ledger.request(made.request_id) or made
        # After draft: claim with supersedes + size/visibility.
        if made.state is S.DRAFTED:
            if not self._claim_redo(made, prior):
                return
            self.counts["redo_claimed"] += 1

    def _draft_redo(self, made: Request, prior: Request, feedback: str) -> bool:
        if prior.bead_id is None:
            return False
        try:
            line = self.bob.request_for_task(prior.anchor)
        except (BobCommandError, BobSaseError):
            self.counts["deferred"] += 1
            return False
        enforced = self.config.enforcement.enabled
        draft = bead_redo_draft(made, line, prior.bead_id, feedback, enforced=enforced)
        try:
            found = self.beads.draft(made.destination.key, made.external_ref, draft)
        except SaseApiError:
            self.counts["deferred"] += 1
            return False
        if found.matches:
            # A retry may find the bead after creation but before its lineage
            # link. The real bridge repairs that edge before returning a
            # match; reject ambiguity and collisions before any claim.
            if len(found.matches) != 1:
                self.counts["deferred"] += 1
                return False
            match = found.matches[0]
            if (
                match.task_type != BOB_TASK_TYPE
                or match.fields.get("request_digest") != made.digest12
                or match.fields.get("generation") != str(made.generation)
            ):
                self.counts["deferred"] += 1
                return False
            owner = self.ledger.request_for_bead(match.id)
            if owner is not None and owner.request_id != made.request_id:
                self.counts["deferred"] += 1
                return False
            self.ledger.transition(
                made.request_id,
                expect=S.RESERVED,
                to=S.DRAFTED,
                bead_id=match.id,
                enforced=self.config.enforcement.enabled,
            )
            self.counts["redo_drafted"] += 1
            return True
        if found.created is None:
            self.counts["deferred"] += 1
            return False
        try:
            self.ledger.transition(
                made.request_id,
                expect=S.RESERVED,
                to=S.DRAFTED,
                bead_id=found.created.id,
                enforced=enforced,
            )
        except Exception:
            self.counts["deferred"] += 1
            return False
        self.counts["redo_drafted"] += 1
        return True

    def _claim_redo(self, made: Request, prior: Request) -> bool:
        if made.bead_id is None or prior.bead_id is None:
            return False
        try:
            line = self.bob.request_for_task(prior.anchor)
        except (BobCommandError, BobSaseError):
            self.counts["deferred"] += 1
            return False
        try:
            self.bob.claim(
                task=prior.anchor,
                bead=made.bead_id,
                request=made.request_id,
                expect=line.digest,
                project=made.destination.name,
                mode=DIRECT_MODE,
                size=BOB_DEFAULT_SIZE,
                visibility=made.visibility,
                supersedes=prior.bead_id,
            )
        except BobCommandError as exc:
            if exc.error_code == "digest_mismatch":
                self.counts["deferred"] += 1
                return False
            if exc.error_code in ("request_conflict", "task_closed", "task_not_found"):
                self.counts["held"] += 1
                return False
            self.counts["deferred"] += 1
            return False
        try:
            self.ledger.transition(made.request_id, expect=S.DRAFTED, to=S.CLAIMED)
        except Exception:
            self.counts["deferred"] += 1
            return False
        return True

    # ------------------------------------------------------------------ #
    # Size / visibility backfill
    # ------------------------------------------------------------------ #

    def _backfill(self, request: Request, note: AgentNote) -> None:
        if request.bead_id is None:
            return
        if request.is_terminal and request.state not in (
            S.REVIEW,
            S.REVIEW_THIN,
        ):
            return
        if note.origin is not None and note.origin != "dispatch":
            return
        want_size = BOB_DEFAULT_SIZE if note.size is None else None
        want_visibility = request.visibility if note.visibility is None else None
        if want_size is None and want_visibility is None:
            return
        try:
            self.bob.dispatch_update(
                agent=request.bead_id,
                request=request.request_id,
                state=note.state,
                reason=None,
                size=want_size,
                visibility=want_visibility,
            )
        except (BobCommandError, BobSaseError):
            self.counts["deferred"] += 1
            return
        self.counts["backfilled"] += 1


def run_reactions(
    *,
    ledger: Ledger,
    bob: ReactionBob,
    directory: ReactionDirectory | None,
    config: BobSaseConfig,
    beads: Beads,
    gates: Gates,
    agents: SaseAgents,
    admission: Admission | None = None,
) -> dict[str, int]:
    """One reactions pass; counts only, never vault text."""
    return dict(
        Reactor(
            ledger=ledger,
            bob=bob,
            directory=directory,
            config=config,
            beads=beads,
            gates=gates,
            agents=agents,
            admission=admission,
        ).run()
    )


__all__ = [
    "DROP_CLOSE_REASON",
    "POST_REVIEW",
    "REDOABLE",
    "REDOABLE_NOTES",
    "Reactor",
    "run_reactions",
]
