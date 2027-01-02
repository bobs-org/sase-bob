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
- **A logged run** gets none of this, whatever its note says.
- **Size and visibility.** Claims already write both (see ``draft``); harvest
  backfills them on any non-terminal or review-state dispatch note that lacks
  them.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, Protocol

from bob_sase.block_reservation import (
    DESTINATION_CHANGED,
    NOT_DISPATCHABLE,
    VISIBILITY_CHANGED,
    bead_recipe_matches,
    recheck_mode,
    recipe_recovery_reason,
    recipe_required,
    refusal_hold_reason,
    reservation_drift,
    reserved_swarm,
)
from bob_sase.config import BobSaseConfig
from bob_sase.draft import (
    UNPUBLISHED,
    bead_redo_draft,
    persist_mirror_digest,
    prepare_dispatch_mirror,
    publish_recorded_draft,
    record_linked_targets,
)
from bob_sase.errors import BobCommandError, BobImageUnavailableError, BobSaseError
from bob_sase.intake import CHANGED, DIRECT_MODE
from bob_sase.launch import read_agent_meta
from bob_sase.launch_gate import journal_rows, lookup_owned_grant, read_admission_status
from bob_sase.ledger import Ledger, LedgerState, Request
from bob_sase.linked_tasks import LinkedTaskFinder
from bob_sase.models import (
    AgentList,
    AgentNote,
    AgentRequest,
    RequestAttachment,
    moved_reason,
    owner_of,
)
from bob_sase.sase_api import (
    Admission,
    Beads,
    Gates,
    NamedAgentRecord,
    RunReads,
    SaseApiError,
    SaseTaskSwarms,
    TaskSwarmLookup,
    find_bead,
    live_updates_on,
)
from bob_sase.sase_api import Agents as SaseAgents
from bob_sase.sase_client import SaseProject
from bob_sase.scan import ScanItem, classify
from bob_sase.swarm_owner import is_live, research_owner_names
from bob_sase.task_swarm import member_agents
from bob_sase.task_types import BOB_TASK_FIELD, BOB_TASK_TYPE
from bob_sase.visibility import StoreVisibility

if TYPE_CHECKING:
    from bob_sase.cancel import CancelDesk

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

    def attachment_export_available(self) -> bool: ...

    def request_attachment(
        self, locator: str, *, expect: str, index: int
    ) -> RequestAttachment: ...

    def list_agents(self) -> AgentList: ...

    def show_agent(self, stem: str) -> AgentNote: ...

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
    image_uploader: object | None = None
    #: ``sase`` block analyzer for live re-checks (``None``: the real one).
    analyzer: Any | None = None
    cancels: CancelDesk | None = None
    reads: RunReads | None = None
    task_swarms: TaskSwarmLookup | None = None
    counts: Counter[str] = None  # type: ignore[assignment]
    _agents: Sequence[AgentNote] | None = field(default=None, init=False, repr=False)
    _finder: LinkedTaskFinder | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.counts is None:
            self.counts = Counter()

    def run(self) -> Mapping[str, int]:
        from bob_sase.enforcement import detect_mode_capabilities

        self._mode_capabilities = detect_mode_capabilities(
            plan_enabled=self.config.enforcement.enabled and self.config.modes.plan,
            research_enabled=(
                self.config.enforcement.enabled and self.config.modes.research
            ),
        )
        try:
            notes = self.bob.list_agents()
        except (BobCommandError, BobSaseError):
            self.counts["deferred"] += 1
            return dict(self.counts)
        self._agents = notes.agents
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
        if note is None or note.is_logged:
            # The owner cancels what is left of a logged run (bob_sase.logged_runs). A
            # Drop here would leave its bead open.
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
        # Harvest runs after reactions in the same tick. Record the card's
        # externally written Drop before attempting fallible cleanup so
        # harvest cannot rewrite it while revoke/cancel is being retried.
        if request.note_state != "dropped":
            self.ledger.annotate(
                request.request_id,
                expect=request.state,
                note_state="dropped",
                note_reason=None,
            )
        if request.state in POST_REVIEW:
            self.ledger.annotate(
                request.request_id, expect=request.state, bead_settled="left_open"
            )
            self.ledger.transition(
                request.request_id, expect=request.state, to=S.DROPPED
            )
            self.counts["dropped"] += 1
            return
        # A submitted or live generation is left open across later gate passes.
        # Unknown worker facts are treated the same way and never authorize a
        # close. An unresolved journal read keeps the row active for retry.
        worker_live = self._worker_live(request)
        launch_uncertain = (
            request.launch_submitted_at is not None
            or request.launch_proc_id is not None
        )
        cancellation = self._cancel_launch(request)
        if cancellation == "failed":
            self.counts["deferred"] += 1
            return
        leave_open = (
            worker_live is not False or launch_uncertain or cancellation == "reserved"
        )
        if leave_open:
            self.ledger.annotate(
                request.request_id, expect=request.state, bead_settled="left_open"
            )
        elif not self._close_bead(request):
            self.counts["deferred"] += 1
            return
        else:
            # Record the successful close before terminalizing so a restart
            # cannot close the bead a second time in launch-gate follow-through.
            self.ledger.annotate(
                request.request_id, expect=request.state, bead_settled="closed"
            )
        try:
            self.ledger.transition(
                request.request_id,
                expect=request.state,
                to=S.DROPPED,
                # Only a cancel that was interrupted here already wrote a reason.
                reason=request.note_reason if request.note_state == "dropped" else None,
            )
        except Exception:
            # The ledger moved under us (harvest raced the same row); the
            # note stays dropped and the next tick converges.
            self.counts["deferred"] += 1
            return
        self.counts["dropped"] += 1

    def _worker_live(self, request: Request) -> bool | None:
        if request.bead_id is None:
            return False
        if self.reads is not None:
            # A ``False`` closes the bead, so ask now rather than trust the run's copy.
            self.reads.forget_beads(request.destination.key)
        bead_error = False
        try:
            bead = self.beads.bead(request.destination.key, request.bead_id)
        except SaseApiError:
            bead = None
            bead_error = True
        if bead is not None and bead.in_progress:
            return True
        names = (
            research_owner_names(request, bead)
            if request.mode == "research"
            else (_worker_agent_for(request),)
        )
        members: frozenset[str] = frozenset()
        if request.swarm is not None:
            if self.reads is not None:
                self.reads.forget_swarm(request.bead_id)
            swarm = (self.task_swarms or SaseTaskSwarms()).lookup(request.bead_id)
            if swarm is not None:
                if swarm.unreadable:
                    return None
                members = member_agents(swarm)
        for name in dict.fromkeys((*names, *sorted(members))):
            if self.reads is not None:
                self.reads.forget_agent(name)
            try:
                lookup = self.agents.lookup(name)
            except Exception:
                return None
            if lookup.unavailable:
                return None
            if is_live(lookup) and (
                name in members or _agent_matches_generation(request, lookup.agent)
            ):
                return True
        return None if bead_error else False

    def _close_bead(self, request: Request) -> bool:
        if request.bead_id is None:
            return True
        try:
            bead = self.beads.bead(request.destination.key, request.bead_id)
        except SaseApiError:
            return False
        if bead is None or bead.is_closed:
            return True
        try:
            self.beads.close(
                request.destination.key, request.bead_id, reason=DROP_CLOSE_REASON
            )
        except SaseApiError:
            return False
        return True

    def _cancel_launch(self, request: Request) -> str:
        if request.grant_state is not None:
            if self.admission is None:
                return "failed"
            snapshot = read_admission_status(self.admission)
            grants, reservations, issue = journal_rows(snapshot)
            if issue is not None:
                return "failed"
            lookup = lookup_owned_grant(request, grants)
            if lookup.conflict:
                return "failed"
            matches = [
                row
                for row in reservations
                if row.get("project") == request.destination.key
                and row.get("request_id") == request.request_id
            ]
            if len(matches) > 1:
                return "failed"
            reservation = matches[0] if matches else None
            if reservation is not None and reservation.get("state") != "released":
                return "reserved"
            grant = lookup.row
            if grant is None:
                if request.grant_state not in ("intent", "revoked", "retired"):
                    return "failed"
                return "clear"
            state = grant.get("state")
            if state not in ("granted", "admitted", "retired", "revoked"):
                return "failed"
            if state not in ("retired", "revoked"):
                with suppress(Exception):
                    self.admission.revoke(request.destination.key, request.request_id)
                    # The reply may have been lost after the journal commit.
                snapshot = read_admission_status(self.admission)
                grants, reservations, issue = journal_rows(snapshot)
                if issue is not None:
                    return "failed"
                lookup = lookup_owned_grant(request, grants)
                if lookup.conflict or lookup.row is None:
                    return "failed"
                state = lookup.row.get("state")
                matches = [
                    row
                    for row in reservations
                    if row.get("project") == request.destination.key
                    and row.get("request_id") == request.request_id
                ]
                if state != "revoked" or any(
                    row.get("state") != "released" for row in matches
                ):
                    return "failed"
            try:
                self.ledger.annotate(
                    request.request_id,
                    expect=request.state,
                    grant_state=str(state),
                )
            except Exception:
                return "failed"
            return "clear"
        if request.gate_request_id and request.gate_state == "pending":
            members = self.ledger.requests_for_gate(request.gate_request_id)
            if any(
                member.request_id != request.request_id and member.state is S.GATED
                for member in members
            ):
                # A card drop removes one member; the shared gate remains for
                # its other pending requests and cleanup will cancel it later.
                return "clear"
            try:
                canceled = self.gates.cancel(
                    request.gate_request_id, reason=DROP_CLOSE_REASON
                )
                if not canceled:
                    state = self.gates.state(request.gate_request_id)
                    if state == "pending":
                        return "failed"
                    if state == "answered":
                        return "reserved"
            except Exception:
                return "failed"
            try:
                self.ledger.annotate(
                    request.request_id, expect=request.state, gate_state="closed"
                )
            except Exception:
                return "failed"
        elif request.gate_state == "answered":
            return "reserved"
        return "clear"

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
        # A new redo captures the live recipe once (edited, added, or removed);
        # every later step compares the live task against that reservation.
        _line, item, reason = self._redo_check(request)
        if reason is not None:
            self.counts["held"] += 1
            return
        assert item is not None and item.route is not None and item.store is not None
        try:
            from bob_sase.ledger.rows import request_fingerprint

            made = self.ledger.reserve_redo(
                request,
                destination=item.route.destination,
                visibility=item.store.visibility,
                fingerprint=request_fingerprint(
                    intent_digest=request.intent_digest,
                    destination=item.route.destination,
                    visibility=item.store.visibility,
                    mode=item.effective_mode or request.mode,
                    sase_block_digest=item.sase_block_digest,
                    requires_cmdsub_gate=item.requires_cmdsub_gate,
                ),
                change_id=change.id,
                sase_block_digest=item.sase_block_digest,
                requires_cmdsub_gate=item.requires_cmdsub_gate,
                bead_size=item.size,
                research_linker=item.research_linker,
                mode=item.effective_mode or request.mode,
                swarm=reserved_swarm(item),
            )
        except Exception:
            self.counts["deferred"] += 1
            return
        if made.created:
            self.counts["redo_reserved"] += 1
        self._advance_redo(
            self.ledger.request(made.request.request_id) or made.request, request, note
        )

    def _redo_check(
        self, request: Request
    ) -> tuple[AgentRequest | None, ScanItem | None, str | None]:
        """Return the live task and its classification, or a safe hold reason.

        A route or exposure reason still returns the snapshot it judged.
        """
        if recipe_required(request):
            return None, None, recipe_recovery_reason(request)
        if not self.config.dispatch.enabled:
            return None, None, "dispatch paused"
        try:
            if self.ledger.active_trip() is not None:
                return None, None, "dispatch tripped"
        except Exception:
            return None, None, "dispatch facts unavailable"
        if self.ledger.launch_authority() == "approved":
            if self.admission is None:
                return None, None, "launch authority unavailable"
            status = read_admission_status(self.admission)
            if status is None or not isinstance(status.get("paused"), bool):
                return None, None, "launch authority unavailable"
            if status["paused"]:
                return None, None, "admission paused"
        if self.directory is None:
            return None, None, "route unavailable"
        try:
            line = self.bob.request_for_task(request.anchor)
            if not self._is_task_of(request, line):
                # No item: nothing may draft the old task's redo from this text.
                return line, None, CHANGED
            if not owner_of(line).owned:
                return line, None, moved_reason(owner_of(line))
            if line.machine.auto:
                # bob picks one for a tagged task only, so a person has to name it.
                return line, None, CHANGED
            projects = list(self.directory.projects())
            item = classify(
                line,
                projects=projects,
                config=self.config,
                visibility=self.directory.visibility,
                mode=recheck_mode(request),
                capabilities=getattr(self, "_mode_capabilities", None),
                analyzer=self.analyzer,
            )
        except Exception:
            return None, None, "route unavailable"
        if item.route is not None and item.route.project.key != request.destination.key:
            return line, item, DESTINATION_CHANGED
        if item.refusals:
            return line, item, refusal_hold_reason(item)
        if item.route is None or item.store is None:
            return line, item, NOT_DISPATCHABLE
        if item.store.visibility != request.visibility:
            return line, item, VISIBILITY_CHANGED
        return line, item, None

    def _is_task_of(self, request: Request, line: AgentRequest) -> bool:
        """Whether ``line`` is still the task of ``request``, and not a new one there.

        The line links the run that is redone until the redo is bound. Bob may have
        finished that bind before a crash, so the redo's own link counts as well.
        """
        prior = self.ledger.previous(request) if request.redo_change_id else None
        stems = {run.bead_id for run in (request, prior) if run is not None}
        return not stems.isdisjoint(line.link_stems)

    def _reserved_check(self, made: Request) -> tuple[ScanItem | None, str | None]:
        """The live task re-checked against the reserved generation ``made``.

        Beyond the route and exposure, the live recipe must be exactly the
        reserved one (or still absent) with the same derived mode, size,
        linker, and ``$(...)`` gate flag; task drift holds as ``task changed``.
        """
        _line, item, reason = self._redo_check(made)
        if item is not None:
            # A drifted recipe reads as ``task changed`` ahead of any route reason.
            reason = reservation_drift(made, item)
        return (item if reason is None else None), reason

    def _checked_redo(self, made: Request) -> ScanItem | None:
        item, reason = self._reserved_check(made)
        if reason is not None:
            self._hold_redo(made, reason)
            return None
        return item

    def _hold_redo(self, made: Request, reason: str) -> None:
        try:
            self.ledger.transition(
                made.request_id,
                expect=made.state,
                to=S.HELD,
                reason=reason,
            )
        except Exception:
            self.counts["deferred"] += 1
            return
        self.counts["held"] += 1

    def _advance_redo(self, made: Request, prior: Request, note: AgentNote) -> None:
        change = note.change_request
        if change is None or not change.feedback:
            return
        if self.cancels is not None and self.cancels.waits(made):
            return
        feedback = change.feedback
        if made.state is S.HELD and made.held_from in (S.RESERVED, S.DRAFTED):
            _item, reason = self._reserved_check(made)
            if reason is not None:
                self._hold_redo(made, reason)
                return
            assert made.held_from is not None
            made = self.ledger.transition(
                made.request_id, expect=S.HELD, to=made.held_from
            )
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

    def _linked_task_finder(self, directory: ReactionDirectory) -> LinkedTaskFinder:
        """One finder for the whole pass, over the notes it already listed."""
        if self._finder is None:
            self._finder = LinkedTaskFinder(
                bob=self.bob,
                directory=directory,
                config=self.config,
                ledger=self.ledger,
                beads=self.beads,
                agents=self._agents,
                analyzer=self.analyzer,
            )
        return self._finder

    def _draft_redo(self, made: Request, prior: Request, feedback: str) -> bool:
        if prior.bead_id is None:
            return False
        item = self._checked_redo(made)
        if item is None:
            return False
        line = item.request
        directory = self.directory
        if directory is None:
            self.counts["deferred"] += 1
            return False
        enforced = self.config.enforcement.enabled
        use_linker = made.mode == "research" and (
            made.research_linker
            if made.sase_block_digest is not None
            else self.config.research.linker
        )
        from bob_sase.store import (
            PERMANENT_REASONS,
            StoreError,
            beads_store_fresh,
            preflight_lookup,
            recovered_draft_matches,
            upload_all,
            verify_recovered,
            with_linked_copies,
        )

        try:
            matches = preflight_lookup(
                self.beads, made.destination.key, made.external_ref
            )
            if matches and (
                len(matches) != 1
                or matches[0].task_type != BOB_TASK_TYPE
                or matches[0].fields.get("request_digest") != made.digest12
                or matches[0].fields.get("mode", DIRECT_MODE) != made.mode
                or matches[0].fields.get("generation") != str(made.generation)
            ):
                self._hold_redo(made, "conflicting_generation")
                return False
            if matches and (
                matches[0].works_on != item.works_on
                or not bead_recipe_matches(made, matches[0])
            ):
                # A recovered bead whose stored recipe drifted never binds.
                self._hold_redo(made, CHANGED)
                return False
            projection, prepared, uploader = prepare_dispatch_mirror(
                bob=self.bob,
                request=made,
                line=line,
                directory=directory,
                config=self.config,
                finder=self._linked_task_finder(directory),
                image_uploader=self.image_uploader,
            )
            try:
                base = bead_redo_draft(
                    made,
                    line,
                    prior.bead_id,
                    feedback,
                    works_on=item.works_on,
                    enforced=enforced,
                    research_linker=use_linker,
                    projection=projection,
                    default_model=self.config.dispatch.default_model,
                )
            except ValueError:
                # The live recipe no longer matches the reservation.
                self._hold_redo(made, CHANGED)
                return False
            draft = replace(
                base,
                initial_note=prepared.draft.initial_note,
                attachments=prepared.draft.attachments,
            )
            if prepared.wires:
                current = self._checked_redo(made)
                if current is None:
                    return False
                if (
                    current.request.digest != line.digest
                    or current.works_on != item.works_on
                ):
                    if live_updates_on(self.config):
                        # Edited in this very moment. The next tick drafts it.
                        self.counts["deferred"] += 1
                    else:
                        self._hold_redo(made, CHANGED)
                    return False
                project = next(
                    (
                        item
                        for item in directory.projects()
                        if item.key == made.destination.key
                    ),
                    None,
                )
                if project is None:
                    raise StoreError("store_unknown", "destination project is unknown")
                actual = beads_store_fresh(self.directory, project)
                if (
                    getattr(actual, "visibility", "unknown")
                    != prepared.store_visibility
                ):
                    raise StoreError(
                        "destination_changed",
                        "destination visibility changed",
                        transient=True,
                    )
                if not matches:
                    upload_all(prepared, uploader=uploader)
            if not matches:
                draft = with_linked_copies(draft, prepared)
            found = self.beads.draft(made.destination.key, made.external_ref, draft)
            record_linked_targets(
                self.ledger,
                made,
                linked=projection.linked,
                draft=draft,
                prepared=prepared,
                found=found,
                config=self.config,
            )
        except BobImageUnavailableError:
            self._hold_redo(made, "attachment_capability")
            return False
        except StoreError as exc:
            if exc.transient:
                self.counts["deferred"] += 1
            else:
                self._hold_redo(
                    made,
                    exc.reason if exc.reason in PERMANENT_REASONS else "image_refused",
                )
            return False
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
                or match.fields.get("mode", DIRECT_MODE) != made.mode
                or match.fields.get("generation") != str(made.generation)
            ):
                self.counts["deferred"] += 1
                return False
            owner = self.ledger.request_for_bead(match.id)
            if owner is not None and owner.request_id != made.request_id:
                self.counts["deferred"] += 1
                return False
            if match.works_on != draft.works_on or not bead_recipe_matches(made, match):
                self._hold_redo(made, CHANGED)
                return False
            # An edit since the crash: the update stage replaces the bead's older text.
            reworded = live_updates_on(self.config) and match.fields.get(
                BOB_TASK_FIELD
            ) != draft.fields.get(BOB_TASK_FIELD)
            if not reworded and (
                not recovered_draft_matches(draft, match)
                or not verify_recovered(match, uploader=uploader)
            ):
                self._hold_redo(made, "manifest_mismatch")
                return False
            try:
                bead_id = self.beads.confirm_run(made.destination.key, match)
            except SaseApiError:
                self.counts["deferred"] += 1
                return False
            self.ledger.transition(
                made.request_id,
                expect=S.RESERVED,
                to=S.DRAFTED,
                bead_id=bead_id,
                enforced=self.config.enforcement.enabled,
            )
            if not reworded:
                persist_mirror_digest(self.ledger, made.request_id, projection)
            self.counts["redo_drafted"] += 1
            return True
        if found.created is None or (draft.works_on and not found.published):
            self.counts["deferred"] += 1
            return False
        if not recovered_draft_matches(draft, found.created) or not verify_recovered(
            found.created, uploader=uploader
        ):
            self._hold_redo(made, "manifest_mismatch")
            return False
        try:
            self.ledger.transition(
                made.request_id,
                expect=S.RESERVED,
                to=S.DRAFTED,
                bead_id=found.created.id,
                enforced=enforced,
                reason=UNPUBLISHED if not found.published else None,
            )
        except Exception:
            self.counts["deferred"] += 1
            return False
        persist_mirror_digest(self.ledger, made.request_id, projection)
        self.counts["redo_drafted"] += 1
        return True

    def _claim_redo(self, made: Request, prior: Request) -> bool:
        if made.bead_id is None or prior.bead_id is None:
            return False
        item = self._checked_redo(made)
        if item is None or self.directory is None:
            return False
        line = item.request
        try:
            if made.reason == UNPUBLISHED:
                result = publish_recorded_draft(
                    made, self.beads, self.directory, self.config
                )
                if result == "collision":
                    self._hold_redo(made, "conflicting_generation")
                    return False
                if result == "missing":
                    self.counts["deferred"] += 1
                    return False
            bead = find_bead(self.beads, made.destination.key, made.bead_id)
        except SaseApiError:
            self.counts["deferred"] += 1
            return False
        if (
            bead is None
            or bead.works_on != item.works_on
            or not bead_recipe_matches(made, bead)
        ):
            # Never bind a bead whose stored recipe left the reservation.
            self._hold_redo(made, CHANGED)
            return False
        try:
            # Removing #for in the live block must also release an earlier
            # failed run's dependency. Plain tasks keep their old claim path.
            previous = (
                find_bead(self.beads, made.destination.key, prior.bead_id)
                if bead.works_on is None and prior.sase_block_digest
                else None
            )
            if bead.works_on or (previous and previous.works_on):
                refusal = self.beads.attach(
                    made.destination.key,
                    made.bead_id,
                    bead.works_on,
                    made.external_ref,
                    redo=self.ledger.redo_chain(made),
                )
                if refusal:
                    self._hold_redo(made, refusal.message.partition(" · ")[0])
                    return False
        except SaseApiError:
            self.counts["deferred"] += 1
            return False
        try:
            self.bob.claim(
                task=prior.anchor,
                bead=made.bead_id,
                request=made.request_id,
                expect=line.digest,
                project=made.destination.name,
                mode=made.mode,
                size=made.effective_size,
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
        want_size = request.effective_size if note.size is None else None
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


def _worker_agent_for(request: Request) -> str:
    """The named SASE agent reactions should look up for this generation."""
    return request.swarm_owner or request.worker_agent or request.bead_id or ""


def _agent_matches_generation(request: Request, agent: NamedAgentRecord | None) -> bool:
    """True when ``agent`` is this generation, not a later reuse of its name."""
    if request.worker_run is None:
        return True
    if agent is None or agent.artifacts_dir is None:
        return False
    if agent.artifacts_dir.name == request.worker_run:
        return True
    return read_agent_meta(agent.artifacts_dir).get("bead_id") == request.bead_id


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
    image_uploader: object | None = None,
    analyzer: Any | None = None,
    cancels: CancelDesk | None = None,
    reads: RunReads | None = None,
    task_swarms: TaskSwarmLookup | None = None,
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
            image_uploader=image_uploader,
            analyzer=analyzer,
            cancels=cancels,
            reads=reads,
            task_swarms=task_swarms,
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
