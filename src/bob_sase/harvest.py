"""Harvest: truthful agent-note status every tick, intake on or off.

This is the dispatch tick's last stage (:mod:`bob_sase.tick`). It runs on
every tick, whatever the intake switch says:

1. **Dispatch requests.** Each non-terminal request is looked up by bead
   name (``find_named_agent``, including dead runs), plus the bead, any
   ``done.json``, and a pending worker gate. Live agents become ``running``
   with host-attested facts; a waiter is ``needs_you`` (note only); a
   finished run reuses :mod:`bob_sase.returns` for Review / Review · thin /
   Declined; a failure is ``failed``. An unavailable lookup writes nothing,
   so a stale ``observed_at`` shows Checking.
2. **Unproven launches.** ``launching`` with a submit and no acknowledgement
   is proven from a live agent or an ``in_progress`` bead, else held
   ``launch unproven``. Nothing relaunches. An approved launch that was
   interrupted before its submit stays Queued while core will resume it. When
   sase recorded that the launch started no agent, the card says ``not
   started`` with the reason. A bad ``sase`` block ends the run and closes its
   unused bead. Any other refusal is held.
3. **Closed tasks.** Done before launch cancels the draft (``dropped``,
   reason ``task closed``). Done mid-run is left to finish. A canceled task is
   for :mod:`bob_sase.cancel` to settle, and work that a cancel ended never reads
   ``failed``.
4. **Manual binds.** ``origin: bind`` notes on this host are refreshed by
   the same per-name lookup as ``sase bob refresh``.
5. **Notifications and the trip.** One notification per failure, deduped in
   the ledger. Duplicate launches, a false Review, an unintended settlement,
   and a privacy leak trip intake off and post one 🚨.

This is the slowest stage, so it holds the ledger lock for one agent at a time.
Between two agents, and while it reads what they all share, the short lane
(:mod:`bob_sase.lane`) and gate answers can go ahead.

Counts only: no vault text in the ledger, the tick summary, or a
notification beyond a bead ID.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

from bob_sase import preclaim, run_home
from bob_sase.block_reservation import BEAD_UNAVAILABLE
from bob_sase.bob_client import WAIT_LABELS_INVALID
from bob_sase.bridge import refresh
from bob_sase.cancel import BEAD_CANCELED, CancelDesk, Stop, slow_stops
from bob_sase.config import BobSaseConfig
from bob_sase.contributions import CONTRIBUTIONS_INVALID, Shared, share
from bob_sase.draft import leaks_links
from bob_sase.enforcement import (
    REASON_NO_ANSWER,
    REASON_NO_RETURN,
    REASON_REPORT_NOT_REGISTERED,
    REASON_RUN_FAILED,
    EnforcedMapping,
    EnforcementSupport,
    PlanSupport,
    ResearchSupport,
    agent_owns_report,
    detect_enforcement_support,
    detect_plan_support,
    detect_research_support,
    is_canonical_research_label,
    is_explicit_artifact_ref,
    is_research_planner,
    map_enforced_note,
    map_question_note,
    map_research_note,
    research_stage_clan,
)
from bob_sase.errors import BobCommandError, BobSaseError
from bob_sase.evidence_links import (
    DEFAULT_CALL_TIMEOUT_SECONDS,
    EnrichmentBudget,
    PreparedEvidence,
    downgraded,
    is_evidence_invalid,
    mark_downgraded,
    prepare_evidence,
)
from bob_sase.for_bead import bead_note_facts
from bob_sase.gateway import (
    ForBeadSupport,
    GatewaySupport,
    bob_supports_contributions,
    detect_for_bead_support,
    detect_gateway_support,
    resolve_pending_gate_id,
)
from bob_sase.intake import Directory, NotWriterError
from bob_sase.late_links import (
    CHECK_SECONDS,
    LATE_COUNT_KEYS,
    Deadline,
    LateCheck,
    due_check,
    load_late_check,
    run_late_check,
)
from bob_sase.launch import host_slug, read_agent_meta
from bob_sase.launch_gate import (
    CLOSED_LANES,
    GRANT_STATES,
    NOT_WRITER,
    QUEUED,
    TASK_CLOSED,
    TRANSIENT_HOLDS,
    TRIAGE_REASON,
    UNDECIDED,
    GateBob,
    LaunchDesk,
    journal_rows,
    lookup_owned_grant,
    persist_owned_grant,
    read_admission_status,
)
from bob_sase.launch_refusal import (
    ends_the_run,
    is_acknowledged_gate,
    is_refusal_note,
    read_refusal,
    refusal_alert,
    refusal_note,
    unproven_alert,
)
from bob_sase.ledger import (
    Clock,
    IllegalTransitionError,
    Ledger,
    LedgerBusyError,
    LedgerError,
    LedgerState,
    Request,
    StaleStateError,
    new_york_day,
    open_ledger,
)
from bob_sase.ledger.rows import NEW_YORK, PICKS, iso, merged_facts
from bob_sase.live_updates import LiveStatus, load_live_status
from bob_sase.models import (
    AgentList,
    AgentNote,
    AgentRequest,
    UpdateResult,
    moved_reason,
    owner_of,
)
from bob_sase.run_end import DONE_FILE, FAILED_EVENT, end_update, read_run_end
from bob_sase.sase_api import (
    CANCELED_RESOLUTION,
    WAITING_FILE,
    Admission,
    AgentLookup,
    Agents,
    BeadRecord,
    BeadReturnFacts,
    Beads,
    Gates,
    HostCompletionLookup,
    HostCompletionRecord,
    Launcher,
    LaunchRefusal,
    NamedAgentRecord,
    Notifier,
    ResearchClanLookup,
    ResearchClanRecord,
    ResearchReportFacts,
    RunReads,
    SaseApiError,
    SaseHostCompletion,
    SaseResearchClan,
    SaseTaskSwarms,
    TaskSwarmLookup,
    TaskSwarmMemberRecord,
    TaskSwarmRecord,
    contributions_available,
    find_bead,
    same_agent_owner,
)
from bob_sase.sase_client import SaseClient
from bob_sase.start_times import StartTimes, load_start_times
from bob_sase.swarm_owner import (
    find_research_owner,
    research_clan_names,
    research_owner_name,
    research_owner_names,
)
from bob_sase.takeover import (
    CODERLESS,
    bob_can_resume,
    is_coderless,
    is_current,
    may_resume,
)
from bob_sase.task_swarm import (
    failed_member,
    failed_on_a_member,
    failure_reason,
    goes_on,
    has_live_member,
    is_owned_by,
    swarm_stage,
)
from bob_sase.task_types import BOB_TASK_TYPE, PROSE_FIELDS, is_question_bead

if TYPE_CHECKING:
    from bob_sase.rest import RestMark

S = LedgerState

#: Hold reason for a launch that was handed to sase and never proved.
UNPROVEN: Final = "launch unproven"
#: Note-only reason while a worker gate or ``waiting.json`` is pending.
WAITING_REASON: Final = "waiting"
#: How long a refusal row may sit before harvest posts one notification.
REFUSAL_HOLD: Final = timedelta(days=1)
#: Agent-note states in which bob refuses to log a run.
_NEVER_LOGGED: Final = frozenset({"claimed", "queued", "running"})
#: The states of a run whose card can still get the contributions of other agents.
_TAKES_CONTRIBUTIONS: Final = frozenset(
    {S.REVIEW, S.REVIEW_THIN, S.DECLINED, S.FAILED, S.ACCEPTED}
)
#: How long after the end of a run harvest waits for the last of them.
CONTRIBUTIONS_WAIT: Final = timedelta(days=7)
#: Agent-note states that need a ``done.json`` (a write without one is a trip).
REVIEW_NOTES: Final = frozenset({"review", "review_thin"})
#: Failed reasons a later tick may still correct to a Review.
CORRECTABLE_REASONS: Final = frozenset(
    {
        REASON_NO_RETURN,
        REASON_RUN_FAILED,
        REASON_NO_ANSWER,
        "killed",
        "lost",
        "error",
        "followup failed",
        "plan timed out",
        "plan cancelled",
        "phase failed",
        "land agent failed",
    }
)
#: Failed reasons that always tell of an agent of a child epic.
_EPIC_REASONS: Final = frozenset({"phase failed", "land agent failed"})
#: The states of an open phase whose agent counts as at work.
_ACTIVE_PHASES: Final = frozenset({"in_progress", "claimed", "ready"})
#: Meta key for the last tick's counts-only summary (no schema bump).
LAST_TICK_KEY: Final = "last_tick"
#: The same for the last pass of the short lane.
LAST_LANE_KEY: Final = "last_lane"
#: Meta key for the reason the last ``resume`` cleared a trip.
RESUME_REASON_KEY: Final = "resume_reason"
#: Default pause trip reason.
PAUSED: Final = "paused"
#: Journal grant states harvest reconciles (intent is the grant stage's).
GRANT_JOURNAL: Final = GRANT_STATES
#: Reservation states that may still become a running worker.
RESERVATION_LIVE: Final = frozenset({"reserved", "submitted", "launched"})
#: Core admits a reservation again because no submit was ever attempted.
SUBMIT_RESUMABLE: Final = "submit_resumable"
#: Core holds a reservation that nothing will launch without proof or a human.
LAUNCH_UNPROVEN: Final = "launch_unproven"
#: Grace from the durable reservation time for the reserve-to-ack gap.
#: Covers one normal Bob poll; never restarted on a poll or restart.
RESERVE_TO_ACK_GRACE_SECONDS: Final = 60
#: Bounded fallback so a stale active proc cannot hide a real failure forever.
#: Uses the host's reconciled proc state plus reservation age.
STALE_ACTIVE_PROC_SECONDS: Final = 1800

HARVEST_COUNT_KEYS: Final = (
    "harvested",
    "refreshed",
    "notified",
    "tripped",
    "acked",
    "unproven",
    "closed_tasks",
    *LATE_COUNT_KEYS,
)

TRIP_DUPLICATE: Final = "duplicate launch"
TRIP_FALSE_REVIEW: Final = "false Review"
TRIP_SETTLEMENT: Final = "unintended settlement"
TRIP_PRIVACY: Final = "privacy incident"


#: How long harvest waits for the ledger lock after it lent it out. A lane pass or the
#: answer to a gate takes some seconds.
LOCK_BACK_SECONDS: Final = 60.0
#: The shortest such wait, for a tick whose time is up.
LOCK_BACK_FLOOR_SECONDS: Final = 1.0
#: Meta key for where the next tick goes on, after one that ran out of time.
TURN_KEY: Final = "harvest_turn"


class HarvestBob(GateBob, Protocol):
    """The ``bob`` verbs harvest calls, including host-attested update flags."""

    def list_agents(self) -> AgentList: ...

    def show_agent(self, stem: str) -> AgentNote: ...

    def request_for_task(self, locator: str) -> AgentRequest: ...

    def update(
        self,
        *,
        agent: str,
        run: str,
        state: str | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        event: str | None = None,
    ) -> UpdateResult: ...

    def dispatch_update(
        self,
        *,
        agent: str,
        request: str,
        state: str,
        reason: str | None = None,
        observed_at: str | None = None,
        host: str | None = None,
        launched_at: str | None = None,
        ended_at: str | None = None,
        model: str | None = None,
        host_outcome: str | None = None,
        host_commits: str | None = None,
        host_artifacts: str | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        contributions: Mapping[str, object] | None = None,
        progress: str | None = None,
        report_artifact: str | None = None,
        gate_id: str | None = None,
        for_bead: str | None = None,
        for_bead_state: str | None = None,
        resume: str | None = None,
    ) -> UpdateResult: ...

    def record_contributions(
        self, *, agent: str, request: str, contributions: Mapping[str, object]
    ) -> UpdateResult: ...


# --------------------------------------------------------------------------- #
# The stage
# --------------------------------------------------------------------------- #


@dataclass
class Harvest:
    """One harvest pass under the ledger writer lock."""

    ledger: Ledger
    bob: HarvestBob
    config: BobSaseConfig
    beads: Beads
    gates: Gates
    agents: Agents
    notifier: Notifier
    host_completion: HostCompletionLookup | None = None
    research_clan: ResearchClanLookup | None = None
    task_swarms: TaskSwarmLookup | None = None
    admission: Admission | None = None
    directory: Directory | None = None
    launcher: Launcher | None = None
    support: EnforcementSupport | None = None
    research_support: ResearchSupport | None = None
    plan_support: PlanSupport | None = None
    gateway_support: GatewaySupport | None = None
    sase: SaseClient | None = None
    image_uploader: object | None = None
    cancels: CancelDesk | None = None
    reads: RunReads | None = None
    #: When the whole tick has to be done. Without one, a pass takes what it needs.
    deadline: Deadline | None = None
    counts: Counter[str] = field(default_factory=Counter)
    _tripped: bool = False
    _out_of_time: bool = field(default=False, init=False)
    _grant_decisions: dict[tuple[str, str], dict[str, object]] | None = None
    _enrichment_budget: EnrichmentBudget | None = field(default=None, repr=False)
    _linked_runs: dict[str, BeadRecord] = field(default_factory=dict, init=False)
    #: How far each task swarm is whose owner has started, by request.
    _swarm_progress: dict[str, str] = field(default_factory=dict, init=False)
    #: The notes of the runs that a person had logged when this pass began.
    _logged: frozenset[str] = field(default=frozenset(), init=False)
    #: The notes that said their run was at work then, and in which state.
    _at_work: dict[str, str] = field(default_factory=dict, init=False)

    @cached_property
    def _for_bead_support(self) -> ForBeadSupport:
        if self.cancels is not None:
            return self.cancels.for_bead_support
        return detect_for_bead_support(self.bob)

    @cached_property
    def _resume_support(self) -> dict[LedgerState, bool]:
        """What :meth:`_can_resume` learned from bob's help, by the request's state."""
        return {}

    def _can_resume(self, request: Request) -> bool:
        known = self._resume_support
        if request.state not in known:
            known[request.state] = bob_can_resume(self.bob, request)
        return known[request.state]

    @cached_property
    def _shares_contributions(self) -> bool:
        """Whether this sase lists a bead's followers and this bob can show them."""
        return contributions_available() and bob_supports_contributions(self.bob)

    def run(self) -> Mapping[str, int]:
        self._enrichment_budget = EnrichmentBudget(
            self.config.evidence_links.budget_seconds
        )
        try:
            self._run()
        except LedgerBusyError:
            # Someone else kept the lock. The next tick goes on where this one stopped.
            self.counts["deferred"] += 1
        return dict(self.counts)

    def _run(self) -> None:
        steps = (
            self._read_ahead,
            self._read_notes,
            self._notify_stale_refusals,
            self._recover_owned_grants,
            self._decide_grants,
            self._harvest_requests,
            self._share_late_contributions,
            self._refresh_bound_agents,
        )
        for step in steps:
            if self._time_is_up():
                break
            step()
        self._notify_trip()
        self._check_late_links()

    def _time_is_up(self) -> bool:
        """Whether the tick has no time left for the next step.

        Ask only with work left: the first yes counts as one deferral, and the next tick
        runs in full.
        """
        if self.deadline is None or not self.deadline.spent:
            return False
        self._defer_the_rest()
        return True

    def _defer_the_rest(self) -> None:
        if not self._out_of_time:
            self._out_of_time = True
            self.counts["deferred"] += 1
            self._keep_awake("out_of_time")

    def _read_ahead(self) -> None:
        with self._others_may_write():
            if self.reads is not None:
                self.reads.read_ahead()

    def _read_notes(self) -> None:
        with suppress(BobSaseError):
            notes = self._agent_notes()
            self._logged = _logged_stems(notes)
            self._at_work = {note.stem: note.state for note in notes if note.is_active}

    def _decide_grants(self) -> None:
        self._grant_decisions = self._evaluate_waiting_grants()

    def _harvest_requests(self) -> None:
        """Every request that is due, one at a time.

        A tick that runs out of time leaves its place in the ledger. It does so before
        it lends out the lock, because it may not get that back.
        """
        for request, last in self._in_turn():
            if self._time_is_up():
                self._save_turn(request, last)
                return
            if not self._is_followed(request):
                continue
            self._save_turn(request, last)
            with self._others_may_write():
                pass
            if self._time_is_up():
                return
            request = self._fresh(request)
            if not self._is_followed(request):
                continue
            try:
                self._harvest_one(request)
            except NotWriterError:
                self._notify_not_writer()
                raise
            except (BobSaseError, SaseApiError, LedgerError):
                self.counts["deferred"] += 1
        if self.deadline is not None:
            self.ledger.clear_meta(TURN_KEY)

    def _in_turn(self) -> Iterator[tuple[Request, str]]:
        """Each request once, and the ID that ends the round it belongs to.

        It begins where the last tick ran out of time. New requests come last in the
        ledger, so a round ends at the request that was the last one when it began, and
        the next one starts at the head. Otherwise a stream of new ones could keep the
        head waiting forever.
        """
        requests = self.ledger.requests()
        if not requests:
            return
        ids = [request.request_id for request in requests]
        first, last = 0, len(ids) - 1
        if self.deadline is not None:
            first, last = self._saved_turn(ids) or (first, last)
        for request in requests[first : last + 1]:
            yield request, ids[last]
        if (first, last) == (0, len(ids) - 1):
            return
        had = set(ids[first : last + 1])
        requests = self.ledger.requests()
        for request in requests:
            if request.request_id not in had:
                yield request, requests[-1].request_id

    def _saved_turn(self, ids: Sequence[str]) -> tuple[int, int] | None:
        """Where the round goes on and where it ends, as places in ``ids``."""
        try:
            turn = json.loads(self.ledger.get_meta(TURN_KEY) or "null")
            first, last = ids.index(turn["next"]), ids.index(turn["last"])
        except (KeyError, TypeError, ValueError):
            return None
        return (first, last) if first <= last else None

    def _save_turn(self, request: Request, last: str) -> None:
        if self.deadline is None:
            return
        turn = json.dumps({"next": request.request_id, "last": last})
        if turn != self.ledger.get_meta(TURN_KEY):
            self.ledger.set_meta(TURN_KEY, turn)

    def _agent_notes(self) -> tuple[AgentNote, ...]:
        """Bob's agent notes. Without all of them, the next tick may not rest."""
        try:
            listed = self.bob.list_agents()
        except BobSaseError:
            self._keep_awake("no_agent_notes")
            raise
        if listed.warnings:
            self._keep_awake("bob_warnings")
        return listed.agents

    def _keep_awake(self, why: str) -> None:
        if self.reads is not None:
            self.reads.keep_awake(why)

    @contextmanager
    def _others_may_write(self) -> Iterator[None]:
        """Lend out the ledger lock for the body, and forget what that made stale.

        Another process may make, launch, claim or cancel a request meanwhile. This run
        then reads that project's beads and that request's agent again.
        """
        with self.ledger.lent(self._lock_back_seconds) as changed:
            yield
        if self.reads is None:
            return
        for request_id in changed:
            request = self.ledger.request(request_id)
            if request is not None:
                self.reads.forget_beads(request.destination.key)
                for name in _worker_names(request):
                    self.reads.forget_agent(name)
                if request.lead_agent is not None:
                    self.reads.forget_agent(request.lead_agent)
                if request.swarm is not None and request.bead_id is not None:
                    self.reads.forget_swarm(request.bead_id)

    def _lock_back_seconds(self) -> float:
        """How long to wait for the lock, asked when the body of a loan is done."""
        if self.deadline is None:
            return LOCK_BACK_SECONDS
        left = max(LOCK_BACK_FLOOR_SECONDS, self.deadline.remaining)
        return min(LOCK_BACK_SECONDS, left)

    def _harvest_one(self, request: Request) -> None:
        correcting_failed = request.state is S.FAILED
        if _is_interrupted_attach(request):
            return
        # Drop is a card action. Reactions retries any required cancellation
        # or revocation and settles the ledger; harvest must leave the card's
        # state untouched while that cleanup is pending.
        if request.note_state == "dropped" or request.bead_id in self._logged:
            return
        if self._awaits_cancel(request):
            return
        bead_id = request.bead_id
        if bead_id is None:
            if request.awaits_claim:
                self._before_claim(request)
            elif self._closed_before_launch(request, live=False):
                self._drop_closed(request)
            return

        if is_coderless(request):
            self._follow_coderless(request)
            return

        bead: BeadRecord | None = None
        if correcting_failed:
            bead = self.beads.bead(request.destination.key, bead_id)
            if self._follow_new_run(request, bead):
                return
            if not self._failed_card_correction_due(request):
                return
            if not _has_correctable_failed_return(bead):
                return

        if request.mode == "research":
            bead = bead or self.beads.bead(request.destination.key, bead_id)
        request, lookup = self._look_up_worker(request, bead)
        if lookup.unavailable:
            return

        if request.state is S.REVOKED:
            if request.reason == BEAD_UNAVAILABLE:
                title = f"{bead_id} launch approval expired"
                detail = "The bead was still unavailable when the hold expired."
            else:
                title = f"{bead_id} handed to triage"
                detail = (
                    "The bridge revoked this request after 24 h or two failed launches."
                )
            self._notify(
                f"revoked:{request.request_id}",
                title,
                detail,
                request_id=request.request_id,
            )

        if request.mode != "research":
            bead = bead or self.beads.bead(request.destination.key, bead_id)
        if (
            not correcting_failed
            and request.bead_settled != "closed"
            and self._canceled_in_sase(request, bead)
        ):
            return
        if self._follow_replacement(request, bead):
            return
        if request.mode != "research" and not agent_matches_generation(
            request, lookup.agent
        ):
            if self._privacy_leak(request, bead):
                self._trip(TRIP_PRIVACY)
                return
            if request.mode != "plan" and not _has_returner(request, bead):
                # A recycled name with a different run/bead is not this
                # generation: leave the old observation untouched instead of
                # renewing observed_at via Checking.
                return
            # An upgraded plan generation may already own a child epic
            # whose phases and land agent are independent of the original
            # short worker name, and a failed card may have been finished by
            # another agent. Drop the mismatched worker lookup so the mapper
            # never trusts the unrelated worker.
            lookup = AgentLookup()

        if lookup.live_count > 1 or self._duplicate_beads(request):
            self._trip(TRIP_DUPLICATE)
            return
        if self._privacy_leak(request, bead):
            self._trip(TRIP_PRIVACY)
            return

        if bead and bead.works_on and request.has_note and self._for_bead_support.flags:
            self._linked_runs[request.request_id] = bead

        if request.grant_state in GRANT_JOURNAL:
            reconciled = self._reconcile_grant(request, lookup, bead)
            if reconciled is None:
                return
            request, lookup, bead = reconciled
            if lookup.unavailable:
                return

        if not correcting_failed and _is_unproven(request):
            self._resolve_unproven(request, lookup, bead)
            return

        if is_acknowledged_gate(request):
            followed = self._reconcile_gate_launch(request, lookup, bead)
            if followed is None:
                return
            request, lookup, bead = followed

        live = bool(lookup.agent and (lookup.agent.is_live or lookup.agent.is_done))
        if request.awaits_claim:
            if not live:
                self._before_claim(request)
            return
        if not correcting_failed and self._closed_before_launch(request, live=live):
            self._drop_closed(request)
            return
        moved = (
            None if correcting_failed else self._moved_before_launch(request, live=live)
        )
        if moved is not None:
            self._drop_moved(request, moved)
            return

        if correcting_failed and request.mode != "research" and not request.enforced:
            self._correct_failed_from_host(request, lookup, bead)
            return

        if request.state is S.REVOKED and lookup.agent and lookup.agent.is_live:
            self.ledger.transition(request.request_id, expect=S.REVOKED, to=S.LAUNCHED)
            request = self._fresh(request)

        self._map_note(request, lookup, bead)
        # A queued or gated run may have no worker observation to write yet.
        # Add the link without changing its state, gate or heartbeat.
        if request.request_id in self._linked_runs and lookup.agent is None:
            current = self._fresh(request)
            if current.note_state and not current.is_terminal:
                self._write_note(
                    current, current.note_state, current.note_reason, publish_gate=False
                )

    def _look_up_worker(
        self, request: Request, bead: BeadRecord | None
    ) -> tuple[Request, AgentLookup]:
        """The agent that delivers the request, recording a swarm's owner once known."""
        if request.mode != "research":
            return request, self.agents.lookup(_worker_agent_for(request))
        recorded_bead = bead
        if bead is not None and bead.assignee:
            assignee = bead.assignee.strip()
            if request.lead_agent is not None:
                if assignee != request.lead_agent:
                    recorded_bead = None
            elif not (is_research_planner(assignee) or _is_research_lead(assignee)):
                recorded_bead = None
        owner = find_research_owner(request, recorded_bead, self.agents)
        # A guessed name that no agent has says nothing about a launch.
        if (
            owner.proven
            and request.lead_agent != owner.name
            and request.state is not S.FAILED
        ):
            request = self.ledger.annotate(
                request.request_id, expect=request.state, lead_agent=owner.name
            )
        return request, owner.lookup

    def _failed_card_correction_due(self, request: Request) -> bool:
        return _correction_due(self.ledger, request)

    def _is_followed(self, request: Request) -> bool:
        """Whether this pass has to look at the request at all.

        A new agent may take over a failed run at any age, or a plan that got no coder.
        So such an old card costs one look at its bead, and nothing more while nobody
        works on that.
        """
        if not request.is_terminal or self._failed_card_correction_due(request):
            return True
        if request.bead_id in self._logged or not _may_move_on(self.ledger, request):
            return False
        try:
            bead = self.beads.bead(request.destination.key, request.bead_id or "")
        except SaseApiError:
            return False
        return _is_worked_on(request, bead)

    def _follow_new_run(self, request: Request, bead: BeadRecord | None) -> bool:
        """Say Running again on a Failed card that somebody works on now.

        ``True`` means that this tick is done with the request.
        """
        if failed_on_a_member(request) and bead is not None and bead.assignee:
            assert request.bead_id is not None
            swarm = self._swarms().lookup(request.bead_id)
            if swarm is not None and (
                swarm.unreadable or is_owned_by(swarm, bead.assignee)
            ):
                # The owner still waits, so its own run says nothing about the retry.
                # Or it failed in its own epic, which no member's name matches.
                return self._follow_retried_member(
                    request, bead, swarm
                ) or self._follow_resumed_epic(request, bead)
        return self._follow_new_worker(request, bead) or self._follow_resumed_epic(
            request, bead
        )

    def _follow_retried_member(
        self, request: Request, bead: BeadRecord, swarm: TaskSwarmRecord
    ) -> bool:
        """Follow a task swarm again once the member that failed has a newer run.

        As in :meth:`_follow_new_worker`, the card comes first, and the next tick
        finishes a job that was interrupted behind it.
        """
        assert request.swarm is not None
        if not bead.in_progress or not may_resume(self.ledger, request):
            return False
        member = failed_member(swarm, request.reason)
        if member is None:
            return False
        interrupted = request.bead_id in self._at_work
        if not interrupted and (
            not goes_on(swarm)
            or not _started_later(request, member.completion)
            or not self._can_resume(request)
        ):
            return False
        stage = swarm_stage(swarm, request.swarm.agents)
        written = self._write_note(
            request,
            "running",
            None,
            facts=_completion_facts(
                HostCompletionRecord("running", launched_at=stage.launched_at),
                None,
                host=host_slug(),
                now=iso(self.ledger.now()),
                include_terminal=False,
            ),
            progress=stage.progress or "",
            resume=None if interrupted else member.agent_name,
        )
        if not written or not self._fresh(request).has_note:
            return True
        self.ledger.resume(request.request_id)
        self.counts["harvested"] += 1
        return True

    def _follow_resumed_epic(self, request: Request, bead: BeadRecord | None) -> bool:
        """Follow a child epic again that goes on after the card said Failed.

        Only the bead of a phase is worked on again then, or the land agent's run is a
        new one, so :meth:`_follow_new_worker` has nothing to see. The next tick maps
        the epic as usual, and nothing may move the card here that it would undo.

        As in :meth:`_follow_new_worker`, the card comes first. A stop behind it leaves
        a card at work on a failed request. The next tick then finishes the job without
        another proof, because the new run may have ended by that time.
        """
        if (
            bead is None
            or not bead.in_progress
            or not may_resume(self.ledger, request)
            or not self._plan_mapping_ready(request)
        ):
            return False
        assert request.bead_id is not None
        rows = self._issue_tree(request)
        epic = None if rows is None else child_plan(rows, request.bead_id)
        if rows is None or epic is None or not self._epic_decides(request, bead):
            return False
        progress, phases = _epic_progress(epic, rows)
        nobody = HostCompletionRecord("unknown")
        shown = self._at_work.get(request.bead_id)
        if shown is not None:
            state = QUEUED if shown == QUEUED else "running"
            work = _EpicWork(state, nobody)
        else:
            runs = self._epic_runs(epic, phases)
            by = self._proven_epic_run(request, runs, phases)
            if by is not None and by.completion is not None:
                work = _EpicWork("running", by.completion, by.name)
            elif self._epic_only_waits(request, runs, phases):
                land = runs[-1].completion
                landing = (
                    not _is_closed_row(epic)
                    and _all_phases_done(progress, phases)
                    and land is not None
                    and land.waiting
                )
                state = "running" if landing else QUEUED
                work = _EpicWork(state, nobody, str(epic["id"]))
            else:
                return False
            if not self._can_resume(request):
                return False
            self._keep_old_alert(request, runs)
        written = self._write_note(
            request,
            work.state,
            None,
            facts=_completion_facts(
                work.completion,
                None,
                host=host_slug(),
                now=iso(self.ledger.now()),
                include_terminal=False,
            ),
            progress=progress,
            resume=work.resumed_by,
        )
        if not written or not self._fresh(request).has_note:
            return True
        self.ledger.resume(request.request_id)
        self.counts["harvested"] += 1
        return True

    def _epic_decides(self, request: Request, bead: BeadRecord) -> bool:
        """Whether the next tick reads a launched request from its child epic."""
        assert request.bead_id is not None
        if request.mode == "research":
            if not _is_planned_research(request, bead):
                return False
        elif request.mode != "plan":
            return False
        elif request.swarm is not None:
            swarm = self._swarms().lookup(request.bead_id)
            if (
                swarm is not None
                and not _has_left_swarm(request, swarm)
                and swarm_stage(swarm, request.swarm.agents).kind != "owner"
            ):
                return False
        if (
            bead.assignee
            and _is_held_by_another(request, bead)
            and self.agents.lookup(bead.assignee.strip()).unavailable
        ):
            # It may be a new worker, and that one would win.
            return False
        if request.first_worker is None:
            return True
        worker = _worker_agent_for(request)
        lookup = self.agents.lookup(worker)
        if lookup.unavailable:
            return False
        return not (
            agent_matches_generation(request, lookup.agent)
            and _new_worker_decides(request, worker, self._host().lookup(worker), bead)
        )

    def _epic_runs(
        self, epic: Mapping[str, Any], phases: Sequence[Mapping[str, Any]]
    ) -> tuple[_EpicRun, ...]:
        """The agents that say how an epic stands, the land agent last.

        Once the epic is closed, only the land agent does. One that was canceled or
        superseded has nobody left.
        """
        names: list[tuple[str, bool]] = []
        if not _is_closed_row(epic):
            names = [
                (str(row["id"]), str(row["status"]).casefold() in _ACTIVE_PHASES)
                for row in phases
                if not _is_closed_row(row)
            ]
        elif str(epic.get("resolution") or "done").casefold() != "done":
            return ()
        names.append((_land_agent(epic), True))
        return tuple(
            _EpicRun(name, self._host().lookup(name), active=active)
            for name, active in names
        )

    def _proven_epic_run(
        self,
        request: Request,
        runs: Sequence[_EpicRun],
        phases: Sequence[Mapping[str, Any]],
    ) -> _EpicRun | None:
        """The agent at work in the epic that is surely not the run that failed.

        A newer start proves that. Without one, it has to be another agent than the one
        that failed at the start the note tells of: that one still reads failed, or had
        its alert.
        """
        failed_at = _failed_start(request)
        if failed_at is None:
            return None
        working = [run for run in runs if run.works and run.started is not None]
        for run in working:
            if run.started is not None and run.started > failed_at:
                return run
        names = {str(row["id"]) for row in phases} | {run.name for run in runs}
        failed = {
            run.name for run in runs if run.failed and run.started == failed_at
        } | self._alerted_at(request, names, failed_at)
        if not failed:
            return None
        return next((run for run in working if run.name not in failed), None)

    def _epic_only_waits(
        self,
        request: Request,
        runs: Sequence[_EpicRun],
        phases: Sequence[Mapping[str, Any]],
    ) -> bool:
        """Whether the agent that failed is done or waits again, as all others are.

        The same waits can stand beside a parent whose launch failed. They do not clear
        that, so the failure has to be one of the epic's own.
        """
        if not any(run.waits for run in runs) or not all(
            run.waits or run.settled for run in runs
        ):
            return False
        if request.reason in _EPIC_REASONS:
            return True
        failed_at = _failed_start(request)
        names = {str(row["id"]) for row in phases} | {run.name for run in runs}
        return failed_at is not None and bool(
            self._alerted_at(request, names, failed_at)
        )

    def _alerted_at(
        self, request: Request, names: Iterable[str], started: datetime
    ) -> set[str]:
        """Which of the epic's agents had an alert for the run that began then."""
        return {
            name
            for name in names
            if self.ledger.has_notified(_failure_key(request, name, started))
        }

    def _keep_old_alert(self, request: Request, runs: Sequence[_EpicRun]) -> None:
        """Count an alert from before the keys named an agent for the run it was about.

        Otherwise the same failure would alert again, once the agent that the card
        follows now has stopped.
        """
        failed_at = _failed_start(request)
        about = [run for run in runs if run.failed and run.started == failed_at]
        if (
            failed_at is not None
            and len(about) == 1
            and self.ledger.has_notified(_failure_key(request))
        ):
            self.ledger.claim_notification(
                _failure_key(request, about[0].name, failed_at),
                request_id=request.request_id,
            )

    def _failure_to_report(
        self, request: Request, runs: Sequence[_EpicRun]
    ) -> _EpicRun | None:
        """The failed run that the card tells of: the first one without an alert."""
        failed = [run for run in runs if run.failed]
        if request.state is not S.FAILED:
            for run in failed:
                key = _failure_key(request, run.name, run.started)
                if not self.ledger.has_notified(key):
                    return run
        return next(iter(failed), None)

    def _follow_new_worker(self, request: Request, bead: BeadRecord | None) -> bool:
        """Say Running again on an ended card whose bead a new run works on now.

        The run belongs to another agent that holds the bead, or to the same agent
        session after a restart. Its own record has to name the bead. ``True`` means
        that this tick is done with the request.

        The card comes first: bob knows best whether it was dropped, logged or replaced
        meanwhile, and a refusal leaves the ledger alone. A crash between the two leaves
        a card that says it is at work on an ended request. The next tick then finishes
        the job, even if the new run has ended by that time.
        """
        if not may_resume(self.ledger, request):
            return False
        found = self._new_worker(request, bead)
        if found is None:
            return False
        interrupted = request.bead_id in self._at_work
        if not interrupted and not (
            _is_uniquely_live(found.lookup) and self._can_resume(request)
        ):
            return False
        return self._hand_over(request, found, bead, resume=not interrupted)

    def _follow_replacement(self, request: Request, bead: BeadRecord | None) -> bool:
        """Follow the agent that took the bead of a launched request over.

        The first worker can be gone without a verdict, as a planner is whose coder
        never started. Its card would say Running for good. ``True`` means that this
        tick is done with the request.

        The card is at work either way, so that proves no interrupted takeover. Only a
        run that is live now counts. :meth:`_credit_returner` handles one that ended.
        """
        if (
            request.state is not S.LAUNCHED
            or not request.single_worker
            or bead is None
            or not _is_held_by_another(request, bead)
            or not is_current(self.ledger, request)
        ):
            return False
        found = self._new_worker(request, bead)
        if (
            found is None
            or not _is_uniquely_live(found.lookup)
            or self._may_have_child_plan(request)
        ):
            return False
        return self._hand_over(request, found, bead, resume=False)

    def _new_worker(
        self, request: Request, bead: BeadRecord | None
    ) -> _NewWorker | None:
        """The run that holds the bead now, if it is not the one the card tells of."""
        if bead is None or not bead.in_progress or not bead.assignee:
            return None
        name = bead.assignee.strip()
        found = self._new_run(request, name)
        if found is None and is_coderless(request):
            # A coder that joins the planner's session leaves the bead with the planner.
            latest = self._latest_turn(name)
            found = None if latest is None else self._new_run(request, latest)
        return found

    def _new_run(self, request: Request, name: str) -> _NewWorker | None:
        lookup = self.agents.lookup(name)
        agent = lookup.agent
        if (
            lookup.unavailable
            or agent is None
            or agent.artifacts_dir is None
            or not agent_matches_bead(request.bead_id, agent)
            or not _is_new_run(request, name, agent)
        ):
            return None
        return _NewWorker(name, agent.artifacts_dir.name, lookup)

    def _latest_turn(self, name: str) -> str | None:
        """The newest member of ``name``'s session, if that is another one."""
        completion = self._host().lookup(name)
        latest = None if completion is None else completion.latest_turn
        if latest is None or latest == name or not _same_agent_session(latest, name):
            return None
        return latest

    def _hand_over(
        self,
        request: Request,
        found: _NewWorker,
        bead: BeadRecord | None,
        *,
        resume: bool,
    ) -> bool:
        """Write the new run to the card, and then to the ledger. Always ``True``."""
        if request.state is not S.FAILED and self._trips(request, bead):
            return True
        facts = _completion_facts(
            self._host().lookup(found.name),
            found.lookup.agent,
            host=host_slug(),
            now=iso(self.ledger.now()),
            include_terminal=False,
        )
        written = self._write_note(
            request,
            "running",
            None,
            facts=facts,
            progress="" if request.note_progress else None,
            resume=found.name if resume else None,
        )
        if not written or not self._fresh(request).has_note:
            return True
        self.ledger.take_over(
            request.request_id,
            worker_agent=found.name,
            worker_run=found.run,
            expect=request.state,
        )
        self.counts["harvested"] += 1
        return True

    def _may_have_child_plan(self, request: Request) -> bool:
        """Whether an epic may deliver the bead. Without the tree, nobody can say."""
        rows = self._issue_tree(request)
        return rows is None or child_plan(rows, request.bead_id or "") is not None

    def _trips(self, request: Request, bead: BeadRecord | None) -> bool:
        """Stop dispatch when the bead has a duplicate or tells of a private note."""
        if self._duplicate_beads(request):
            self._trip(TRIP_DUPLICATE)
        elif self._privacy_leak(request, bead):
            self._trip(TRIP_PRIVACY)
        else:
            return False
        return True

    def _follow_coderless(self, request: Request) -> None:
        """Follow the coder that somebody started after all for an approved plan.

        A bob that cannot resume such a card leaves it as it is, return or not.
        """
        if not is_current(self.ledger, request) or not self._can_resume(request):
            return
        bead = self.beads.bead(request.destination.key, request.bead_id or "")
        if (
            bead is None
            or (bead.return_record is not None and bead.return_record.declined)
            or self._may_have_child_plan(request)
            or self._follow_new_worker(request, bead)
            or not bead.finished
        ):
            return
        found = self._returning_run(request, bead)
        if found is None or self._trips(request, bead):
            return
        self._correct_card(request, self._host().lookup(found.name), found.lookup, bead)

    def _returning_run(self, request: Request, bead: BeadRecord) -> _NewWorker | None:
        """The new run that returned the bead, if its holder's session did.

        The record of the run has to name this bead and be the one that the return
        names. A name alone proves nothing.
        """
        recorded = bead.return_record
        name = _return_agent_name(bead)
        if (
            recorded is None
            or name is None
            or not _same_agent_session(name, bead.assignee or "")
        ):
            return None
        found = self._new_run(request, name)
        if found is None or found.run != recorded.run:
            latest = self._latest_turn(name)
            found = None if latest is None else self._new_run(request, latest)
        return found if found is not None and found.run == recorded.run else None

    def _credit_returner(
        self,
        request: Request,
        *,
        worker_name: str,
        completion: HostCompletionRecord | None,
        lookup: AgentLookup,
        bead: BeadRecord | None,
        sole_worker: bool = False,
    ) -> _CreditedRun:
        """Judge a failed or ended worker's card by who recorded the bead's return.

        Applies only when another agent recorded the return during a SASE run
        (both ``recorded_by`` and ``run`` present, in a different session from
        ``worker_name``) and the recorded worker has already failed or ended.
        A return without ``run`` (recorded by hand or by an older SASE) stays
        with the first agent. An agent whose own run does not name this bead
        is rejected, and its return never credits an earlier settled worker.

        With ``sole_worker``, no child epic decides. A launched worker that the host
        cannot judge then gives way, too, but only to the run that took its bead over.
        """
        returner = _return_agent_name(bead, exclude=worker_name)
        if returner is None:
            return _CreditedRun(completion, lookup, bead)
        worker_ended = request.state is S.FAILED or (
            completion is not None
            and completion.verdict in {"failed", "finalizer_failed", "settled"}
        )
        if not worker_ended:
            if (
                sole_worker
                and bead is not None
                and _was_taken_over(request, bead, completion)
                and not self._may_have_child_plan(request)
            ):
                found = self._returning_run(request, bead)
                if found is not None:
                    return _CreditedRun(
                        self._host().lookup(found.name), found.lookup, bead
                    )
            return _CreditedRun(completion, lookup, bead)
        ret_lookup = self.agents.lookup(returner)
        if ret_lookup.unavailable:
            return _CreditedRun(completion, lookup, bead, inconclusive=True)
        if not agent_matches_generation(request, ret_lookup.agent, require_bead=True):
            stripped = None if bead is None else replace(bead, return_record=None)
            return _CreditedRun(completion, lookup, stripped)
        ret_completion = self._host().lookup(returner)
        return _CreditedRun(ret_completion, ret_lookup, bead)

    def _apply_open_epic_returner(
        self,
        request: Request,
        *,
        worker_name: str,
        completion: HostCompletionRecord | None,
        lookup: AgentLookup,
        bead: BeadRecord,
        progress: str,
        retained: Mapping[str, str],
    ) -> bool:
        """Credit a returning agent when an open child epic has failed.

        Returns ``True`` when the returning agent handled or deferred the note
        (so the caller should return), or ``False`` to keep the failure path.
        """
        credited = self._credit_returner(
            request,
            worker_name=worker_name,
            completion=completion,
            lookup=lookup,
            bead=bead,
        )
        if credited.inconclusive:
            return True
        if credited.completion is completion and credited.lookup is lookup:
            return False
        mapped = self._judge_answer(
            request,
            credited.bead,
            map_enforced_note(credited.completion, credited.bead),
        )
        if mapped.checking or mapped.state is None:
            return True
        self._write_plan_note(
            request,
            mapped.state,
            mapped.reason,
            credited.bead,
            credited.completion,
            credited.lookup,
            write_return=mapped.write_return,
            progress=progress,
            plan_questions=dict(retained),
        )
        return True

    def _correct_failed_from_host(
        self,
        request: Request,
        lookup: AgentLookup,
        bead: BeadRecord | None,
    ) -> None:
        if bead is None:
            return
        worker_name = _worker_agent_for(request)
        worker_matched = request.worker_run is None or agent_matches_generation(
            request, lookup.agent
        )
        completion = self._host().lookup(worker_name) if worker_matched else None
        if not worker_matched:
            lookup = AgentLookup()
        credited = self._credit_returner(
            request,
            worker_name=worker_name,
            completion=completion,
            lookup=lookup,
            bead=bead,
        )
        if credited.inconclusive:
            return
        self._correct_card(request, credited.completion, credited.lookup, credited.bead)

    def _correct_card(
        self,
        request: Request,
        completion: HostCompletionRecord | None,
        lookup: AgentLookup,
        bead: BeadRecord | None,
    ) -> None:
        """Move an ended card to where the return of a settled run puts it."""
        mapped = self._judge_answer(request, bead, map_enforced_note(completion, bead))
        if mapped.checking or mapped.state not in REVIEW_NOTES | {"declined"}:
            return
        assert mapped.state is not None
        facts = _completion_facts(
            completion,
            lookup.agent,
            host=host_slug(),
            now=iso(self.ledger.now()),
            include_terminal=True,
        )
        returning = _return_write(
            None if bead is None else bead.return_record, write=mapped.write_return
        )
        if not self._write_note(
            request,
            mapped.state,
            mapped.reason,
            facts=facts,
            outcome=returning.outcome,
            summary=returning.summary,
            verify=returning.verify,
            evidence=returning.evidence,
            completion=completion,
        ):
            return
        target = _ledger_state(mapped.state)
        if target is not None:
            if request.state is S.DECLINED:
                self.ledger.correct_coderless(request.request_id, to=target)
            else:
                self.ledger.transition(
                    request.request_id,
                    expect=S.FAILED,
                    to=target,
                )
        self.counts["harvested"] += 1

    def _recover_owned_grants(self) -> None:
        """Persist matching journal grants before close, evaluate, or drop."""
        if self.admission is None:
            return
        pending = [
            request
            for request in self.ledger.requests()
            if request.grant_backed and not request.is_terminal
        ]
        if not pending:
            return
        snapshot = read_admission_status(self.admission)
        if snapshot is None:
            self._keep_awake("no_journal")
            return
        grants, _reservations, issue = journal_rows(snapshot)
        if issue:
            self._keep_awake("no_journal")
            return
        for request in pending:
            lookup = lookup_owned_grant(request, grants)
            if lookup.conflict:
                self.counts["deferred"] += 1
                continue
            if lookup.row is None:
                continue
            if lookup.row.get("state") not in GRANT_STATES:
                self.counts["deferred"] += 1
                continue
            try:
                persist_owned_grant(self.ledger, self._fresh(request), lookup.row)
            except (TypeError, LedgerError):
                self.counts["deferred"] += 1

    def _evaluate_waiting_grants(
        self,
    ) -> dict[tuple[str, str], dict[str, object]] | None:
        """Batched read-only evaluation, or None if unavailable.

        Covers grants still waiting for a reservation, and reserved ones whose
        launch provably never reached its submit.
        """
        if self.admission is None:
            return {}
        active = [
            request
            for request in self.ledger.requests()
            if request.grant_state in ("granted", "admitted")
            and request.bead_id is not None
            and not request.is_terminal
        ]
        if not active:
            return {}
        try:
            snapshot = self.admission.status()
        except SaseApiError:
            self._keep_awake("no_journal")
            return None
        preparing = _preparing_keys(snapshot)
        waiting = [
            request
            for request in active
            if request.grant_state == "granted"
            or (request.destination.key, request.request_id) in preparing
        ]
        if not waiting:
            return {}
        by_project: dict[str, list[dict[str, object]]] = {}
        skipped: set[str] = set()
        proofs: list[dict[str, object]] = []
        for request in waiting:
            assert request.bead_id is not None
            project = request.destination.key
            if project in skipped:
                continue
            if project not in by_project:
                try:
                    by_project[project] = list(self.beads.issues(project))
                except SaseApiError:
                    skipped.add(project)
                    continue
            # Issue rows omit assignees, so a swarm's owner comes from the ledger.
            lookup = (
                find_research_owner(request, None, self.agents).lookup
                if request.mode == "research"
                else self.agents.lookup(_worker_agent_for(request))
            )
            matched = agent_matches_generation(request, lookup.agent)
            proofs.append(
                {
                    "project": project,
                    "bead_id": request.bead_id,
                    "live_agent_named_bead": bool(
                        matched and lookup.agent and lookup.agent.is_live
                    ),
                    "done_marker_exists": bool(
                        matched and lookup.agent and lookup.agent.is_done
                    ),
                }
            )
        if skipped and not by_project:
            return None
        if not by_project:
            return {}
        project_beads = [
            {"project": project, "issues": issues}
            for project, issues in by_project.items()
        ]
        try:
            decisions = self.admission.evaluate(
                project_beads=project_beads,
                launch_proofs=proofs,
                snapshot=snapshot,
            )
        except SaseApiError:
            return None
        keyed: dict[tuple[str, str], dict[str, object]] = {}
        for row in decisions:
            project = str(row.get("project", ""))
            request_id = str(row.get("request_id", ""))
            if project and request_id and project not in skipped:
                keyed[(project, request_id)] = dict(row)
        return keyed

    def _reconcile_grant(
        self, request: Request, lookup: AgentLookup, bead: BeadRecord | None
    ) -> tuple[Request, AgentLookup, BeadRecord | None] | None:
        """Reconcile one grant-backed generation. ``None`` means this tick is done."""
        already_proven = request.acknowledged or request.state is S.LAUNCHED
        bead_id = request.bead_id
        if bead_id is None:
            self.counts["deferred"] += 1
            return None
        reservation: Mapping[str, object] | None = None
        if self.admission is None:
            if not already_proven:
                self.counts["deferred"] += 1
                return None
        else:
            try:
                reservation = self.admission.reservation(
                    request.destination.key, request.request_id
                )
            except SaseApiError:
                self._keep_awake("no_journal")
                if not already_proven:
                    self.counts["deferred"] += 1
                    return None
        if reservation is not None and reservation.get("bead_id") not in (
            None,
            request.bead_id,
        ):
            self.counts["deferred"] += 1
            return None
        request = self._note_admission(request, reservation)
        proof = _grant_proof(lookup, bead)
        res_state = None if reservation is None else str(reservation.get("state") or "")
        possibly_running = proof or res_state in RESERVATION_LIVE
        if not possibly_running and self._closed_before_launch(request, live=False):
            if not self._withdraw_grant(request):
                return None
            self._drop_closed(self._fresh(request))
            return None
        if not possibly_running:
            moved = self._moved_before_launch(request, live=False)
            if moved is not None:
                self._drop_moved(request, moved)
                return None
        # Proof wins over proc state, and clears any launch hold in the same pass.
        if res_state == "launched" or proof:
            return self._prove_grant_launch(request, reservation), lookup, bead
        # A previously proven launch keeps progressing even if the journal later
        # shows a legacy release. Normal mapping updates Running/Needs you or
        # clears an obsolete held/unproven note to Queued when status is pending.
        if already_proven:
            if request.state in (S.CLAIMED, S.HELD, S.LAUNCHING):
                request = self._prove_grant_launch(request, reservation)
            return request, lookup, bead
        if res_state in ("reserved", "submitted"):
            assert reservation is not None
            return self._reconcile_in_flight(request, reservation)
        if res_state == "released":
            assert reservation is not None
            return self._reconcile_released(request, reservation)
        if reservation is not None:
            self.counts["deferred"] += 1
            return None
        if request.grant_state in ("retired", "revoked"):
            self.counts["deferred"] += 1
            return None
        drifted = self._recheck_waiting_grant(request)
        if drifted is None:
            return None
        request = drifted
        if self._grant_decisions is None:
            self.counts["deferred"] += 1
            return None
        decision = self._grant_decisions.get(
            (request.destination.key, request.request_id)
        )
        if decision is None:
            self.counts["deferred"] += 1
            return None
        verdict = str(decision.get("verdict") or "")
        if verdict in ("admit", "defer"):
            request = self._clear_grant_hold(request)
            self._write_note(request, QUEUED, None)
            return None
        if verdict == "hold":
            # Core saw the list from the start of harvest. A later sighting
            # makes that hold stale. A failed refresh defers in _run.
            if (
                decision.get("reason_code") == "bead_unknown"
                and find_bead(self.beads, request.destination.key, bead_id) is not None
            ):
                self.counts["deferred"] += 1
                return None
            reason = str(decision.get("reason_text") or "held").strip() or "held"
            self._reflect_core_hold(request, reason)
            return None
        if verdict == "retire":
            self.counts["deferred"] += 1
            return None
        self.counts["deferred"] += 1
        return None

    def _note_admission(
        self, request: Request, reservation: Mapping[str, object] | None
    ) -> Request:
        """Remember when SASE admitted the launch, which ends the wait of its tag."""
        if reservation is None or request.admitted_at is not None:
            return request
        reserved_at = _parse_reserved_at(reservation.get("reserved_at"))
        if reserved_at is None:
            return request
        return self.ledger.annotate(
            request.request_id,
            expect=request.state,
            admitted_at=datetime.fromtimestamp(reserved_at, UTC),
        )

    def _reconcile_in_flight(
        self,
        request: Request,
        reservation: Mapping[str, object],
    ) -> tuple[Request, AgentLookup, BeadRecord | None] | None:
        """Keep a submitted launch Queued while its proc is in flight.

        ``None`` means this tick is done. A returned tuple continues to
        normal host-fact mapping in the same pass with fresh host facts.
        """
        assert request.bead_id is not None
        if self._follow_core_decision(request, reservation):
            return None
        project = request.destination.key
        bead_id = request.bead_id
        proc_raw = reservation.get("proc_id")
        proc_id = proc_raw.strip() if isinstance(proc_raw, str) else ""
        now_unix = int(self.ledger.now().timestamp())
        age = _reservation_age_seconds(reservation, now_unix)
        in_grace = age is not None and 0 <= age <= RESERVE_TO_ACK_GRACE_SECONDS
        within_stale_bound = age is not None and 0 <= age <= STALE_ACTIVE_PROC_SECONDS
        keep_queued = False
        if not proc_id:
            # No proc evidence yet: allow one normal poll from the durable
            # reservation time for the reserve-to-ack gap.
            keep_queued = in_grace
        else:
            proc_status = _admission_proc_status(
                self.admission, project, bead_id, proc_id
            )
            if proc_status == "active":
                # Bounded fallback: invalid timestamps or a stale active proc
                # cannot hide a real failure indefinitely.
                keep_queued = within_stale_bound
            elif proc_status == "missing":
                # Proc evidence not yet visible: grace covers one normal poll.
                keep_queued = in_grace
        if keep_queued:
            request = self._clear_grant_hold(request)
            self._write_note(request, QUEUED, None)
            return None
        # Finished without proof (exit zero alone never proves), missing past
        # the grace gap, stale active proc, invalid timestamp, or unavailable
        # status: recheck proof before alerting, then hold safely.
        checked = self._recheck_launch(request, reservation)
        if checked.proven:
            return checked.request, checked.lookup, checked.bead
        if self._settle_refusal(checked, proc_id):
            return None
        self._hold_unproven_grant(request, proc_id)
        return None

    def _reconcile_released(
        self, request: Request, reservation: Mapping[str, object]
    ) -> tuple[Request, AgentLookup, BeadRecord | None] | None:
        """Finish a refused launch that admission released before this pass saw it.

        A release alone says nothing about the launch: a person can make one too.
        """
        proc_id = reservation.get("proc_id")
        if request.state in (S.CLAIMED, S.HELD) and read_refusal(
            self.admission, request, proc_id
        ):
            checked = self._recheck_launch(request, reservation)
            if checked.proven:
                return checked.request, checked.lookup, checked.bead
            if self._settle_refusal(checked, proc_id):
                return None
        self.counts["deferred"] += 1
        return None

    def _reconcile_gate_launch(
        self, request: Request, lookup: AgentLookup, bead: BeadRecord | None
    ) -> tuple[Request, AgentLookup, BeadRecord | None] | None:
        """Follow an acknowledged gate launch whose proc may have refused it.

        ``None`` means this tick is done. The facts it returns go on to the normal
        mapping of a worker.
        """
        proc_id = request.launch_proc_id
        if not _grant_proof(lookup, bead):
            if read_refusal(self.admission, request, proc_id) is None:
                return request, lookup, bead
            checked = self._recheck_launch(request, None)
            if not checked.proven:
                if self._settle_refusal(checked, proc_id):
                    return None
                return request, lookup, bead
            request, lookup, bead = checked.request, checked.lookup, checked.bead
        if request.state is S.HELD:
            self.ledger.transition(request.request_id, expect=S.HELD, to=S.LAUNCHED)
            request = self._fresh(request)
            self.counts["acked"] += 1
            if lookup.agent is None:
                self._write_note(request, QUEUED, None)
        return request, lookup, bead

    def _settle_refusal(self, checked: _LaunchCheck, proc_id: object) -> bool:
        """Show a refused launch, and end it when its block is at fault.

        ``False`` means that no refusal is known, or that the bead or an agent says
        otherwise. A failed read decides nothing, so the next tick asks again.
        """
        request = checked.request
        refusal = read_refusal(self.admission, request, proc_id)
        if refusal is None:
            return False
        if not checked.certain:
            self.counts["deferred"] += 1
            return True
        if not _never_started(checked):
            return False
        settled = True
        if request.grant_state is not None:
            journal = self._journal_settlement(request, proc_id)
            if journal is None:
                self.counts["deferred"] += 1
                return True
            request, settled = journal
        if ends_the_run(refusal):
            if settled:
                self._drop_refused(request, refusal)
            else:
                self._reflect_core_hold(request, refusal_note(refusal))
            return True
        self._reflect_core_hold(request, refusal_note(refusal))
        self._notify_refusal(request, refusal)
        if settled:
            self._revoke_overdue_refusal(self._fresh(request))
        return True

    def _journal_settlement(
        self, request: Request, proc_id: object
    ) -> tuple[Request, bool] | None:
        """Whether admission has released and retired this exact refused launch.

        ``None`` means that the journal cannot be read or names something else.
        """
        if self.admission is None:
            return None
        grants, reservations, issue = journal_rows(
            read_admission_status(self.admission)
        )
        if issue:
            return None
        owned = lookup_owned_grant(request, grants)
        rows = [
            row
            for row in reservations
            if row.get("project") == request.destination.key
            and row.get("request_id") == request.request_id
        ]
        if (
            owned.conflict
            or owned.row is None
            or owned.row.get("state") not in GRANT_STATES
            or len(rows) != 1
            or rows[0].get("bead_id") != request.bead_id
            or rows[0].get("proc_id") != proc_id
            or rows[0].get("state") == "launched"
        ):
            return None
        request = persist_owned_grant(self.ledger, request, owned.row)
        return request, (
            rows[0].get("state") == "released"
            and request.grant_state in ("retired", "revoked")
        )

    def _drop_refused(self, request: Request, refusal: LaunchRefusal) -> None:
        """End a run whose ``sase`` block can never launch, and cancel its bead.

        The guarded close refuses a bead that someone has started to use. Each step
        is recorded before the next, so a pass that broke off is finished later.
        """
        assert request.bead_id is not None
        note = refusal_note(refusal)
        if request.bead_settled != "closed":
            try:
                self.beads.close(
                    request.destination.key,
                    request.bead_id,
                    reason=note,
                    withdrawal=request,
                )
            except (SaseApiError, BobCommandError):
                self._reflect_core_hold(request, note)
                self.counts["deferred"] += 1
                return
            request = self.ledger.annotate(
                request.request_id, expect=request.state, bead_settled="closed"
            )
        self._notify_refusal(request, refusal)
        self.ledger.transition(
            request.request_id, expect=request.state, to=S.DROPPED, reason=note
        )
        self.counts["dropped"] += 1
        self._write_note(self._fresh(request), "dropped", note, dropping=True)

    def _revoke_overdue_refusal(self, request: Request) -> None:
        """Hand a refused launch to triage once it was held long enough."""
        overdue = timedelta(hours=self.config.dispatch.held_revoke_hours)
        if (
            request.state is not S.HELD
            or request.held_since is None
            or self.ledger.now() - request.held_since < overdue
        ):
            return
        self.ledger.transition(
            request.request_id, expect=S.HELD, to=S.REVOKED, reason=TRIAGE_REASON
        )
        self.counts["revoked"] += 1

    def _notify_refusal(self, request: Request, refusal: LaunchRefusal) -> None:
        assert request.bead_id is not None
        self._notify(
            f"launch_refused:{request.request_id}",
            f"{request.bead_id} did not start",
            refusal_alert(
                refusal,
                bead_id=request.bead_id,
                host=host_slug(),
                config=self.config,
            ),
            request_id=request.request_id,
        )

    def _follow_core_decision(
        self, request: Request, reservation: Mapping[str, object]
    ) -> bool:
        """Show core's verdict on a launch that has not reached its submit.

        ``False`` leaves the launch to the proc and grace checks: a submit may
        have happened, core calls it unproven, or there is no decision.
        """
        decision = (self._grant_decisions or {}).get(
            (request.destination.key, request.request_id)
        )
        if decision is None:
            return False
        verdict = str(decision.get("verdict") or "")
        reason_code = str(decision.get("reason_code") or "")
        # The decision is as old as this pass. If it was resumable then, any
        # submit recorded since is too recent to call lost.
        resumable = verdict == "admit" and reason_code == SUBMIT_RESUMABLE
        if not resumable and not _is_preparing(reservation):
            return False
        if verdict in ("admit", "defer"):
            request = self._clear_grant_hold(request)
            self._write_note(request, QUEUED, None)
            return True
        if verdict == "hold" and reason_code != LAUNCH_UNPROVEN:
            reason = str(decision.get("reason_text") or "held").strip() or "held"
            self._reflect_core_hold(request, reason)
            return True
        if verdict == "retire":
            # Nothing was submitted, so the host releases it on its next pass.
            self.counts["deferred"] += 1
            return True
        return False

    def _recheck_launch(
        self, request: Request, reservation: Mapping[str, object] | None
    ) -> _LaunchCheck:
        """Re-read proof before alerting when a proc may have ended between reads.

        A gate launch has no reservation.
        """
        assert request.bead_id is not None
        project = request.destination.key
        bead_id = request.bead_id
        fresh_res: Mapping[str, object] | None = reservation
        res_launched = False
        journal_read = reservation is None
        if self.admission is not None and reservation is not None:
            try:
                latest_res = self.admission.reservation(project, request.request_id)
            except Exception:
                latest_res = None
            if latest_res is not None and latest_res.get("bead_id") in (
                None,
                bead_id,
            ):
                fresh_res = latest_res
                journal_read = True
                res_launched = str(latest_res.get("state") or "") == "launched"
        request, fresh_lookup, fresh_bead = self._read_again(request)
        usable = not fresh_lookup.unavailable and (
            request.mode == "research"
            or agent_matches_generation(request, fresh_lookup.agent)
        )
        proven = res_launched or (usable and _grant_proof(fresh_lookup, fresh_bead))
        if proven and reservation is not None:
            request = self._prove_grant_launch(request, fresh_res)
        return _LaunchCheck(
            request=request,
            lookup=fresh_lookup,
            bead=fresh_bead,
            proven=proven,
            certain=(
                journal_read and not fresh_lookup.unavailable and fresh_bead is not None
            ),
        )

    def _read_again(
        self, request: Request
    ) -> tuple[Request, AgentLookup, BeadRecord | None]:
        """The request's agent and bead as they are now, not as the run first read them.

        The run's one read can be some seconds old. That is fine for a card, which the
        next tick corrects, but not for an alert.
        """
        assert request.bead_id is not None
        project = request.destination.key
        if self.reads is not None:
            self.reads.forget_beads(project)
        try:
            bead = self.beads.bead(project, request.bead_id)
        except Exception:
            bead = None
        if self.reads is not None:
            for name in _worker_names(request, bead):
                self.reads.forget_agent(name)
            if request.swarm is not None:
                self.reads.forget_swarm(request.bead_id)
        try:
            request, lookup = self._look_up_worker(request, bead)
        except Exception:
            lookup = AgentLookup(unavailable=True)
        return request, lookup, bead

    def _recheck_waiting_grant(self, request: Request) -> Request | None:
        """Withdraw on drift or closure. ``None`` means this tick is done."""
        if self.directory is None or self.launcher is None:
            return request
        try:
            reason = LaunchDesk(
                ledger=self.ledger,
                bob=self.bob,
                directory=self.directory,
                config=self.config,
                beads=self.beads,
                gates=self.gates,
                launcher=self.launcher,
                admission=self.admission,
                cancels=self.cancels,
            ).recheck(request)
        except UNDECIDED:
            self.counts["deferred"] += 1
            return None
        if reason is None:
            return request
        if reason == TASK_CLOSED:
            if not self._withdraw_grant(request):
                return None
            self._drop_closed(self._fresh(request))
            return None
        if reason not in TRANSIENT_HOLDS:
            if not self._withdraw_grant(request):
                return None
            request = self._fresh(request)
            self._reflect_core_hold(request, reason)
            return None
        if reason in (NOT_WRITER, BEAD_UNAVAILABLE):
            self._reflect_core_hold(request, reason)
            return None
        return request

    def _prove_grant_launch(
        self, request: Request, reservation: Mapping[str, object] | None
    ) -> Request:
        """Persist launch facts once and hand the row to running/completion mapping."""
        now = self.ledger.now()
        proc = None
        if reservation is not None:
            proc = reservation.get("proc_id")
        annotations: dict[str, object] = {}
        if request.launch_submitted_at is None:
            annotations["launch_submitted_at"] = now
        if not request.acknowledged:
            annotations["launch_acked_at"] = now
            annotations["launch_proc_id"] = str(
                proc or request.launch_proc_id or "harvest"
            )
        if annotations:
            request = self.ledger.annotate(
                request.request_id, expect=request.state, **annotations
            )
        if request.state in (S.CLAIMED, S.HELD, S.LAUNCHING):
            self.ledger.transition(
                request.request_id, expect=request.state, to=S.LAUNCHED
            )
            request = self._fresh(request)
            self.counts["acked"] += 1
        return request

    def _hold_unproven_grant(self, request: Request, proc_id: str) -> None:
        if request.state is S.CLAIMED:
            self.ledger.transition(
                request.request_id, expect=S.CLAIMED, to=S.HELD, reason=UNPROVEN
            )
            request = self._fresh(request)
            self.counts["unproven"] += 1
        elif request.state is S.HELD and request.reason != UNPROVEN:
            self.ledger.transition(
                request.request_id, expect=S.HELD, to=S.HELD, reason=UNPROVEN
            )
            request = self._fresh(request)
        self._notify(
            f"launch_unproven:{request.request_id}",
            f"Launch of {request.bead_id} was unproven",
            unproven_alert(
                bead_id=str(request.bead_id),
                host=host_slug(),
                proc_id=proc_id or None,
                reserved=True,
            ),
            request_id=request.request_id,
        )
        self._write_note(request, "held", UNPROVEN)

    def _reflect_core_hold(self, request: Request, reason: str) -> None:
        if request.state in (S.CLAIMED, S.LAUNCHING):
            self.ledger.transition(
                request.request_id, expect=request.state, to=S.HELD, reason=reason
            )
            request = self._fresh(request)
            self.counts["held"] += 1
        elif request.state is S.HELD and request.reason != reason:
            self.ledger.transition(
                request.request_id, expect=S.HELD, to=S.HELD, reason=reason
            )
            request = self._fresh(request)
        self._write_note(request, "held", reason)

    def _clear_grant_hold(self, request: Request) -> Request:
        if request.state is S.HELD and request.held_from is S.CLAIMED:
            self.ledger.transition(request.request_id, expect=S.HELD, to=S.CLAIMED)
            return self._fresh(request)
        return request

    def _withdraw_grant(self, request: Request) -> bool:
        """Revoke launch eligibility. False when a reservation blocks revoke."""
        if self.admission is None:
            self.counts["deferred"] += 1
            return False
        if request.grant_state not in GRANT_JOURNAL or request.grant_state in (
            "revoked",
            "retired",
        ):
            return True
        try:
            payload = self.admission.revoke(request.destination.key, request.request_id)
        except SaseApiError:
            self.counts["deferred"] += 1
            return False
        if payload.get("state") != "revoked":
            self.counts["deferred"] += 1
            return False
        self.ledger.annotate(
            request.request_id, expect=request.state, grant_state="revoked"
        )
        return True

    def _resolve_unproven(
        self, request: Request, lookup: AgentLookup, bead: BeadRecord | None
    ) -> None:
        def proven() -> bool:
            in_progress = bead is not None and bead.in_progress
            return in_progress or bool(lookup.agent and lookup.agent.is_live)

        if not proven() and self.reads is not None:
            read_before = bead is not None
            request, lookup, bead = self._read_again(request)
            if lookup.unavailable or (read_before and bead is None):
                return  # the next tick decides
            if request.mode != "research" and not agent_matches_generation(
                request, lookup.agent
            ):
                lookup = AgentLookup()
        if not proven():
            self.ledger.transition(
                request.request_id, expect=S.LAUNCHING, to=S.HELD, reason=UNPROVEN
            )
            self.counts["unproven"] += 1
            self._notify(
                f"launch_unproven:{request.request_id}",
                f"Launch of {request.bead_id} was unproven",
                unproven_alert(
                    bead_id=str(request.bead_id),
                    host=host_slug(),
                    proc_id=request.launch_proc_id,
                    reserved=False,
                ),
                request_id=request.request_id,
            )
            self._write_note(self._fresh(request), "held", UNPROVEN)
            return
        self.ledger.annotate(
            request.request_id,
            expect=S.LAUNCHING,
            launch_acked_at=self.ledger.now(),
            launch_proc_id=request.launch_proc_id or "harvest",
        )
        self.ledger.transition(request.request_id, expect=S.LAUNCHING, to=S.LAUNCHED)
        self.counts["acked"] += 1
        self._map_note(self._fresh(request), lookup, bead)

    def _map_note(self, request: Request, lookup: AgentLookup, bead: object) -> None:
        if request.mode == "research":
            record = bead if isinstance(bead, BeadRecord) else None
            if _is_planned_research(request, record):
                self._map_planned_research(request, lookup, record)
            else:
                self._map_research(request, lookup, record)
            return
        if (
            request.swarm is not None
            and isinstance(bead, BeadRecord)
            and self._map_swarm(request, bead)
        ):
            return
        if request.mode == "plan":
            record = bead if isinstance(bead, BeadRecord) else None
            self._map_plan(request, lookup, record)
            return
        if request.enforced:
            record = bead if isinstance(bead, BeadRecord) else None
            self._map_enforced(request, lookup, record)
            return
        agent = lookup.agent
        if lookup.waiting:
            self._write_note(request, "needs_you", WAITING_REASON)
            return
        if agent is not None and agent.is_live:
            self._write_running(request, agent)
            return
        if agent is not None and agent.is_done:
            self._settle_end(request, agent)
            return
        if agent is not None:
            end = read_run_end(agent.artifacts_dir)
            if end is not None:
                self._settle_end(request, agent)
            elif request.state in (S.LAUNCHED, S.LAUNCHING, S.REVOKED):
                self._fail(request, FAILED_EVENT)
            return
        # Miss: a launched worker that dropped out of the index stays Checking.
        # Clear an obsolete launch hold to Queued without claiming liveness.
        self._clear_obsolete_launch_hold(request)
        return

    def _map_swarm(self, request: Request, bead: BeadRecord) -> bool:
        """Follow a task swarm's members until its owner starts.

        ``False`` leaves the note to the ordinary rules, which follow the owner. They
        also have the last word on a Failed card, and on a swarm whose bead an outside
        agent took over.
        """
        self._swarm_progress.pop(request.request_id, None)
        if (
            request.swarm is None
            or request.state is S.FAILED
            or not request.enforced
            or not self._enforcement_ready()
        ):
            return False
        assert request.bead_id is not None
        swarm = self._swarms().lookup(request.bead_id)
        if swarm is None or _has_left_swarm(request, swarm):
            return False
        if bead.is_closed and bead.resolution == CANCELED_RESOLUTION:
            # No member may be left behind a card that says Dropped.
            return has_live_member(swarm)
        stage = swarm_stage(swarm, request.swarm.agents)
        if stage.kind == "unclear":
            return True
        if stage.kind == "owner":
            known = "" if _shows_epic(request) else request.note_progress or ""
            self._swarm_progress[request.request_id] = (
                known if stage.progress is None else stage.progress
            )
            return False
        state, reason = "running", None
        if stage.kind == "asking":
            state, reason = "needs_you", WAITING_REASON
        elif stage.kind == "failed":
            state, reason = "failed", failure_reason(request.bead_id, stage.members[0])
        elif stage.kind == "queued" and request.note_state != "running":
            state = QUEUED
        self._write_plan_note(
            request,
            state,
            reason,
            bead,
            stage.completion(),
            AgentLookup(),
            progress="" if state == "failed" else stage.progress or "",
            unique_ids=(
                tuple(
                    member.completion.pending_notification_id or ""
                    for member in stage.members
                )
                if state == "needs_you"
                else None
            ),
            refresh_observation=state != QUEUED or request.note_state != QUEUED,
            failed_member=stage.members[0] if state == "failed" else None,
        )
        return True

    def _issue_tree(self, request: Request) -> Sequence[Mapping[str, Any]] | None:
        """Distinguish a validated tree without children from a failed read."""
        return read_issue_tree(self.beads, request.destination.key)

    def _map_plan(
        self,
        request: Request,
        lookup: AgentLookup,
        bead: BeadRecord | None,
        *,
        issue_rows: Sequence[Mapping[str, Any]] | None = None,
        parent_completion: HostCompletionRecord | None = None,
    ) -> None:
        """Map a planner, tale return, or child epic without guessing delivery.

        A caller that already read the issue tree passes it together with the
        worker's host completion, which may be a miss.
        """
        if not self._plan_mapping_ready(request) or bead is None:
            return
        assert request.bead_id is not None

        worker_name = _worker_agent_for(request)
        worker_matched = request.worker_run is None or agent_matches_generation(
            request, lookup.agent
        )
        already_read = issue_rows is not None
        if issue_rows is None:
            issue_rows = self._issue_tree(request)
            if issue_rows is None:
                return
        child_epic = child_plan(issue_rows, request.bead_id)
        has_returner = _has_returner(request, bead)
        if not worker_matched and child_epic is None and not has_returner:
            return
        if already_read:
            completion = parent_completion if worker_matched else None
        else:
            completion = self._host().lookup(worker_name) if worker_matched else None
        if _new_worker_decides(request, worker_name, completion, bead):
            # The epic is what the replaced worker left behind.
            child_epic = None

        if child_epic is None:
            if _stopped_cancellation(request, lookup, bead, completion):
                self._drop_canceled(request)
                return
            credited = self._credit_returner(
                request,
                worker_name=worker_name,
                completion=completion,
                lookup=lookup,
                bead=bead,
                sole_worker=True,
            )
            if credited.inconclusive:
                return
            completion, lookup, bead = (
                credited.completion,
                credited.lookup,
                credited.bead,
            )
            assert bead is not None
            if completion is None:
                # Only a missing session match permits the current named marker
                # fallback. A matched but unknown host observation is opaque.
                agent = lookup.agent
                if agent is None or agent.is_done:
                    self._clear_obsolete_launch_hold(request)
                    return
                if lookup.pending_gate:
                    reason = (
                        "waiting" if agent.has_pending_question else "plan approval"
                    )
                    self._write_plan_note(
                        request,
                        "needs_you",
                        reason,
                        bead,
                        None,
                        lookup,
                        progress="",
                        unique_ids=(),
                    )
                elif agent.has_wait_marker:
                    self._write_plan_note(
                        request,
                        QUEUED,
                        None,
                        bead,
                        None,
                        lookup,
                        progress="",
                        refresh_observation=request.note_state != QUEUED,
                    )
                return
            if completion.verdict == "needs_you":
                kind = completion.pending_gate_kind
                if _is_plan_approval_gate(kind):
                    reason = (
                        "waiting"
                        if _proven_plan_question(request, lookup, completion)
                        else "plan approval"
                    )
                else:
                    reason = "waiting"
                self._write_plan_note(
                    request,
                    "needs_you",
                    reason,
                    bead,
                    completion,
                    lookup,
                    progress="",
                    unique_ids=(completion.pending_notification_id or "",),
                )
                return
            if completion.verdict in ("", "unknown"):
                # Session priority: a gate_answered session outranks an older
                # named live record. Queue the answer once without terminal
                # facts; the live record is stale until new evidence arrives.
                if completion.waiting or completion.outcome == "gate_answered":
                    self._write_plan_note(
                        request,
                        QUEUED,
                        None,
                        bead,
                        completion,
                        lookup,
                        progress="",
                        refresh_observation=request.note_state != QUEUED,
                    )
                elif completion.outcome == "plan_committed":
                    if bead.finished and bead.return_record is not None:
                        self._write_plan_note(
                            request,
                            QUEUED,
                            None,
                            bead,
                            completion,
                            lookup,
                            progress="",
                            refresh_observation=request.note_state != QUEUED,
                        )
                    else:
                        self._write_plan_note(
                            request,
                            "declined",
                            CODERLESS,
                            bead,
                            completion,
                            lookup,
                            progress="",
                        )
                return
            if completion.verdict == "running":
                self._write_plan_note(
                    request,
                    "running",
                    None,
                    bead,
                    completion,
                    lookup,
                    progress="",
                )
                return
            if completion.verdict in ("failed", "finalizer_failed"):
                self._write_plan_note(
                    request,
                    "failed",
                    _plan_failure_reason(completion),
                    bead,
                    completion,
                    lookup,
                    progress="",
                )
                return
            if completion.verdict == "settled":
                if bead.return_record is None or (
                    not bead.finished and not bead.return_record.declined
                ):
                    self._write_plan_note(
                        request,
                        "failed",
                        "ended without a return",
                        bead,
                        completion,
                        lookup,
                        progress="",
                    )
                    return
                mapped = self._judge_answer(
                    request, bead, map_enforced_note(completion, bead)
                )
                if mapped.checking or mapped.state is None:
                    return
                self._write_plan_note(
                    request,
                    mapped.state,
                    mapped.reason,
                    bead,
                    completion,
                    lookup,
                    write_return=mapped.write_return,
                    progress="",
                )
                return
            return

        progress, phase_rows = _epic_progress(child_epic, issue_rows)
        epic_status = str(child_epic["status"]).casefold()
        epic_resolution = str(child_epic.get("resolution") or "done").casefold()
        if epic_status == "closed" and epic_resolution in {"canceled", "superseded"}:
            self._write_plan_note(
                request,
                "failed",
                "epic canceled",
                bead,
                completion,
                lookup,
                progress=progress,
            )
            return

        if epic_status == "closed" and epic_resolution == "done":
            land_id = _land_agent(child_epic)
            own_land = land = self._host().lookup(land_id)
            credited_land = self._credit_returner(
                request,
                worker_name=land_id,
                completion=land,
                lookup=lookup,
                bead=bead,
            )
            if credited_land.inconclusive:
                return
            land, lookup, bead = (
                credited_land.completion,
                credited_land.lookup,
                credited_land.bead,
            )
            assert bead is not None
            land_run = _EpicRun(
                land_id
                if land is own_land
                else _return_agent_name(bead, exclude=land_id) or land_id,
                land,
            )
            retained_closed = _decode_plan_questions(request.plan_question)
            retained_closed = (
                {k: v for k, v in retained_closed.items() if k == land_id}
                if retained_closed
                else {}
            )
            if land is None or land.verdict in ("", "unknown"):
                bare = land is None or (not land.waiting and land.outcome is None)
                if (
                    request.note_state == "needs_you"
                    and (_shows_epic(request) or bool(retained_closed))
                    and bare
                ):
                    if request.note_progress == progress:
                        # Retain a closed child's land question through a missing
                        # lookup or bare unknown without refreshing its timestamp.
                        # Avoid a write on an unchanged gap; keep the same
                        # protections for gateway-disabled requests via retained
                        # state rather than the published gate_id.
                        return
                    # Keep progress current without refreshing the question's
                    # timestamp.
                    expected_ids: tuple[str, ...] = ()
                    if retained_closed:
                        expected_ids = tuple(retained_closed.values())
                    elif request.note_gate_id:
                        expected_ids = (request.note_gate_id,)
                    self._write_plan_note(
                        request,
                        "needs_you",
                        request.note_reason or "waiting",
                        bead,
                        None,
                        lookup,
                        progress=progress,
                        unique_ids=expected_ids or None,
                        refresh_observation=False,
                        plan_questions=retained_closed or None,
                    )
                    return
                self._write_plan_note(
                    request,
                    QUEUED,
                    None,
                    bead,
                    land,
                    lookup,
                    progress=progress,
                    refresh_observation=(
                        request.note_state != QUEUED
                        or request.note_progress != progress
                    ),
                    plan_questions={},
                )
                return
            if land.verdict == "needs_you":
                retained_closed[land_id] = land.pending_notification_id or ""
                self._write_plan_note(
                    request,
                    "needs_you",
                    "waiting",
                    bead,
                    land,
                    lookup,
                    progress=progress,
                    unique_ids=(land.pending_notification_id or "",),
                    plan_questions=retained_closed,
                )
                return
            if land.verdict == "running":
                self._write_plan_note(
                    request,
                    "running",
                    None,
                    bead,
                    land,
                    lookup,
                    progress=progress,
                    plan_questions={},
                )
                return
            if land.verdict == "finalizer_failed":
                self._write_plan_note(
                    request,
                    "failed",
                    "finalizer failed",
                    bead,
                    land,
                    lookup,
                    progress=progress,
                    plan_questions={},
                    failed_run=land_run,
                )
                return
            if land.verdict == "failed":
                self._write_plan_note(
                    request,
                    "failed",
                    "land agent failed",
                    bead,
                    land,
                    lookup,
                    progress=progress,
                    plan_questions={},
                    failed_run=land_run,
                )
                return
            if land.verdict != "settled":
                self._write_plan_note(
                    request,
                    QUEUED,
                    None,
                    bead,
                    land,
                    lookup,
                    progress=progress,
                    refresh_observation=(
                        request.note_state != QUEUED
                        or request.note_progress != progress
                    ),
                )
                return
            if bead.return_record is None or (
                not bead.finished and not bead.return_record.declined
            ):
                self._write_plan_note(
                    request,
                    "failed",
                    "ended without a return",
                    bead,
                    land,
                    lookup,
                    progress=progress,
                    failed_run=land_run,
                )
                return
            mapped = self._judge_answer(request, bead, map_enforced_note(land, bead))
            if mapped.checking or mapped.state is None:
                return
            self._write_plan_note(
                request,
                mapped.state,
                mapped.reason,
                bead,
                land,
                lookup,
                write_return=mapped.write_return,
                progress=progress,
            )
            return

        if epic_status == "closed":
            self._write_plan_note(
                request,
                QUEUED,
                None,
                bead,
                completion,
                lookup,
                progress=progress,
                refresh_observation=(
                    request.note_state != QUEUED or request.note_progress != progress
                ),
            )
            return

        active_phases = [
            row for row in phase_rows if str(row["status"]).casefold() in _ACTIVE_PHASES
        ]
        checks: list[HostCompletionRecord | None] = [
            self._host().lookup(str(row["id"])) for row in active_phases
        ]
        land_id = _land_agent(child_epic)
        land = self._host().lookup(land_id)
        checks.append(land)
        # Per-worker retained questions (v9): which selected child and which
        # phase or land worker actually asked. Keyed by child ID so a
        # replacement child never inherits its predecessor's pending ID and no
        # facts leak across requests (per-request row).
        retained = _decode_plan_questions(request.plan_question)
        current_ids = {str(row["id"]) for row in phase_rows} | {land_id}
        retained = {k: v for k, v in retained.items() if k in current_ids}
        phase_status = {
            str(row["id"]): str(row.get("status", "")).casefold() for row in phase_rows
        }
        # Drop retained questions for closed phases: closure supersedes.
        for wid in list(retained):
            if wid != land_id and phase_status.get(wid) == "closed":
                del retained[wid]
        record_by_id: dict[str, HostCompletionRecord | None] = {}
        for row, rec in zip(active_phases, checks[:-1], strict=True):
            record_by_id[str(row["id"])] = rec
        # Look up open but inactive phases too so a new question or superseding
        # evidence there is resolved per worker rather than aggregated away.
        for row in phase_rows:
            pid = str(row["id"])
            if pid in record_by_id or phase_status.get(pid) == "closed":
                continue
            try:
                record_by_id[pid] = self._host().lookup(pid)
            except Exception:
                record_by_id[pid] = None
        record_by_id[land_id] = land
        # Resolve evidence for each worker before aggregating. A real answer,
        # explicit wait, replacement gate, resumed execution, terminal result
        # or closure of that phase supersedes its question.
        for wid, rec in list(record_by_id.items()):
            if wid != land_id and phase_status.get(wid) == "closed":
                retained.pop(wid, None)
                continue
            if rec is None:
                # Missing lookup is inconclusive: keep any retained question.
                continue
            if rec.verdict == "needs_you":
                # Replacement gate supersedes: store the current notification.
                retained[wid] = rec.pending_notification_id or ""
                continue
            if rec.verdict in ("", "unknown"):
                if rec.waiting and wid == land_id:
                    # An open epic with unfinished phases and a land question
                    # followed by the lander's own wait clears the question. A
                    # passive lander wait alone leaves a missing phase's
                    # question alone (other workers' retained entries stay).
                    retained.pop(wid, None)
                    continue
                if rec.waiting:
                    # Passive wait is idle, not proof of execution: keep.
                    continue
                if rec.outcome == "gate_answered":
                    # Real answer supersedes this worker's question.
                    retained.pop(wid, None)
                    continue
                if rec.outcome is not None:
                    # Any other outcome is new evidence: supersede to avoid
                    # retaining a stale question through contradictory reads,
                    # including unknown/gated with no wait.
                    retained.pop(wid, None)
                    continue
                # Bare unknown with no wait/outcome: inconclusive, keep.
                continue
            # Running, settled, failed, finalizer_failed: resumed execution,
            # terminal result or settled delivery supersedes this worker.
            retained.pop(wid, None)
        current_waiting_ids = [
            wid
            for wid, rec in record_by_id.items()
            if rec is not None and rec.verdict == "needs_you"
        ]
        current_waiting_recs = [
            record_by_id[wid]
            for wid in current_waiting_ids
            if record_by_id[wid] is not None
        ]
        # Preserve the unique opaque notification rule across workers. While a
        # retained worker is unresolved, a missed lookup for it cannot establish
        # that another worker's ID is unique: include retained notifications in
        # the uniqueness check and never substitute the spent launch ID.
        if current_waiting_recs:
            ordered_ids = sorted(retained)
            effective_ids = tuple(retained[w] for w in ordered_ids)
            # waiting[0] priority stays the first current needs_you in checks
            # order for facts; unique_ids uses all unresolved workers.
            first_current = next(
                (
                    item
                    for item in checks
                    if item is not None and item.verdict == "needs_you"
                ),
                current_waiting_recs[0],
            )
            self._write_plan_note(
                request,
                "needs_you",
                "waiting",
                bead,
                first_current,
                lookup,
                progress=progress,
                unique_ids=effective_ids,
                plan_questions=dict(retained),
            )
            return
        if retained:
            # No current needs_you, only retained gaps: preserve the right
            # worker's question through missing/unknown gaps, contradictory
            # unknown/gated with no wait, sibling waits, live siblings,
            # closing siblings (progress change) and parent failures. Keep
            # progress current without refreshing the timestamp; avoid a write
            # on an unchanged gap. Same protections for missing land and
            # gateway-disabled (retained state, not published gate_id).
            if request.note_state == "needs_you":
                ordered_ids = sorted(retained)
                effective_ids = tuple(retained[w] for w in ordered_ids)
                expected_gate: str | None
                try:
                    expected_gate = self._resolved_gate_id(
                        request,
                        "needs_you",
                        completion=None,
                        unique_ids=effective_ids,
                        publish=True,
                    )
                except Exception:
                    expected_gate = None
                same_gate = (expected_gate or None) == (request.note_gate_id or None)
                same_reason = (request.note_reason or "waiting") == "waiting"
                if request.note_progress == progress and same_gate and same_reason:
                    return
                self._write_plan_note(
                    request,
                    "needs_you",
                    request.note_reason or "waiting",
                    bead,
                    None,
                    lookup,
                    progress=progress,
                    unique_ids=effective_ids or None,
                    refresh_observation=False,
                    plan_questions=dict(retained),
                )
                return
            # Note is not needs_you but unresolved questions remain (e.g. after
            # reopen): restore without claiming new liveness.
            ordered_ids = sorted(retained)
            effective_ids = tuple(retained[w] for w in ordered_ids)
            self._write_plan_note(
                request,
                "needs_you",
                "waiting",
                bead,
                None,
                lookup,
                progress=progress,
                unique_ids=effective_ids or None,
                refresh_observation=False,
                plan_questions=dict(retained),
            )
            return
        waiting = [
            item for item in checks if item is not None and item.verdict == "needs_you"
        ]
        if waiting:
            self._write_plan_note(
                request,
                "needs_you",
                "waiting",
                bead,
                waiting[0],
                lookup,
                progress=progress,
                unique_ids=tuple(
                    item.pending_notification_id or "" for item in waiting
                ),
                plan_questions={},
            )
            return

        live = next(
            (item for item in checks if item is not None and item.verdict == "running"),
            None,
        )
        if live is not None:
            self._write_plan_note(
                request,
                "running",
                None,
                bead,
                live,
                lookup,
                progress=progress,
                plan_questions=dict(retained),
            )
            return

        all_phases_done = _all_phases_done(progress, phase_rows)
        if all_phases_done and land is not None and land.waiting:
            # A lander can briefly be awaiting phase settlement after every
            # phase has closed. Keep the progress visible while that recorded
            # wait is being finalized.
            self._write_plan_note(
                request,
                "running",
                None,
                bead,
                land,
                lookup,
                progress=progress,
                plan_questions=dict(retained),
            )
            return

        check_ids = [*(str(row["id"]) for row in active_phases), land_id]
        failed_run = self._failure_to_report(
            request,
            [_EpicRun(*each) for each in zip(check_ids, checks, strict=True)],
        )
        failed = None if failed_run is None else failed_run.completion
        if failed_run is not None and failed is not None:
            if self._apply_open_epic_returner(
                request,
                worker_name=failed_run.name,
                completion=failed,
                lookup=lookup,
                bead=bead,
                progress=progress,
                retained=retained,
            ):
                return
            reason = (
                "finalizer failed"
                if failed.verdict == "finalizer_failed"
                else "land agent failed"
                if failed_run.name == land_id
                else "phase failed"
            )
            self._write_plan_note(
                request,
                "failed",
                reason,
                bead,
                failed,
                lookup,
                progress=progress,
                plan_questions=dict(retained),
                failed_run=failed_run,
            )
            return

        # Separate a wait from proof that execution took over. A lander blocked
        # on unfinished phases (`waiting.json`) is idle rather than active
        # child progress, so it must neither mask inconclusive phase reads nor
        # suppress a failed monitor. A passive unknown+waiting alone never
        # proves takeover; only real child questions, live work, child failures,
        # settled delivery or gate_answered/plan_committed outcomes do.
        child_execution = any(
            item is not None
            and (
                item.verdict
                in {"needs_you", "running", "settled", "failed", "finalizer_failed"}
                or item.outcome in {"gate_answered", "plan_committed"}
            )
            for item in checks
        )
        inconclusive_checks = all(
            item is None
            or (
                item.verdict in ("", "unknown")
                and (not item.waiting or (item is land and not all_phases_done))
                and item.outcome is None
            )
            for item in checks
        )
        if (
            request.note_state == "running"
            and not child_execution
            and _shows_epic(request)
            and inconclusive_checks
        ):
            # Preserve the last proven child activity through a temporary lookup
            # gap without renewing its observation timestamp. A first graph
            # observation (no Epic progress yet) is not a gap: fall through to
            # Queued or a confirmed parent failure with fresh progress.
            return
        # Once the child has demonstrably taken over (Epic progress already
        # written), an old launch failure must not reappear on a gap or wait.
        # Preserve priority for real child questions, live work, child failures
        # and settled delivery.
        took_over = _shows_epic(request)
        if (
            completion is not None
            and completion.verdict in {"failed", "finalizer_failed"}
            and not child_execution
            and not took_over
        ):
            if self._apply_open_epic_returner(
                request,
                worker_name=worker_name,
                completion=completion,
                lookup=lookup,
                bead=bead,
                progress=progress,
                retained=retained,
            ):
                return
            self._write_plan_note(
                request,
                "failed",
                _plan_failure_reason(completion),
                bead,
                completion,
                lookup,
                progress=progress,
                plan_questions=dict(retained),
            )
            return

        if request.state is S.FAILED and self._apply_open_epic_returner(
            request,
            worker_name=worker_name,
            completion=None,
            lookup=lookup,
            bead=bead,
            progress=progress,
            retained=retained,
        ):
            return

        if (
            request.note_state == "needs_you"
            and bool(request.note_progress)
            and request.note_progress == progress
            and inconclusive_checks
        ):
            # Retain a known child question through absence or inconclusive
            # reads without refreshing its timestamp. A real answer, current
            # replacement gate, recorded wait, or other superseding evidence
            # still takes effect above; a first visible child superseding a
            # parent approval has different progress and falls through.
            return

        # A visible child proves that its parent approval was answered. Until a
        # phase or lander has a current verdict, show its queued state and keep
        # the sparse phase count without renewing an unchanged graph heartbeat.
        self._write_plan_note(
            request,
            QUEUED,
            None,
            bead,
            completion,
            lookup,
            progress=progress,
            refresh_observation=(
                request.note_state != QUEUED or request.note_progress != progress
            ),
            plan_questions=dict(retained),
        )

    def _write_plan_note(
        self,
        request: Request,
        state: str,
        reason: str | None,
        bead: BeadRecord | None,
        completion: HostCompletionRecord | None,
        lookup: AgentLookup,
        *,
        write_return: bool = False,
        progress: str,
        unique_ids: Sequence[str] | None = None,
        refresh_observation: bool = True,
        plan_questions: Mapping[str, str] | None = None,
        failed_member: TaskSwarmMemberRecord | None = None,
        failed_run: _EpicRun | None = None,
    ) -> None:
        if self._hold_failure_for_recovery(request, state, reason, completion):
            state = QUEUED
            reason = None
        if not progress and state in {QUEUED, "running", "needs_you"}:
            progress = self._swarm_progress.get(request.request_id, progress)
        if request.state is S.FAILED and state not in {
            "review",
            "review_thin",
            "declined",
        }:
            return
        if state == "failed" and self._cancel_explains(request):
            return
        if state in REVIEW_NOTES and (
            completion is None
            or completion.verdict != "settled"
            or bead is None
            or not bead.finished
            or bead.return_record is None
        ):
            self._trip(TRIP_FALSE_REVIEW)
            return
        request = self._ensure_launched(request)
        facts = (
            _completion_facts(
                completion,
                lookup.agent,
                host=host_slug(),
                now=iso(self.ledger.now()),
                include_terminal=state not in {QUEUED, "running", "needs_you"},
            )
            if refresh_observation
            else {}
        )
        recorded = None if bead is None else bead.return_record
        returning = _return_write(recorded, write=write_return)
        written = self._write_note(
            request,
            state,
            reason,
            facts=facts,
            outcome=returning.outcome,
            summary=returning.summary,
            verify=returning.verify,
            evidence=returning.evidence,
            progress=progress,
            completion=completion,
            unique_ids=unique_ids,
        )
        if not written:
            return
        if plan_questions is not None:
            encoded = _encode_plan_questions(plan_questions)
            if (encoded or None) != (request.plan_question or None):
                try:
                    self.ledger.annotate(
                        request.request_id,
                        expect=request.state,
                        plan_question=encoded,
                    )
                except (LedgerError, StaleStateError):
                    self.counts["deferred"] += 1
                    return
        if state == "failed" and failed_run is not None and failed_run.started is None:
            # The facts then have the start of the parent or of an older run. Any run
            # of the epic would look newer than that.
            self.ledger.annotate(
                request.request_id,
                expect=request.state,
                note_facts=_without_start(self._fresh(request).note_facts),
            )
        target = _ledger_state(state)
        if (
            request.state in (S.LAUNCHED, S.REVOKED, S.LAUNCHING, S.FAILED)
            and target in TERMINAL_FROM
            and not (request.state is S.FAILED and target is S.FAILED)
        ):
            self.ledger.transition(
                request.request_id,
                expect=request.state,
                to=target,
                reason=reason if target in (S.FAILED, S.HELD) else None,
            )
            request = self._fresh(request)
        self.counts["harvested"] += 1
        if state == "failed":
            self._notify_failed_card(
                request,
                reason or "plan delivery failed",
                member=failed_member,
                run=failed_run,
            )

    def _map_planned_research(
        self, request: Request, lookup: AgentLookup, bead: BeadRecord | None
    ) -> None:
        """Map a swarm whose planner owns the bead: its research, then its plan.

        The plan stage always wins. Research progress shows only while the
        planner provably has not started, and it never decides delivery.
        """
        if not self._plan_mapping_ready(request) or bead is None:
            return
        assert request.bead_id is not None
        rows = self._issue_tree(request)
        if rows is None:
            return
        owner = _worker_agent_for(request)
        completion = self._host().lookup(owner)
        if (
            child_plan(rows, request.bead_id) is None
            and not bead.is_closed
            and request.state is not S.FAILED
            # An agent that took over from the planner never waits for the research.
            and (request.first_worker is None or is_research_planner(owner))
        ):
            clan_name = research_clan_names(request, bead)[0]
            awaits = _awaits_research(owner, f"{clan_name}.final", lookup, completion)
            if awaits is not False:
                clan = (
                    self._look_up_clan(request, bead)[1]
                    if self._research_ready()
                    else None
                )
                lead = None if clan is None else clan.lead
                if lead is None or lead.verdict != "settled":
                    if awaits:
                        self._map_research_stage(request, bead, clan)
                    return
        # As in plan mode, an unrelated agent that reuses the planner's name
        # contributes nothing; only a child epic can still be tracked.
        matched = agent_matches_generation(request, lookup.agent)
        self._map_plan(
            request,
            lookup if matched else AgentLookup(),
            bead,
            issue_rows=rows,
            parent_completion=completion,
        )

    def _look_up_clan(
        self, request: Request, bead: BeadRecord | None
    ) -> tuple[str, ResearchClanRecord | None]:
        """The request's swarm: the clan's name, and what the host says of it.

        While nothing records the owner, the clan has the first name that exists.
        """
        names = research_clan_names(request, bead)
        for name in names:
            clan = self._research().lookup_clan(name)
            if clan is not None:
                return name, clan
        return names[0], None

    def _map_research_stage(
        self, request: Request, bead: BeadRecord, clan: ResearchClanRecord | None
    ) -> None:
        """Show a planning swarm's research while its planner waits on the lead."""
        stage = None if clan is None else research_stage_clan(clan)
        mapped = map_research_note(stage, bead)
        self._write_research_note(
            request,
            mapped,
            agent=None,
            bead=bead,
            clan=stage,
            publisher=None if stage is None else stage.lead,
        )

    def _plan_mapping_ready(self, request: Request) -> bool:
        return bool(
            request.enforced
            and self.config.modes.plan
            and self.config.enforcement.enabled
            and self._enforcement_ready()
            and self._plan_ready()
            and request.bead_id is not None
        )

    def _plan_ready(self) -> bool:
        if self.plan_support is None:
            self.plan_support = detect_plan_support()
        return self.plan_support.ready

    def _escalate_direct_to_plan(
        self,
        request: Request,
        lookup: AgentLookup,
        bead: BeadRecord,
        *,
        issue_rows: Sequence[Mapping[str, Any]],
        completion: HostCompletionRecord | None,
    ) -> bool:
        """Upgrade a validated child epic from direct to plan."""
        if (
            not self.config.modes.plan
            or not self.config.enforcement.enabled
            or not self._enforcement_ready()
            or not self._plan_ready()
            or request.bead_id is None
        ):
            return False
        try:
            upgraded = self.ledger.upgrade_mode(
                request.request_id, expect=request.state, to_mode="plan"
            )
        except (IllegalTransitionError, StaleStateError, LedgerError):
            return False
        self._map_plan(
            upgraded,
            lookup,
            bead,
            issue_rows=issue_rows,
            parent_completion=completion,
        )
        return True

    def _skill_claimed_research_mapping(
        self,
        request: Request,
        bead: BeadRecord | None,
        *,
        clan: ResearchClanRecord | None,
        reports: Sequence[ResearchReportFacts],
        publisher: HostCompletionRecord | None,
        publisher_name: str,
        use_linker: bool,
        linker_expected: bool,
    ) -> EnforcedMapping | None:
        """Complete a skill-claimed linker handoff, or the ordinary research map.

        ``None`` means this tick already wrote Checking and should return.
        """
        if (
            request.claim_source in {"skill", "cli"}
            and use_linker
            and request.bead_id is not None
            and publisher is not None
            and publisher.verdict == "settled"
            and bead is not None
            and not bead.is_closed
            and bead.return_record is not None
            and bead.return_record.outcome == "done"
        ):
            verified = _verified_skill_linker_report(clan, reports, publisher_name)
            if verified is None:
                return EnforcedMapping(
                    "failed", REASON_REPORT_NOT_REGISTERED, write_return=True
                )
            # A question without its answer stays open once its report is cited,
            # so later ticks have nothing to write.
            cited = {verified.ref, verified.label} <= set(bead.return_record.evidence)
            if not (bead.held_for_answer and cited):
                try:
                    bead = self.beads.complete_verified_research(
                        request.destination.key,
                        request.bead_id,
                        canonical_ref=verified.ref,
                        canonical_label=verified.label,
                    )
                except SaseApiError:
                    self._write_checking(request)
                    return None
        return map_research_note(
            clan, bead, reports=reports, linker_expected=linker_expected
        )

    def _map_enforced(
        self,
        request: Request,
        lookup: AgentLookup,
        bead: BeadRecord | None,
    ) -> None:
        if not self._enforcement_ready():
            return
        worker_name = _worker_agent_for(request)
        worker_matched = request.worker_run is None or agent_matches_generation(
            request, lookup.agent
        )
        has_returner = _has_returner(request, bead)
        if not worker_matched and not has_returner:
            return
        completion = self._host().lookup(worker_name) if worker_matched else None
        if not worker_matched:
            lookup = AgentLookup()

        # A direct worker can hand off to a child before its sponsor closes.
        # Only a cancellation candidate needs a tree read on a session gap.
        canceled = _stopped_cancellation(request, lookup, bead, completion)
        handoff = completion is not None and (
            _reports_plan_handoff(completion) or completion.verdict == "settled"
        )
        if (
            request.mode == "direct"
            and (canceled or handoff)
            and bead is not None
            and request.bead_id is not None
        ):
            rows = self._issue_tree(request)
            if rows is not None and child_plan(rows, request.bead_id) is not None:
                if self._escalate_direct_to_plan(
                    request, lookup, bead, issue_rows=rows, completion=completion
                ):
                    return
            elif canceled and rows is not None:
                self._drop_canceled(request)
            if canceled:
                # Never fall back to the parent on an unreadable tree or
                # when a child exists but the upgrade could not run.
                return

        credited = self._credit_returner(
            request,
            worker_name=worker_name,
            completion=completion,
            lookup=lookup,
            bead=bead,
            sole_worker=True,
        )
        if credited.inconclusive:
            return
        completion, lookup, bead = credited.completion, credited.lookup, credited.bead

        if completion is None:
            agent = lookup.agent
            if agent is None or agent.is_done:
                self._clear_obsolete_launch_hold(request)
                return
            if lookup.pending_gate:
                self._write_plan_note(
                    request,
                    "needs_you",
                    "waiting",
                    bead,
                    None,
                    lookup,
                    progress="",
                    unique_ids=(),
                )
            elif agent.has_wait_marker:
                self._write_plan_note(
                    request,
                    QUEUED,
                    None,
                    bead,
                    None,
                    lookup,
                    progress="",
                    refresh_observation=request.note_state != QUEUED,
                )
            return

        if completion.verdict in ("", "unknown"):
            # Session priority: gate_answered outranks a stale named live
            # record. Queue without terminal facts until new evidence arrives.
            if completion.waiting or completion.outcome == "gate_answered":
                self._write_plan_note(
                    request,
                    QUEUED,
                    None,
                    bead,
                    completion,
                    lookup,
                    progress="",
                    refresh_observation=request.note_state != QUEUED,
                )
                return
            if completion.outcome == "plan_committed":
                if (
                    bead is not None
                    and bead.finished
                    and bead.return_record is not None
                ):
                    self._write_plan_note(
                        request,
                        QUEUED,
                        None,
                        bead,
                        completion,
                        lookup,
                        progress="",
                        refresh_observation=request.note_state != QUEUED,
                    )
                else:
                    self._write_plan_note(
                        request,
                        "declined",
                        CODERLESS,
                        bead,
                        completion,
                        lookup,
                        progress="",
                    )
                return
            # A matched bare unknown is not a reason to refresh a stale note.
            return

        mapped = self._judge_answer(request, bead, map_enforced_note(completion, bead))
        if mapped.checking:
            return
        assert mapped.state is not None
        was_failed = request.state is S.FAILED
        if was_failed and mapped.state not in {"review", "review_thin", "declined"}:
            return
        if mapped.state in REVIEW_NOTES and (
            completion is None
            or completion.verdict != "settled"
            or bead is None
            or bead.return_record is None
        ):
            self._trip(TRIP_FALSE_REVIEW)
            return
        reason = mapped.reason
        if mapped.state == "needs_you":
            # A plan gate on an enforced direct request keeps the plan
            # approval reason while retaining direct mode until a validated
            # child exists. Ordinary direct questions stay waiting.
            kind = completion.pending_gate_kind
            if kind is not None and _is_plan_approval_gate(kind):
                reason = "plan approval"
        if mapped.state == "failed" and (
            completion.verdict == "finalizer_failed"
            or completion.outcome
            in {
                "plan_rejected",
                "rejected",
                "cancelled",
                "canceled",
                "stopped",
                "timeout",
                "followup_failed",
            }
        ):
            reason = _plan_failure_reason(completion)
        unique_ids = (
            (completion.pending_notification_id or "",)
            if mapped.state == "needs_you"
            else None
        )
        self._write_plan_note(
            request,
            mapped.state,
            reason,
            bead,
            completion=completion,
            lookup=lookup,
            write_return=mapped.write_return,
            progress="",
            unique_ids=unique_ids,
        )

    def _map_research(
        self,
        request: Request,
        lookup: AgentLookup,
        bead: BeadRecord | None,
    ) -> None:
        if (
            (not request.enforced and request.state is not S.FAILED)
            or not self._enforcement_ready()
            or not self._research_ready()
        ):
            self._write_checking(request)
            return
        lead_name = research_owner_name(request, bead)
        clan_name, clan = self._look_up_clan(request, bead)
        linker_expected = bool(
            bead is not None and bead.fields.get("research_linker") == "true"
        )
        if request.first_worker is not None and not _is_research_lead(lead_name):
            # An agent from outside the swarm took over, and has to register the report
            # itself. Nothing that the swarm did or failed to do counts any more.
            clan = ResearchClanRecord(
                clan=clan_name, lead_name=lead_name, lead=self._host().lookup(lead_name)
            )
            linker_expected = False
        use_linker = bool(
            linker_expected
            or (
                clan is not None
                and (clan.linker_name is not None or clan.linker is not None)
            )
        )
        publisher_name = (
            (
                clan.linker_name
                if clan is not None and clan.linker_name
                else f"{clan_name}.linker"
            )
            if use_linker
            else (clan.lead_name if clan is not None else lead_name)
        )
        publisher = (
            (clan.linker if use_linker else clan.lead) if clan is not None else None
        )
        reports = (
            self._research().lookup_report(publisher_name)
            if clan is not None
            and publisher is not None
            and publisher.verdict == "settled"
            else ()
        )
        mapped = self._skill_claimed_research_mapping(
            request,
            bead,
            clan=clan,
            reports=reports,
            publisher=publisher,
            publisher_name=publisher_name,
            use_linker=use_linker,
            linker_expected=linker_expected,
        )
        if mapped is None:
            return
        mapped = self._judge_answer(request, bead, mapped)
        self._write_research_note(
            request,
            mapped,
            agent=lookup.agent,
            bead=bead,
            clan=clan,
            publisher=publisher,
        )

    def _write_research_note(
        self,
        request: Request,
        mapped: EnforcedMapping,
        *,
        agent: NamedAgentRecord | None,
        bead: BeadRecord | None,
        clan: ResearchClanRecord | None,
        publisher: HostCompletionRecord | None,
    ) -> None:
        """Write one research mapping behind the shared delivery safeguards."""
        if mapped.checking:
            self._write_checking(request)
            return
        assert mapped.state is not None
        was_failed = request.state is S.FAILED
        if was_failed and mapped.state not in {"review", "review_thin", "declined"}:
            return
        if mapped.state in REVIEW_NOTES and (
            clan is None
            or publisher is None
            or publisher.verdict != "settled"
            or bead is None
            or bead.return_record is None
            or not mapped.report_artifact
        ):
            self._trip(TRIP_FALSE_REVIEW)
            return
        request = self._ensure_launched(request)
        if self._hold_failure_for_recovery(
            request,
            mapped.state,
            mapped.reason,
            publisher,
        ):
            facts = _research_facts(
                clan,
                publisher,
                agent,
                active=False,
                host=host_slug(),
                now=iso(self.ledger.now()),
            )
            if self._write_note(request, QUEUED, None, facts=facts):
                self.counts["harvested"] += 1
            return
        if mapped.state == "failed" and self._cancel_explains(request):
            return
        target = _ledger_state(mapped.state)
        if (
            request.state in (S.LAUNCHED, S.REVOKED, S.LAUNCHING)
            or request.state is S.FAILED
        ) and target is not None:
            self.ledger.transition(
                request.request_id,
                expect=request.state,
                to=target,
                reason=mapped.reason if target in (S.FAILED, S.HELD) else None,
            )
            request = self._fresh(request)
        facts = _research_facts(
            clan,
            publisher,
            agent,
            active=mapped.state in ("running", "needs_you"),
            host=host_slug(),
            now=iso(self.ledger.now()),
        )
        recorded = None if bead is None else bead.return_record
        returning = _return_write(recorded, write=mapped.write_return)
        unique_ids: tuple[str, ...] | None = None
        if mapped.state == "needs_you" and clan is not None:
            members = [
                *clan.researchers.values(),
                *(() if clan.lead is None else (clan.lead,)),
                *(() if clan.linker is None else (clan.linker,)),
            ]
            unique_ids = tuple(
                member.pending_notification_id or ""
                for member in members
                if member.verdict == "needs_you"
            )
        self._write_note(
            request,
            mapped.state,
            mapped.reason,
            facts=facts,
            outcome=returning.outcome,
            summary=returning.summary,
            verify=returning.verify,
            evidence=returning.evidence,
            report_artifact=mapped.report_artifact,
            unique_ids=unique_ids,
        )
        self.counts["harvested"] += 1
        if mapped.state == "failed" and not was_failed:
            self._notify_failed_card(request, mapped.reason or REASON_NO_RETURN)

    def _judge_answer(
        self, request: Request, bead: BeadRecord | None, mapped: EnforcedMapping
    ) -> EnforcedMapping:
        """``mapped``, checked against the answer when a question bead finishes."""
        if (
            bead is None
            or not is_question_bead(bead.fields)
            or mapped.state not in REVIEW_NOTES
        ):
            return mapped
        line = self._question_line(request)
        question = None if line is None else line.question
        return map_question_note(
            mapped, bead, answered=None if question is None else question.has_answer
        )

    def _question_line(self, request: Request) -> AgentRequest | None:
        """The bead's task, or ``None`` when it is gone.

        A task that moved after its claim is no longer at the anchor, where another
        one may be by now, but bob keeps the agent note pointing at it. Trouble that
        can pass, such as a timeout, raises, so the next tick asks again.
        """
        try:
            return self._task_of(request)
        except BobCommandError as exc:
            _require_refusal(exc)
        try:
            task = self.bob.show_agent(request.bead_id or "").task
            return None if task is None else self.bob.request_for_task(task)
        except BobCommandError as exc:
            _require_refusal(exc)
        return None

    def _task_of(self, request: Request) -> AgentRequest:
        """The request's task: the line at its anchor, unless that is another one."""
        line = self.bob.request_for_task(request.anchor)
        if run_home.shows(line, request):
            return line
        return run_home.find_home(self.ledger, self.bob, request) or line

    def _enforcement_ready(self) -> bool:
        if self.support is None:
            self.support = detect_enforcement_support()
        return self.support.ready

    def _research_ready(self) -> bool:
        if self.research_support is None:
            self.research_support = detect_research_support()
        return self.research_support.ready

    def _publish_gate_id(self) -> bool:
        if not self.config.gateway.gate_id:
            return False
        if self.gateway_support is None:
            self.gateway_support = detect_gateway_support(self.bob)
        return self.gateway_support.ready

    def _resolved_gate_id(
        self,
        request: Request,
        state: str,
        *,
        completion: HostCompletionRecord | None = None,
        unique_ids: Sequence[str] | None = None,
        publish: bool = True,
    ) -> str | None:
        if not publish or not self._publish_gate_id():
            return None
        return resolve_pending_gate_id(
            state=state,
            completion=completion,
            launch_notification_id=request.gate_notification_id,
            unique_ids=unique_ids,
        )

    def _host(self) -> HostCompletionLookup:
        if self.host_completion is None:
            self.host_completion = SaseHostCompletion()
        return self.host_completion

    def _research(self) -> ResearchClanLookup:
        if self.research_clan is None:
            self.research_clan = SaseResearchClan()
        return self.research_clan

    def _swarms(self) -> TaskSwarmLookup:
        if self.task_swarms is None:
            self.task_swarms = SaseTaskSwarms()
        return self.task_swarms

    def _clear_obsolete_launch_hold(self, request: Request) -> bool:
        """Clear a stale ``launch unproven`` or ``not started`` note once proven."""
        if (
            request.grant_state in GRANT_JOURNAL
            and (request.state is S.LAUNCHED or request.acknowledged)
            and request.note_state == "held"
            and _is_launch_hold(request.note_reason)
        ):
            self._write_note(request, QUEUED, None)
            return True
        return False

    def _write_checking(self, request: Request) -> None:
        state = request.note_state
        if state is None:
            return
        # Never renew an obsolete hold or a false heartbeat on grant-backed
        # rows. A proven launch whose note is still held/unproven clears to
        # Queued without claiming liveness when worker status is still pending.
        # A previous Running observation ages into Checking by writing nothing
        # when facts go missing; Bob's unknown state stays terminal and is
        # never written for a temporary gap. Direct/gate rows keep the
        # existing Checking renewal.
        if request.grant_state in GRANT_JOURNAL:
            if self._clear_obsolete_launch_hold(request):
                return
            if state in ("running", QUEUED) or (
                state == "held" and _is_launch_hold(request.note_reason)
            ):
                return
        self._write_note(
            request,
            state,
            request.note_reason,
            facts={"observed_at": iso(self.ledger.now())},
            publish_gate=False,
        )

    def _write_running(self, request: Request, agent: NamedAgentRecord) -> None:
        if request.state is S.LAUNCHING:
            self.ledger.transition(
                request.request_id, expect=S.LAUNCHING, to=S.LAUNCHED
            )
            request = self._fresh(request)
        meta = read_agent_meta(agent.artifacts_dir) if agent.artifacts_dir else {}
        facts = _live_facts(meta, host=host_slug(), now=iso(self.ledger.now()))
        self._write_note(request, "running", None, facts=facts)
        self.counts["harvested"] += 1

    def _settle_end(self, request: Request, agent: NamedAgentRecord) -> None:
        artifacts = agent.artifacts_dir
        done = artifacts / DONE_FILE if artifacts is not None else None
        if done is None or not done.is_file():
            self._trip(TRIP_FALSE_REVIEW)
            return
        end = read_run_end(artifacts)
        if end is None:
            self._trip(TRIP_FALSE_REVIEW)
            return
        update = end_update(end, status=agent.outcome)
        if update.state in REVIEW_NOTES and not done.is_file():
            self._trip(TRIP_FALSE_REVIEW)
            return
        target = _ledger_state(update.state)
        if target is S.FAILED and self._cancel_explains(request):
            return
        reason = update.event if target is S.FAILED else None
        request = self._ensure_launched(request)
        if request.state in (S.LAUNCHED, S.REVOKED, S.FAILED) and target is not None:
            self.ledger.transition(
                request.request_id,
                expect=request.state,
                to=target,
                reason=reason if target in (S.FAILED, S.HELD) else None,
            )
            request = self._fresh(request)
        facts = _end_facts(agent, end, host=host_slug(), now=iso(self.ledger.now()))
        self._write_note(request, update.state, reason, facts=facts)
        self.counts["harvested"] += 1

    def _fail(self, request: Request, reason: str) -> None:
        if self._cancel_explains(request):
            return
        request = self._ensure_launched(request)
        if request.state in (S.LAUNCHED, S.REVOKED, S.LAUNCHING):
            self.ledger.transition(
                request.request_id, expect=request.state, to=S.FAILED, reason=reason
            )
            request = self._fresh(request)
        self._write_note(request, "failed", reason)
        self.counts["harvested"] += 1
        self._notify_failed_card(request, reason)

    def _hold_failure_for_recovery(
        self,
        request: Request,
        state: str,
        reason: str | None,
        completion: HostCompletionRecord | None,
    ) -> bool:
        if (
            state != "failed"
            or reason not in {"ended without a return", "run failed"}
            or completion is None
            or completion.recovery not in {"pending", "active", "unknown"}
            or completion.ended_at is None
        ):
            return False
        age = self.ledger.now().timestamp() - completion.ended_at
        return 0 <= age <= 30 * 60

    def _notify_failed_card(
        self,
        request: Request,
        reason: str,
        *,
        member: TaskSwarmMemberRecord | None = None,
        run: _EpicRun | None = None,
    ) -> None:
        """Say once that a run failed, and once more for each run that took it over.

        When a ``member`` of a task swarm failed, each of its runs counts. So does each
        ``run`` of an agent in a child epic.
        """
        key = (
            _failure_key(request)
            if run is None
            else _failure_key(request, run.name, run.started)
        )
        detail = f"Agent Card: {request.bead_id}"
        if member is not None:
            key = f"{key}:{member.agent_name}:{member.completion.launched_at}"
            detail = (
                f"{detail}. To retry, run `sase bead work {request.bead_id}`. It "
                "starts only what failed, and the swarm's owner then runs by itself."
            )
        self._notify(
            key,
            f"{request.bead_id} failed: {reason}",
            detail,
            request_id=request.request_id,
        )

    def _ensure_launched(self, request: Request) -> Request:
        if request.state is S.LAUNCHING:
            self.ledger.transition(
                request.request_id, expect=S.LAUNCHING, to=S.LAUNCHED
            )
            return self._fresh(request)
        return request

    def _closed_before_launch(self, request: Request, *, live: bool) -> bool:
        # Intake, draft and claim must first rule out a lost draft or bind.
        # Never bypass a deferred withdrawal by dropping it during harvest.
        if (
            request.preclaim
            or request.state is S.LAUNCHED
            or request.acknowledged
            or live
        ):
            return False
        try:
            line = self._task_of(request)
        except BobCommandError as exc:
            return exc.error_code == "task_closed"
        if self.cancels is not None and self.cancels.undecided(request, line):
            return False
        return line.lane in CLOSED_LANES

    # ------------------------------------------------------------------ #
    # Canceled tasks and beads (see :mod:`bob_sase.cancel`)
    # ------------------------------------------------------------------ #

    def _awaits_cancel(self, request: Request) -> bool:
        """Whether the task's cancel is still being settled or carried out.

        An agent that runs while the cancel waits is shown as it is.
        """
        if self.cancels is None or request.is_terminal:
            return False
        if request.state is S.LAUNCHED or request.acknowledged:
            return self.cancels.finishing(request)
        return self.cancels.waits(request)

    def _canceled_in_sase(self, request: Request, bead: BeadRecord | None) -> bool:
        """Whether a person canceled the bead, which leaves nothing to map."""
        return (
            self.cancels is not None
            and bead is not None
            and bead.is_closed
            and bead.resolution == CANCELED_RESOLUTION
            and self.cancels.follow(request)
        )

    def _cancel_explains(self, request: Request) -> bool:
        """Whether the work ended because of a cancel, so it did not fail.

        The bead can still read open here: the cancel may be waiting to settle,
        or it may be newer than the bead that this pass read. When sase cannot
        say, :class:`SaseApiError` leaves the request to the next tick.
        """
        if self.cancels is None or request.is_terminal:
            return False
        return self.cancels.waits(request) or self.cancels.follow(request)

    def _moved_before_launch(
        self, request: Request, *, live: bool
    ) -> AgentRequest | None:
        if (
            request.preclaim
            or request.state is S.LAUNCHED
            or request.acknowledged
            or live
        ):
            return None
        try:
            line = self._task_of(request)
        except BobCommandError:
            return None
        if owner_of(line).owned:
            return None
        return line

    def _drop_canceled(self, request: Request) -> None:
        """Retire a stopped launch without renewing its last sighting."""
        if not self._write_note(
            request, "dropped", BEAD_CANCELED, dropping=True, progress=""
        ):
            return
        # The sponsor is already closed. Record that before gate follow-through
        # can see a dropped request, just as for a successful card Drop.
        self.ledger.annotate(
            request.request_id, expect=S.LAUNCHED, bead_settled="closed"
        )
        self.ledger.transition(
            request.request_id, expect=S.LAUNCHED, to=S.DROPPED, reason=BEAD_CANCELED
        )
        self.counts["harvested"] += 1

    def _before_claim(self, request: Request) -> None:
        """Recover lost drafts on closed or moved tasks even with intake off."""
        try:
            line = self.bob.request_for_task(request.anchor)
        except BobCommandError as exc:
            if exc.error_code != "task_closed":
                return
            line = None
        if line and self.cancels is not None:
            self.cancels.check(request, line)
        moved = line is not None and not owner_of(line).owned
        if line and not moved and line.lane not in CLOSED_LANES:
            return
        found = preclaim.recover(self.ledger, self.bob, self.beads, request, line)
        if found.linked:
            line = found.linked
            if self.cancels is not None:
                self.cancels.check(request, line)
            moved = not owner_of(line).owned
            if not moved and line.lane not in CLOSED_LANES:
                return
            request = preclaim.record_claim(self.ledger, request)
            if moved:
                self._drop_moved(request, line)
            else:
                self._drop_closed(request)
            return
        reason = moved_reason(owner_of(line)) if line and moved else TASK_CLOSED
        found.withdraw(self.ledger, request, reason)
        self.counts["withdrawn"] += 1
        self.counts["dropped" if moved else "closed_tasks"] += 1

    def _drop_closed(self, request: Request) -> None:
        if request.grant_state in GRANT_JOURNAL and request.grant_state not in (
            "revoked",
            "retired",
        ):
            if not self._withdraw_grant(request):
                return
            request = self._fresh(request)
        if request.gate_request_id:
            try:
                self.gates.cancel(request.gate_request_id, reason=TASK_CLOSED)
            except SaseApiError:
                self.counts["deferred"] += 1
        if request.state not in TERMINAL_FROM:
            self.ledger.transition(
                request.request_id,
                expect=request.state,
                to=S.DROPPED,
                reason=TASK_CLOSED,
            )
            request = self._fresh(request)
        if request.has_note:
            self._write_note(request, "dropped", TASK_CLOSED, dropping=True)
        self.counts["closed_tasks"] += 1

    def _drop_moved(self, request: Request, line: AgentRequest) -> None:
        reason = moved_reason(owner_of(line))
        if request.grant_state in GRANT_JOURNAL and request.grant_state not in (
            "revoked",
            "retired",
        ):
            if not self._withdraw_grant(request):
                return
            request = self._fresh(request)
        if request.gate_request_id:
            try:
                self.gates.cancel(request.gate_request_id, reason=reason)
            except SaseApiError:
                self.counts["deferred"] += 1
        if request.state not in TERMINAL_FROM:
            self.ledger.transition(
                request.request_id,
                expect=request.state,
                to=S.DROPPED,
                reason=reason,
            )
            request = self._fresh(request)
        if request.has_note:
            self._write_note(request, "dropped", reason, dropping=True)
        self.counts["dropped"] += 1

    def _duplicate_beads(self, request: Request) -> bool:
        try:
            found = self.beads.draft(
                request.destination.key, request.external_ref, None
            )
        except SaseApiError:
            return False
        open_ids = [bead.id for bead in found.matches if not bead.is_closed]
        return len(open_ids) > 1

    def _privacy_leak(self, request: Request, bead: object) -> bool:
        description = str(getattr(bead, "description", "") or "")
        fields = getattr(bead, "fields", None) or {}
        # Never the stored recipe: `[[…]]` is ordinary macro syntax there.
        prose = [str(fields.get(name) or "") for name in PROSE_FIELDS]
        if any(leaks_links(text) for text in (description, *prose)):
            return True
        if not request.gate_request_id:
            return False
        try:
            body = "\n".join(self.gates.presentation(request.gate_request_id))
        except SaseApiError:
            return False
        return leaks_links(body)

    def _write_note(
        self,
        request: Request,
        state: str,
        reason: str | None,
        *,
        dropping: bool = False,
        facts: Mapping[str, str | None] | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        progress: str | None = None,
        report_artifact: str | None = None,
        completion: HostCompletionRecord | None = None,
        unique_ids: Sequence[str] | None = None,
        publish_gate: bool = True,
        resume: str | None = None,
    ) -> bool:
        if request.bead_id is None or not request.has_note:
            return True
        payload = {
            key: value for key, value in (facts or {}).items() if value is not None
        }
        run = self._linked_runs.get(request.request_id)
        if run is not None:
            linked = bead_note_facts(
                self.beads,
                request.destination.key,
                run,
                ended=_ledger_state(state) in TERMINAL_FROM,
                supports_closed_elsewhere=self._for_bead_support.closed_elsewhere,
            )
            if merged_facts(request.note_facts, linked) != request.note_facts:
                payload.update(linked)
        returning = any(
            value is not None for value in (outcome, summary, verify, evidence)
        )
        gate_id = self._resolved_gate_id(
            request,
            state,
            completion=completion,
            unique_ids=unique_ids,
            publish=publish_gate,
        )
        extra_changed = (
            (progress is not None and (progress or None) != request.note_progress)
            or (
                report_artifact is not None
                and (report_artifact or None) != request.report_artifact
            )
            or (
                gate_id is not None
                and (gate_id or None) != (request.note_gate_id or None)
            )
        )
        annotations: dict[str, object] = {
            "note_state": state,
            "note_reason": reason,
        }
        if progress is not None:
            annotations["note_progress"] = progress or None
        if report_artifact is not None:
            annotations["report_artifact"] = report_artifact or None
        if gate_id is not None:
            annotations["note_gate_id"] = gate_id or None
        elif state != "needs_you":
            annotations["note_gate_id"] = None
        if (
            (state, reason) == (request.note_state, request.note_reason)
            and not returning
            and not extra_changed
        ):
            if not payload:
                return True
            if not self._facts_due(request, payload):
                # The ledger still learns on every tick that the agent was seen.
                self.ledger.annotate(
                    request.request_id, expect=request.state, **annotations
                )
                return True
        if self._logged_meanwhile(request):
            return False
        kwargs: dict[str, object] = {
            "agent": request.bead_id,
            "request": request.request_id,
            "state": state,
            "reason": reason,
        }
        kwargs.update(payload)
        prepared = self._enriched_evidence(request, evidence)
        kwargs.update(
            {
                "outcome": outcome,
                "summary": summary,
                "verify": verify,
                "evidence": prepared.enriched,
            }
        )
        shared: Shared | None = None
        if self._shares_contributions and _ledger_state(state) in _TAKES_CONTRIBUTIONS:
            # A failed owner returns nothing. Its card gets them in the later write.
            more = True
            if state != "failed":
                # No trouble may hold up a return: the later write is another try.
                with suppress(BobSaseError):
                    shared, more = self._contributions(request)
            annotations["contributions_open"] = int(more)
            if shared is not None:
                kwargs["contributions"] = shared.payload
                annotations["contributions_digest"] = shared.digest
        if progress is not None:
            kwargs["progress"] = progress
        if report_artifact is not None:
            kwargs["report_artifact"] = report_artifact
        if gate_id is not None:
            kwargs["gate_id"] = gate_id
        if resume is not None:
            kwargs["resume"] = resume
        try:
            try:
                result = self.bob.dispatch_update(**kwargs)  # type: ignore[arg-type]
            except BobCommandError as exc:
                if shared is None or exc.error_code != CONTRIBUTIONS_INVALID:
                    raise
                # The return must reach the card whatever bob thinks of the rest.
                del kwargs["contributions"]
                annotations["contributions_open"] = 0
                annotations["contributions_digest"] = None
                result = self.bob.dispatch_update(**kwargs)  # type: ignore[arg-type]
        except TypeError:
            if resume is not None:
                self.counts["deferred"] += 1
                return False
            result = self.bob.dispatch_update(
                agent=request.bead_id,
                request=request.request_id,
                state=state,
                reason=reason,
            )
            payload = {}
        except BobCommandError as exc:
            if prepared.was_enriched and is_evidence_invalid(exc):
                mark_downgraded()
                kwargs["evidence"] = prepared.plain
                try:
                    result = self.bob.dispatch_update(**kwargs)  # type: ignore[arg-type]
                except BobCommandError as retry_exc:
                    return self._write_note_error(request, retry_exc)
            else:
                return self._write_note_error(request, exc)
        if result.raw.get("stale_run") is True:
            self.counts["deferred"] += 1
            return False
        if not dropping and _reports_closed_lane(result):
            self._trip(TRIP_SETTLEMENT)
            return False
        if payload:
            # A resumed note no longer says how the failed run ended.
            known = request.note_facts if resume is None else None
            annotations["note_facts"] = merged_facts(known, payload)
            if "observed_at" in payload:
                annotations["note_observed_at"] = payload["observed_at"]
        self.ledger.annotate(
            request.request_id,
            expect=request.state,
            **annotations,
        )
        self.counts["notes"] += 1
        return True

    # ------------------------------------------------------------------ #
    # Contributions
    # ------------------------------------------------------------------ #

    def _contributions(
        self, request: Request, *, wait: bool = False
    ) -> tuple[Shared | None, bool]:
        """What the other agents did so far, and whether more can come.

        The first is ``None`` when nobody else worked on the bead, and with ``wait``
        while one of them still does.
        """
        assert request.bead_id is not None
        project = request.destination.key
        followers = self.beads.followers(project, request.bead_id)
        more = any(each.may_go_on for each in followers)
        if not followers or (more and wait):
            return None, more
        shared = share(
            request.bead_id,
            followers,
            resolve=partial(self._resolve_refs, project),
            final_reports=self._final_reports(request),
        )
        return shared, more

    def _resolve_refs(
        self, project: str, refs: Sequence[str]
    ) -> Mapping[str, Any] | None:
        """The host's answer about ``refs``, within this pass's budget for links."""
        if self.sase is None or not self.config.evidence_links.enabled:
            return None
        budget = self._enrichment_budget or EnrichmentBudget()
        if budget.exhausted or downgraded():
            return None
        start = time.monotonic()
        try:
            answer = self.sase.resolve_evidence(
                project, refs, timeout=budget.timeout_for(DEFAULT_CALL_TIMEOUT_SECONDS)
            )
        except Exception:
            return None
        finally:
            budget.spend(time.monotonic() - start)
        if answer is None or answer.get("project", project) != project:
            return None
        return answer

    def _final_reports(self, request: Request) -> Iterator[str]:
        """References to what the swarm delivered, which tell where its reports went."""
        bead = self.beads.bead(request.destination.key, request.bead_id or "")
        if bead is not None and bead.return_record is not None:
            yield from bead.return_record.evidence
        if request.mode == "research" and request.lead_agent is not None:
            # A return can cite the report by its ID, which names no folder.
            for report in self._research().lookup_report(request.lead_agent):
                yield report.label

    def _share_late_contributions(self) -> None:
        """Write contributions once more when the last agent of a swarm has ended.

        Each write is a vault commit, so there is none while somebody still works, and
        none when the card says the same already.
        """
        if not self._shares_contributions:
            return
        for request in self.ledger.requests():
            if not self._waits_for_contributions(request):
                continue
            if self._time_is_up():
                return
            with self._others_may_write():
                pass
            if self._time_is_up():
                return
            request = self._fresh(request)
            if not self._waits_for_contributions(request):
                continue
            try:
                self._share_late(request)
            except NotWriterError:
                self._notify_not_writer()
                raise
            except (BobSaseError, LedgerError):
                self.counts["deferred"] += 1
                self._keep_awake("contributions")

    def _waits_for_contributions(self, request: Request) -> bool:
        return (
            request.contributions_open
            and request.state in _TAKES_CONTRIBUTIONS
            and request.has_note
            and request.note_state != "dropped"
            and request.bead_id not in self._logged
        )

    def _share_late(self, request: Request) -> None:
        assert request.bead_id is not None
        expired = self.ledger.now() - request.state_since >= CONTRIBUTIONS_WAIT
        try:
            shared, more = self._contributions(request, wait=not expired)
        except BobSaseError:
            if not expired:
                raise
            shared, more = None, False
        if more and not expired:
            self._keep_awake("contributions")
            return
        digest = request.contributions_digest
        if shared is not None and shared.says_more_than(digest):
            if self._logged_meanwhile(request):
                return
            try:
                result = self.bob.record_contributions(
                    agent=request.bead_id,
                    request=request.request_id,
                    contributions=shared.payload,
                )
            except BobCommandError as exc:
                if exc.error_code == "not_writer":
                    raise NotWriterError(exc.message, hint=exc.hint) from exc
                if exc.error_code not in (CONTRIBUTIONS_INVALID, "agent_note_missing"):
                    raise
                # Another try would end the same way.
            else:
                if result.raw.get("stale_run") is not True:
                    digest = shared.digest
                    self.counts["notes"] += 1
        self.ledger.annotate(
            request.request_id,
            expect=request.state,
            contributions_digest=digest,
            contributions_open=0,
        )

    def _logged_meanwhile(self, request: Request) -> bool:
        """Whether a person logged the run after this pass read the notes.

        A late answer must not change what its log entry says. Bob logs no run that is
        at work, so the frequent writes about those need no look.
        """
        if request.bead_id is None or request.note_state in _NEVER_LOGGED:
            return False
        try:
            return self.bob.show_agent(request.bead_id).is_logged
        except BobSaseError:
            return False  # The write will say what is wrong.

    def _facts_due(self, request: Request, payload: Mapping[str, str]) -> bool:
        """Whether these run facts are worth a vault commit on this tick.

        News is. A mere sighting waits until the last one written is
        ``dispatch.heartbeat_seconds`` old, because each write is a commit.
        """
        if merged_facts(request.note_facts, payload) != request.note_facts:
            return True
        last = request.note_observed_at
        if last is None:
            return True
        age = (self.ledger.now() - last).total_seconds()
        return not 0 <= age < self.config.dispatch.heartbeat_seconds

    def _enriched_evidence(
        self, request: Request, evidence: object | None
    ) -> PreparedEvidence:
        """The evidence payload with host-resolved links, failing open to plain.

        Resolution runs before ``dispatch_update`` (never inside it, whose
        ``TypeError`` retry would drop the return fields) and only for the
        run's own project key. Research-mode's exact-string evidence check in
        ``map_research_note`` already ran on the raw strings upstream.
        """
        if evidence is None or self.sase is None:
            return PreparedEvidence(evidence, evidence, False)
        if not self.config.evidence_links.enabled:
            return PreparedEvidence(evidence, evidence, False)
        return prepare_evidence(
            evidence,
            project_key=request.destination.key,
            resolver=self.sase,
            timeout=DEFAULT_CALL_TIMEOUT_SECONDS,
            budget=self._enrichment_budget,
        )

    def _write_note_error(self, request: Request, exc: BobCommandError) -> bool:
        if exc.error_code == "not_writer":
            raise NotWriterError(exc.message, hint=exc.hint) from exc
        if exc.error_code == "wrong_machine":
            self.counts["deferred"] += 1
            return False
        if exc.error_code == "agent_note_missing":
            self.ledger.annotate(
                request.request_id,
                expect=request.state,
                note_state=None,
                note_reason=None,
            )
            return True
        self.counts["deferred"] += 1
        return False

    def _refresh_bound_agents(self) -> None:
        with self._others_may_write():
            # This writes agent notes that no request in the ledger tracks.
            self._refresh_binds()

    def _refresh_binds(self) -> None:
        try:
            notes = self._agent_notes()
        except BobSaseError:
            return
        names = _bound_agents(notes)
        if not names:
            return
        report = refresh(
            names,
            bob=self.bob,
            sase=self.sase,
            agents=self.agents,
            evidence_enabled=self.config.evidence_links.enabled,
        )
        self.counts["refreshed"] += report.count("updated")
        if not report.ok:
            self._keep_awake("trouble")

    def _check_late_links(self) -> None:
        """Pick up links added after dispatch. No trouble here reaches the tick."""
        if self.directory is None:
            return
        if self.deadline is not None and self.deadline.remaining < CHECK_SECONDS:
            if due_check(self.ledger, self.config) is not None:
                self._defer_the_rest()
            return
        try:
            found = run_late_check(
                ledger=self.ledger,
                bob=self.bob,
                directory=self.directory,
                config=self.config,
                beads=self.beads,
                image_uploader=self.image_uploader,
                others_may_write=self._others_may_write,
                within=self.deadline,
            )
        except LedgerBusyError:
            raise
        except Exception:
            found = {"late_failed": 1}
        self.counts.update(found)
        if due_check(self.ledger, self.config) is not None:
            self._time_is_up()  # counts it, if that is why the pass is not done

    def _notify_stale_refusals(self) -> None:
        cutoff = self.ledger.now() - REFUSAL_HOLD
        for obs in self.ledger.observations(S.REFUSED):
            if obs.state_since > cutoff:
                continue
            self._notify(
                f"refusal_held:{obs.id}",
                "A dispatch refusal has held more than a day",
                "Clear the ⚠️ AGENT row or remove the tag.",
            )

    def _notify_not_writer(self) -> None:
        if not self.config.dispatch.enabled:
            return
        self._notify(
            "not_writer",
            "Bob refuses this host's dispatch writes",
            "Intake is on, but this host is not in bob's agents.machines, or "
            "agents.writer (the default machine) is unset.",
        )

    def _notify_trip(self) -> None:
        trip = self.ledger.active_trip()
        if trip is None:
            return
        if not self.ledger.claim_notification(f"trip:{trip.id}"):
            return
        self.notifier.notify(
            key=f"trip:{trip.id}",
            title="Dispatch tripped",
            notes=(trip.reason,),
            icon="🚨",
        )
        self.counts["notified"] += 1

    def _notify(
        self, key: str, title: str, detail: str, *, request_id: str | None = None
    ) -> None:
        if not self.ledger.claim_notification(key, request_id=request_id):
            return
        self.notifier.notify(key=key, title=title, notes=(detail,))
        self.counts["notified"] += 1

    def _trip(self, reason: str) -> None:
        if self.ledger.active_trip() is None:
            self.ledger.trip(reason)
            self.counts["tripped"] += 1
            self._tripped = True

    def _fresh(self, request: Request) -> Request:
        found = self.ledger.request(request.request_id)
        assert found is not None
        return found


TERMINAL_FROM: Final = frozenset(
    {S.REVIEW, S.REVIEW_THIN, S.DECLINED, S.FAILED, S.DROPPED}
)


def _stopped_cancellation(
    request: Request,
    lookup: AgentLookup,
    bead: BeadRecord | None,
    completion: HostCompletionRecord | None,
) -> bool:
    """A canceled sponsor can fill a session gap only after the worker stops."""
    if (
        request.state is not S.LAUNCHED
        or bead is None
        or not bead.is_closed
        or bead.resolution != CANCELED_RESOLUTION
        or bead.task_type != BOB_TASK_TYPE
        or bead.id != request.bead_id
        or bead.external_ref != request.external_ref
    ):
        return False
    if (
        lookup.unavailable
        or lookup.live_count != 0
        or (lookup.agent is not None and lookup.agent.is_live)
        or lookup.waiting
    ):
        return False
    return completion is None or (
        completion.verdict in ("", "unknown")
        and not completion.outcome
        and not _reports_plan_handoff(completion)
        and not completion.pending_gate_id
        and not completion.pending_gate_kind
        and not completion.pending_notification_id
    )


def read_issue_tree(beads: Beads, project: str) -> Sequence[Mapping[str, Any]] | None:
    read_tree = getattr(beads, "issue_tree", None)
    if not callable(read_tree):
        return None
    try:
        rows = read_tree(project)
    except SaseApiError:
        return None
    return rows if _valid_issue_tree(rows) else None


def _valid_issue_tree(rows: object) -> bool:
    """Require the structural facts needed to distinguish tales and epics."""
    # A complete project listing includes at least the sponsor.
    if not isinstance(rows, Sequence) or not rows:
        return False
    return all(
        isinstance(row, Mapping)
        and all(
            isinstance(row.get(key), str) and row[key].strip()
            for key in ("id", "issue_type", "status")
        )
        and "parent_id" in row
        and (row["parent_id"] is None or isinstance(row["parent_id"], str))
        for row in rows
    )


def child_plan(
    rows: Sequence[Mapping[str, Any]], bead_id: str
) -> Mapping[str, Any] | None:
    children = (
        row
        for row in rows
        if row["parent_id"] == bead_id
        and _canonical_issue_type(row["issue_type"]) == "plan"
    )
    return max(children, key=lambda row: _issue_id_order(row["id"]), default=None)


def _canonical_issue_type(value: object) -> str:
    text = str(value or "").casefold().replace("-", "_")
    return text.rsplit(".", 1)[-1].rsplit("::", 1)[-1]


def _issue_id_order(issue_id: str) -> tuple[tuple[int | str, ...], str]:
    """Order parented plan IDs numerically so `.10` follows `.9`."""
    parts: list[int | str] = []
    for part in issue_id.split("."):
        parts.append(int(part) if part.isdigit() else part.casefold())
    return tuple(parts), issue_id


def _epic_progress(
    epic: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> tuple[str, list[Mapping[str, Any]]]:
    phases = [
        row
        for row in rows
        if row.get("parent_id") == epic.get("id")
        and _canonical_issue_type(row.get("issue_type")) == "phase"
    ]
    done = sum(
        1
        for row in phases
        if str(row.get("status", "")).casefold() == "closed"
        and str(row.get("resolution") or "done").casefold() == "done"
    )
    return f"Epic · {done}/{len(phases)}", phases


def _all_phases_done(progress: str, phases: Sequence[Mapping[str, Any]]) -> bool:
    return bool(phases) and progress == f"Epic · {len(phases)}/{len(phases)}"


def _is_closed_row(row: Mapping[str, Any]) -> bool:
    return str(row.get("status", "")).casefold() == "closed"


def _land_agent(epic: Mapping[str, Any]) -> str:
    return f"{epic['id']}.land"


def _shows_epic(request: Request) -> bool:
    """Whether the note's progress is a child epic's, and not a task swarm's."""
    return (request.note_progress or "").startswith("Epic")


def _decode_plan_questions(raw: str | None) -> dict[str, str]:
    """Retained per-worker needs_you evidence (v9), keyed by child worker ID."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(key, str) and key.strip() and isinstance(value, str):
            out[key.strip()] = value
    return out


def _encode_plan_questions(mapping: Mapping[str, str]) -> str | None:
    """Encode retained questions, or None when empty (no retained question)."""
    cleaned = {k: v for k, v in mapping.items() if k}
    if not cleaned:
        return None
    return json.dumps(
        {k: cleaned[k] for k in sorted(cleaned)}, sort_keys=True, separators=(",", ":")
    )


def _proven_plan_question(
    request: Request, lookup: AgentLookup, completion: HostCompletionRecord | None
) -> bool:
    """Whether a kindless needs_you is proven by pending_question.json.

    Checks member identity and generation before consulting the marker, keeps
    the plan fallback when uncertain, and lets an explicit kind or a different
    current turn win.
    """
    if completion is None or completion.verdict != "needs_you":
        return False
    kind = completion.pending_gate_kind
    if kind is not None and str(kind).strip() != "":
        return False
    agent = lookup.agent
    if agent is None or agent.is_done:
        return False
    if not agent_matches_generation(request, agent):
        return False
    if not agent.has_pending_question:
        return False
    if agent.artifacts_dir is None:
        return False
    latest = completion.latest_turn
    if not latest:
        return False
    worker_name = _worker_agent_for(request)
    if latest not in (agent.name, worker_name):
        return False
    launched = completion.launched_at
    if not launched:
        return False
    dir_name = agent.artifacts_dir.name
    if launched == dir_name:
        return True
    try:
        if _rfc3339(launched) is not None and _rfc3339(launched) == _rfc3339(dir_name):
            return True
    except Exception:
        pass
    return False


def _is_unproven(request: Request) -> bool:
    return (
        request.state is S.LAUNCHING
        and request.launch_submitted_at is not None
        and not request.acknowledged
    )


def _is_launch_hold(reason: str | None) -> bool:
    """Whether a held note only says that a launch was unproven or refused."""
    return reason == UNPROVEN or is_refusal_note(reason)


@dataclass(frozen=True)
class _LaunchCheck:
    """One launch's facts, read again after its proc may have ended."""

    request: Request
    lookup: AgentLookup
    bead: BeadRecord | None
    proven: bool
    #: Every read worked. Without it, a missing worker says nothing.
    certain: bool


def _never_started(checked: _LaunchCheck) -> bool:
    """The bead is still this generation's unused run, and no agent took it up.

    An agent that carries the worker's name but another bead, and has ended, is an
    older one.
    """
    request, agent = checked.request, checked.lookup.agent
    if checked.bead is None or not preclaim.unused(request, checked.bead):
        return False
    if agent is None:
        return True
    return (
        request.mode != "research"
        and not agent.is_live
        and not agent_matches_generation(request, agent)
    )


def _grant_proof(lookup: AgentLookup, bead: object) -> bool:
    """Independent proof for this bead: in-progress, live, or a finished worker.

    A closed task by itself is not proof.
    """
    in_progress = bool(getattr(bead, "in_progress", False))
    agent = lookup.agent
    live = bool(agent is not None and agent.is_live)
    done = bool(agent is not None and agent.is_done)
    return in_progress or live or done


def _is_preparing(reservation: Mapping[str, object]) -> bool:
    """Whether the journal says no submit was attempted for this reservation.

    An older host records no phase, so its reservations never qualify.
    """
    return (
        reservation.get("state") == "reserved"
        and reservation.get("submit_phase") == "preparing"
    )


def _preparing_keys(snapshot: Mapping[str, object]) -> set[tuple[str, str]]:
    """``(project, request_id)`` of each reservation that is still preparing."""
    rows = snapshot.get("reservations")
    if not isinstance(rows, list):
        return set()
    return {
        (str(row.get("project", "")), str(row.get("request_id", "")))
        for row in rows
        if isinstance(row, Mapping) and _is_preparing(row)
    }


def _parse_reserved_at(value: object) -> int | None:
    """Return a durable reservation time as positive unix seconds, or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float | str):
        try:
            num = float(value)
        except ValueError:
            return None
        if not math.isfinite(num):
            return None
        parsed = int(num)
        return parsed if parsed > 0 else None
    return None


def _reservation_age_seconds(
    reservation: Mapping[str, object], now_unix: int
) -> int | None:
    """Return seconds since the durable reservation time, or None when invalid."""
    reserved_at = _parse_reserved_at(reservation.get("reserved_at"))
    if now_unix <= 0 or reserved_at is None:
        return None
    return now_unix - reserved_at


def _admission_proc_status(
    admission: Any | None,
    project: str,
    bead_id: str,
    proc_id: str,
) -> str:
    """Return the host-reconciled proc status, defaulting to ``unavailable``.

    Missing methods on an older host, invalid input, unreadable stores, and
    unexpected values all stay on the safe uncertainty path.
    """
    if admission is None:
        return "unavailable"
    lookup = getattr(admission, "launch_proc_status", None)
    if not callable(lookup):
        return "unavailable"
    try:
        result = lookup(project, bead_id, proc_id)
    except Exception:
        return "unavailable"
    if result in ("active", "finished", "missing", "unavailable"):
        return str(result)
    return "unavailable"


@dataclass(frozen=True)
class _ReturnWrite:
    outcome: str | None = None
    summary: str | None = None
    verify: str | None = None
    evidence: object | None = None


def _return_write(recorded: BeadReturnFacts | None, *, write: bool) -> _ReturnWrite:
    """Outcome/summary/verify/evidence when a bead return is written."""
    if not write or recorded is None:
        return _ReturnWrite()
    return _ReturnWrite(
        outcome=recorded.outcome,
        summary=recorded.summary or None,
        verify=recorded.verify or None,
        evidence=recorded.evidence_payload(),
    )


def _require_refusal(exc: BobCommandError) -> None:
    """Re-raise ``exc`` unless bob read the vault and refused the locator.

    A mistake in bob's list of wait labels stops every answer about a task, so it says
    nothing about this one.
    """
    if exc.error_code in (None, WAIT_LABELS_INVALID) or exc.returncode != 2:
        raise exc


def _has_correctable_failed_return(bead: BeadRecord | None) -> bool:
    if bead is None or bead.return_record is None:
        return False
    return bead.finished or bead.return_record.outcome == "declined"


def _ledger_state(note_state: str) -> LedgerState | None:
    try:
        return LedgerState(note_state)
    except ValueError:
        return None


def _reports_closed_lane(result: UpdateResult) -> bool:
    lane = result.raw.get("lane")
    return isinstance(lane, str) and lane in CLOSED_LANES


def _live_facts(
    meta: Mapping[str, object], *, host: str, now: str
) -> dict[str, str | None]:
    return {
        "observed_at": now,
        "host": _text(meta.get("hostname")) or _text(meta.get("host")) or host,
        "launched_at": _text(meta.get("started_at")) or _text(meta.get("launched_at")),
        "model": _text(meta.get("model")),
    }


def _correction_due(ledger: Ledger, request: Request) -> bool:
    """Whether a Failed card is recent enough to become a Review after all."""
    if (
        request.state is not S.FAILED
        or not (request.reason in CORRECTABLE_REASONS or failed_on_a_member(request))
        or request.note_state == "dropped"
    ):
        return False
    age = ledger.now() - request.state_since
    if age < timedelta(0) or age > timedelta(days=7):
        return False
    current = ledger.current_request(request.anchor)
    return current is not None and current.request_id == request.request_id


def _is_new_run(request: Request, name: str, agent: NamedAgentRecord) -> bool:
    """Whether ``agent``, found as ``name``, is not the run that failed.

    An intake launch records no run of its first worker. A restart of that agent session
    is then told by its start, which is after the end of the failed run.
    """
    assert agent.artifacts_dir is not None
    run = agent.artifacts_dir.name
    if request.worker_run is not None:
        return run != request.worker_run
    first = _worker_agent_for(request)
    if not any(_same_agent_session(first, found) for found in (name, agent.name)):
        return True
    started = _rfc3339(run) or _rfc3339(
        read_agent_meta(agent.artifacts_dir).get("started_at")
    )
    if started is None:
        return False
    facts = json.loads(request.note_facts or "{}")
    ended = _rfc3339(facts.get("ended_at"))
    failed_at = request.state_since if ended is None else datetime.fromisoformat(ended)
    return datetime.fromisoformat(started) >= failed_at


def _is_uniquely_live(lookup: AgentLookup) -> bool:
    return lookup.agent is not None and lookup.agent.is_live and lookup.live_count <= 1


def _is_held_by_another(request: Request, bead: BeadRecord) -> bool:
    """Whether the bead belongs to another agent session than the card's worker."""
    holder, worker = (bead.assignee or "").strip(), _worker_agent_for(request)
    return bool(holder) and not (
        _same_agent_session(holder, worker) or same_agent_owner(holder, worker)
    )


def _was_taken_over(
    request: Request, bead: BeadRecord, completion: HostCompletionRecord | None
) -> bool:
    """Whether another agent has the bead of a launched worker without a verdict."""
    return (
        request.state is S.LAUNCHED
        and request.single_worker
        and (completion is None or completion.verdict in ("", "unknown"))
        and _is_held_by_another(request, bead)
    )


def _has_returner(request: Request, bead: BeadRecord | None) -> bool:
    """Whether another agent's return may decide for a worker that cannot be found."""
    if _return_agent_name(bead, exclude=_worker_agent_for(request)) is None:
        return False
    assert bead is not None
    return request.state is S.FAILED or _was_taken_over(request, bead, None)


def _may_move_on(ledger: Ledger, request: Request) -> bool:
    """Whether the work of another agent can still move this ended card."""
    if is_coderless(request):
        return is_current(ledger, request)
    return may_resume(ledger, request)


def _is_worked_on(request: Request, bead: BeadRecord | None) -> bool:
    """Whether somebody works on the bead of an ended card, or has returned it."""
    if bead is None:
        return False
    return bead.in_progress or (
        is_coderless(request) and bead.finished and _return_agent_name(bead) is not None
    )


def _has_left_swarm(request: Request, swarm: TaskSwarmRecord) -> bool:
    """Whether an agent from outside the task swarm has the work of its owner."""
    return (
        request.first_worker is not None
        and not swarm.unreadable
        and not is_owned_by(swarm, _worker_agent_for(request))
    )


def _started_later(request: Request, completion: HostCompletionRecord) -> bool:
    """Whether that run began after the failed one that the note tells of."""
    failed, started = _failed_start(request), _instant(completion.launched_at)
    return failed is not None and started is not None and started > failed


def _failed_start(request: Request) -> datetime | None:
    """When the failed run that the note tells of began."""
    return _instant(json.loads(request.note_facts or "{}").get("launched_at"))


def _without_start(note_facts: str | None) -> str | None:
    facts = json.loads(note_facts or "{}")
    facts.pop("launched_at", None)
    return json.dumps(facts, sort_keys=True) if facts else None


def _failure_key(
    request: Request, name: str | None = None, started: datetime | None = None
) -> str:
    """What a failure alert is deduped by, for an epic's agent with its name and start.

    :meth:`Harvest._notify_failed_card` adds its own part for a task swarm's member.
    """
    key = f"launch_failed:{request.request_id}"
    if request.first_worker is not None:
        key = f"{key}:{request.worker_run}"
    if name is not None:
        key = f"{key}:{name}:{'unknown' if started is None else started.isoformat()}"
    return key


def _new_worker_decides(
    request: Request,
    worker_name: str,
    completion: HostCompletionRecord | None,
    bead: BeadRecord,
) -> bool:
    """Whether the run that took over says how the work stands, and not a child epic.

    It does while it works, and once it has returned the work itself. Until then an epic
    that it started is followed like any other.
    """
    if request.first_worker is None or completion is None:
        return False
    if completion.verdict in {"running", "needs_you"}:
        return True
    recorded = bead.return_record
    return (
        completion.verdict == "settled"
        and recorded is not None
        and _same_agent_session(recorded.recorded_by or "", worker_name)
    )


def _worker_agent_for(request: Request) -> str:
    """The named SASE agent harvest should look up for this generation.

    A swarm's worker is its bead owner. ``worker_agent`` can predate it: the
    first member to claim is often a researcher.
    """
    if request.mode == "research" and request.bead_id is not None:
        return research_owner_name(request, None)
    return request.swarm_owner or request.worker_agent or request.bead_id or ""


def _worker_names(request: Request, bead: BeadRecord | None = None) -> tuple[str, ...]:
    """Every name that agent could have: a swarm's owner may still be a guess."""
    if request.mode == "research" and request.bead_id is not None:
        return research_owner_names(request, bead)
    return (_worker_agent_for(request),)


def _reports_plan_handoff(completion: HostCompletionRecord) -> bool:
    """Whether the current direct observation can have published a child plan."""
    if (
        completion.verdict in {"needs_you", "failed", "finalizer_failed"}
        or completion.waiting
        or completion.outcome
        in {"gate_answered", "plan_committed", "monitored", "followup_failed"}
    ):
        return True
    latest = (completion.latest_turn or "").casefold()
    return latest.endswith(("--monitor", "--mon", ".monitor", ".mon"))


def _is_plan_approval_gate(kind: str | None) -> bool:
    """Recognize host gate kinds that represent a plan approval prompt."""
    return kind is None or kind.strip().casefold() in {
        "plan",
        "epic_plan",
        "plan_approval",
        "epic_approval",
    }


def _plan_failure_reason(completion: HostCompletionRecord) -> str:
    """Translate a settled gate/monitor failure to its stable Agent Note reason."""
    if completion.verdict == "finalizer_failed":
        return "finalizer failed"
    outcome = (completion.outcome or "").casefold()
    if outcome in {"plan_rejected", "rejected"}:
        return "plan rejected"
    if outcome in {"cancelled", "canceled", "stopped"}:
        return "plan cancelled"
    if outcome in {"timeout", "timed_out"}:
        return "plan timed out"
    if outcome == "followup_failed":
        return "followup failed"
    return "run failed"


@dataclass(frozen=True)
class _NewWorker:
    """A run that goes on with a request, under the name that found it."""

    name: str
    run: str
    lookup: AgentLookup


@dataclass(frozen=True)
class _EpicRun:
    """What the host says of a phase's agent or of the land agent of a child epic."""

    name: str
    completion: HostCompletionRecord | None
    #: Whether its phase has begun. Only then does a running agent count.
    active: bool = True

    @property
    def _verdict(self) -> str | None:
        return None if self.completion is None else self.completion.verdict

    @property
    def started(self) -> datetime | None:
        return (
            None if self.completion is None else _instant(self.completion.launched_at)
        )

    @property
    def works(self) -> bool:
        return self._verdict == "needs_you" or (
            self.active and self._verdict == "running"
        )

    @property
    def waits(self) -> bool:
        return (
            self.completion is not None
            and self._verdict == "unknown"
            and self.completion.waiting
        )

    @property
    def settled(self) -> bool:
        return self._verdict == "settled"

    @property
    def failed(self) -> bool:
        return self._verdict in {"failed", "finalizer_failed"}


@dataclass(frozen=True)
class _EpicWork:
    """What a card says whose epic goes on, and for whom bob resumes it."""

    state: str
    completion: HostCompletionRecord
    resumed_by: str | None = None


@dataclass(frozen=True)
class _CreditedRun:
    """The agent whose host completion decides the card for a bead."""

    completion: HostCompletionRecord | None
    lookup: AgentLookup
    bead: BeadRecord | None
    inconclusive: bool = False


def _same_agent_session(name: str, other: str) -> bool:
    """True when two agent names belong to the same agent session."""
    left = name.strip()
    right = other.strip()
    if not left or not right:
        return False
    return left == right or left.partition("--")[0] == right.partition("--")[0]


def _return_agent_name(bead: BeadRecord | None, *, exclude: str = "") -> str | None:
    """Who recorded the bead's return during a SASE run, if another agent did."""
    if bead is None or bead.return_record is None:
        return None
    recorded = bead.return_record
    if not recorded.run or not recorded.recorded_by:
        return None
    name = recorded.recorded_by.strip()
    if not name or (exclude and _same_agent_session(name, exclude)):
        return None
    return name


def _is_research_lead(owner_name: str) -> bool:
    """Whether a research bead's owner is its swarm's ``.final`` lead."""
    return owner_name.strip().endswith(".final")


def _is_planned_research(request: Request, bead: BeadRecord | None) -> bool:
    """Whether a research request uses the plan path instead of the report path.

    True whenever the swarm had a planner — from its block, its recorded owner,
    or its bead's assignee — even after another agent without a ``.plan`` name
    finishes the bead. Older swarms owned by ``.final`` keep the research path.
    """
    owner = research_owner_name(request, bead)
    if is_research_planner(owner) or is_research_planner(request.first_worker or ""):
        return True
    if _is_research_lead(owner) or (
        request.lead_agent is not None and _is_research_lead(request.lead_agent)
    ):
        return False
    return bool(
        request.planner_owned
        or (request.lead_agent is not None and is_research_planner(request.lead_agent))
        or (
            request.worker_agent is not None
            and is_research_planner(request.worker_agent)
        )
    )


def agent_matches_bead(bead_id: str | None, agent: NamedAgentRecord | None) -> bool:
    """True when ``agent``'s own run metadata names ``bead_id``."""
    if not bead_id or agent is None or agent.artifacts_dir is None:
        return False
    return read_agent_meta(agent.artifacts_dir).get("bead_id") == bead_id


def agent_matches_generation(
    request: Request,
    agent: NamedAgentRecord | None,
    *,
    require_bead: bool = False,
) -> bool:
    """True when ``agent`` is this generation, not a later reuse of its name."""
    if require_bead:
        return agent_matches_bead(request.bead_id, agent)
    if request.worker_run is None:
        return True
    if agent is None or agent.artifacts_dir is None:
        return False
    if agent.artifacts_dir.name == request.worker_run:
        return True
    return agent_matches_bead(request.bead_id, agent)


def _verified_skill_linker_report(
    clan: ResearchClanRecord | None,
    reports: Sequence[ResearchReportFacts],
    publisher_name: str,
) -> ResearchReportFacts | None:
    """The publisher's canonical explicit report, if one is registered."""
    candidates: list[ResearchReportFacts] = []
    if clan is not None and clan.canonical_report is not None:
        candidates.append(clan.canonical_report)
    for item in reports:
        if all(existing.ref != item.ref for existing in candidates):
            candidates.append(item)
    for report in reversed(candidates):
        if not agent_owns_report(report.agent_name, publisher_name):
            continue
        if not is_explicit_artifact_ref(report.ref):
            continue
        if not is_canonical_research_label(report.label):
            continue
        return report
    return None


def _awaits_research(
    owner: str,
    lead_name: str,
    lookup: AgentLookup,
    completion: HostCompletionRecord | None,
) -> bool | None:
    """Whether a swarm's planner has not started because the research is not done.

    True when no planner exists yet, or its first turn is parked on the lead.
    False once anything shows the planner took over: a verdict, an outcome, a
    gate, a finished or later turn, or a wait on something else. ``None`` when
    the reads disagree: ``unknown`` or ``waiting`` does not say what the planner
    waits for, so only its own wait marker can.
    """
    agent = lookup.agent
    if completion is None and agent is None:
        return not lookup.pending_gate
    if completion is not None:
        names = {owner} if agent is None else {owner, agent.name}
        if (
            completion.verdict not in ("", "unknown")
            or completion.outcome is not None
            or (completion.latest_turn and completion.latest_turn not in names)
        ):
            return False
    if agent is None:
        return None
    if agent.is_done or lookup.pending_gate or agent.has_pending_gate:
        return False
    if agent.artifacts_dir is not None and agent.has_wait_marker:
        waits = _waited_agents(agent.artifacts_dir / WAITING_FILE)
        return None if waits is None else lead_name in waits
    return None if completion is not None and completion.waiting else False


def _waited_agents(marker: Path) -> frozenset[str] | None:
    """The agent names a ``waiting.json`` parks on, or ``None`` if unreadable."""
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, Mapping):
        return None
    names = {name for name in _items(data.get("waiting_for")) if isinstance(name, str)}
    for record in _items(data.get("wait_for_artifacts")):
        if isinstance(record, Mapping):
            names.update(
                name
                for name in (record.get("name"), record.get("turn_name"))
                if isinstance(name, str)
            )
    return frozenset(names)


def _items(value: object) -> Sequence[object]:
    return value if isinstance(value, list) else ()


def _research_facts(
    clan: ResearchClanRecord | None,
    publisher: HostCompletionRecord | None,
    agent: NamedAgentRecord | None,
    *,
    active: bool,
    host: str,
    now: str,
) -> dict[str, str | None]:
    lead = None if clan is None else clan.lead
    if active:
        meta = (
            read_agent_meta(agent.artifacts_dir)
            if agent is not None and agent.artifacts_dir
            else {}
        )
        facts = _live_facts(meta, host=host, now=now)
        launched = _rfc3339(lead.launched_at) if lead is not None else None
        if launched is None and clan is not None:
            for member in clan.researchers.values():
                launched = _rfc3339(member.launched_at)
                if launched is not None:
                    break
        facts.update(
            host=(lead.host if lead is not None else None)
            or (publisher.host if publisher is not None else None)
            or facts.get("host"),
            launched_at=launched or _rfc3339(facts.get("launched_at")),
            model=(lead.model if lead is not None else None)
            or (publisher.model if publisher is not None else None)
            or facts.get("model"),
        )
        return facts
    source: HostCompletionRecord | None = None
    if publisher is not None and publisher.verdict in (
        "settled",
        "failed",
        "finalizer_failed",
    ):
        source = publisher
    elif lead is not None and lead.verdict in ("failed", "finalizer_failed"):
        source = lead
    elif clan is not None:
        source = next(
            (
                member
                for member in clan.researchers.values()
                if member.verdict in ("failed", "finalizer_failed")
            ),
            lead,
        )
    facts = _completion_facts(source, agent, host=host, now=now)
    if lead is not None:
        facts["host"] = facts.get("host") or lead.host
        facts["model"] = facts.get("model") or lead.model
        facts["launched_at"] = _rfc3339(lead.launched_at) or facts.get("launched_at")
    return facts


def _completion_facts(
    completion: HostCompletionRecord | None,
    agent: NamedAgentRecord | None,
    *,
    host: str,
    now: str,
    include_terminal: bool = True,
) -> dict[str, str | None]:
    meta = (
        read_agent_meta(agent.artifacts_dir)
        if agent is not None and agent.artifacts_dir
        else {}
    )
    facts = _live_facts(meta, host=host, now=now)
    if completion is None:
        return facts
    facts.update(
        host=completion.host or facts.get("host"),
        launched_at=_rfc3339(completion.launched_at)
        or _rfc3339(facts.get("launched_at")),
        model=completion.model or facts.get("model"),
    )
    if include_terminal:
        ended = (
            datetime.fromtimestamp(float(completion.ended_at), UTC).isoformat()
            if completion.ended_at is not None
            else None
        )
        facts.update(
            ended_at=ended,
            host_outcome=_normalized_host_outcome(completion),
            host_commits=(str(len(completion.commits)) if completion.commits else None),
            host_artifacts=(
                str(len(completion.artifacts)) if completion.artifacts else None
            ),
        )
    return facts


def _normalized_host_outcome(completion: HostCompletionRecord) -> str | None:
    """Map SASE host completion verdicts/outcomes to ``completed|failed|unknown``."""
    raw = (completion.outcome or "").strip().casefold()
    if completion.verdict in {"failed", "finalizer_failed"} or raw in {
        "failed",
        "killed",
        "timeout",
        "lost",
        "plan_rejected",
        "rejected",
        "error",
    }:
        return "failed"
    if raw in {"completed", "unknown"}:
        return raw
    if completion.verdict == "settled":
        return "completed"
    if raw or completion.ended_at is not None:
        return "unknown"
    return None


def _rfc3339(value: object) -> str | None:
    """Return *value* as RFC3339, converting a 14-digit artifact timestamp.

    sase names artifact directories in New York time, so that form is read as
    ``America/New_York`` and returned in UTC. It has no offset, so a time in the
    hour that repeats when daylight time ends is read as the first of the two.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if len(text) == 14 and text.isdigit():
        try:
            stamp = datetime.strptime(text, "%Y%m%d%H%M%S").replace(tzinfo=NEW_YORK)
        except ValueError:
            return None
        return stamp.astimezone(UTC).isoformat()
    # Already RFC3339 (or bob's `YYYY-MM-DD HH:MM TZ`) → normalize when possible.
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d %H:%M %Z"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.isoformat()
    if "T" in text and ("+" in text or text.endswith("Z")):
        return text
    return None


def _instant(value: object) -> datetime | None:
    """That time in UTC, so that two of them compare and print alike."""
    text = _rfc3339(value)
    if text is None:
        return None
    try:
        return datetime.fromisoformat(text).astimezone(UTC)
    except ValueError:
        return None


def _end_facts(
    agent: NamedAgentRecord,
    end: object,
    *,
    host: str,
    now: str,
) -> dict[str, str | None]:
    meta = read_agent_meta(agent.artifacts_dir) if agent.artifacts_dir else {}
    facts = _live_facts(meta, host=host, now=now)
    outcome = getattr(end, "outcome", None)
    failed = bool(getattr(end, "failed", False))
    if failed:
        host_outcome = "failed"
    elif outcome:
        host_outcome = "completed"
    else:
        host_outcome = "unknown"
    commits = getattr(end, "commits", 0) or 0
    facts.update(
        ended_at=_rfc3339(getattr(end, "finished_at", None)),
        host_outcome=host_outcome,
        host_commits=str(commits) if commits else None,
        host_artifacts=_artifact_count(agent.artifacts_dir),
    )
    return facts


def _artifact_count(artifacts_dir: Path | None) -> str | None:
    if artifacts_dir is None or not artifacts_dir.is_dir():
        return None
    count = sum(
        1
        for path in artifacts_dir.iterdir()
        if path.name and not path.name.startswith(".")
    )
    return str(count) if count else None


def _artifact_names(artifacts_dir: Path | None) -> str | None:
    if artifacts_dir is None or not artifacts_dir.is_dir():
        return None
    names = sorted(
        path.name
        for path in artifacts_dir.iterdir()
        if path.name and not path.name.startswith(".")
    )
    return ",".join(names) if names else None


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #


def _bound_agents(notes: Iterable[AgentNote]) -> list[str]:
    """The agents a person or a macro bound to a task, which no request tracks."""
    return [
        note.agent or note.stem
        for note in notes
        if note.origin and note.origin != "dispatch" and note.is_active
    ]


def _logged_stems(notes: Iterable[AgentNote]) -> frozenset[str]:
    return frozenset(note.stem for note in notes if note.is_logged)


def _is_interrupted_attach(request: Request) -> bool:
    """Whether the request still belongs to the worker that claims it by hand."""
    return (
        request.claim_source != "intake"
        and request.state not in (S.LAUNCHED, S.FAILED)
        and not is_coderless(request)
    )


def agents_to_follow(
    ledger: Ledger, beads: Beads, notes: Sequence[AgentNote] = ()
) -> tuple[set[str], set[str], set[str]]:
    """The agents, research clans and task swarms that harvest is about to look up.

    A run reads them from sase's index together (:class:`~bob_sase.sase_api.RunReads`).
    It is only a forecast: a name missing here costs one more read.
    """
    names = set(_bound_agents(notes))
    clans: set[str] = set()
    swarms: set[str] = set()
    logged = _logged_stems(notes)
    for request in ledger.requests():
        bead_id = request.bead_id
        if bead_id is None or bead_id in logged or request.note_state == "dropped":
            continue
        ended = request.is_terminal and not _correction_due(ledger, request)
        if ended and not _may_move_on(ledger, request):
            continue
        if _is_interrupted_attach(request):
            continue
        project = request.destination.key
        try:
            bead = beads.bead(project, bead_id)
        except SaseApiError:
            bead = None
        if ended and not _is_worked_on(request, bead):
            continue
        names.update(_worker_names(request))
        if request.swarm is not None:
            swarms.add(bead_id)
        if bead is not None and bead.in_progress and bead.assignee:
            replaceable = request.state is S.LAUNCHED and request.single_worker
            if ended or request.state is S.FAILED or replaceable:
                names.add(bead.assignee)
        if request.mode == "research":
            names.update(research_owner_names(request, bead))
            clans.update(research_clan_names(request, bead))
        worker = "" if is_coderless(request) else _worker_agent_for(request)
        returner = _return_agent_name(bead, exclude=worker)
        if returner is not None:
            names.add(returner)
        names.update(child_plan_agents(read_issue_tree(beads, project), bead_id))
    return names, clans, swarms


def child_plan_agents(
    rows: Sequence[Mapping[str, Any]] | None, bead_id: str
) -> set[str]:
    """The land agent and the open phases of the epic that a bead's plan became."""
    epic = None if rows is None else child_plan(rows, bead_id)
    if rows is None or epic is None:
        return set()
    _progress, phases = _epic_progress(epic, rows)
    return {_land_agent(epic)} | {
        str(row["id"]) for row in phases if not _is_closed_row(row)
    }


def run_harvest(
    *,
    ledger: Ledger,
    bob: HarvestBob,
    config: BobSaseConfig,
    beads: Beads,
    gates: Gates,
    agents: Agents,
    notifier: Notifier,
    host_completion: HostCompletionLookup | None = None,
    research_clan: ResearchClanLookup | None = None,
    task_swarms: TaskSwarmLookup | None = None,
    support: EnforcementSupport | None = None,
    research_support: ResearchSupport | None = None,
    plan_support: PlanSupport | None = None,
    gateway_support: GatewaySupport | None = None,
    admission: Admission | None = None,
    directory: Directory | None = None,
    launcher: Launcher | None = None,
    sase: SaseClient | None = None,
    image_uploader: object | None = None,
    cancels: CancelDesk | None = None,
    reads: RunReads | None = None,
    deadline: Deadline | None = None,
) -> Mapping[str, int]:
    """One harvest pass; raises :class:`NotWriterError` on bob's writer pin.

    ``sase`` is the host resolver for evidence links; without one (tests),
    evidence writes stay today's plain strings. ``image_uploader`` replaces the bead's
    own attachment store. ``reads`` is what the run has read so far, when its clients
    share one. ``deadline`` is when the tick has to be done: what is left then waits for
    the next one.
    """
    return Harvest(
        ledger=ledger,
        bob=bob,
        config=config,
        beads=beads,
        gates=gates,
        agents=agents,
        notifier=notifier,
        host_completion=host_completion,
        research_clan=research_clan,
        task_swarms=task_swarms,
        support=support,
        research_support=research_support,
        plan_support=plan_support,
        gateway_support=gateway_support,
        admission=admission,
        directory=directory,
        launcher=launcher,
        sase=sase,
        image_uploader=image_uploader,
        cancels=cancels,
        reads=reads,
        deadline=deadline,
    ).run()


def record_last_tick(
    ledger: Ledger, payload: Mapping[str, object], *, key: str = LAST_TICK_KEY
) -> None:
    """Store the tick's counts-only summary in ``meta`` (no schema bump)."""
    ledger.set_meta(key, json.dumps(dict(payload), sort_keys=True))


def load_last_tick(
    ledger: Ledger, *, key: str = LAST_TICK_KEY
) -> dict[str, object] | None:
    raw = ledger.get_meta(key)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


@dataclass(frozen=True)
class DispatchStatus:
    """Aggregate ``sase bob dispatch status`` facts, counts only."""

    intake: str
    trip_reason: str | None
    trip_at: str | None
    budget_day: str
    budget_used: int
    counts: Mapping[str, int]
    last_tick: Mapping[str, object] | None
    #: The last check for links added after dispatch.
    late_links: LateCheck | None = None
    #: What keeping the beads' task texts current has done.
    live_updates: LiveStatus = field(default_factory=LiveStatus)
    #: The last pass of the short lane, as ``last_tick``. ``None`` where it never ran.
    last_lane: Mapping[str, object] | None = None
    #: How fast tags became launches.
    start_times: StartTimes = field(default_factory=StartTimes)
    #: The tags whose tasks wait for another one, by the state of the most urgent wait,
    #: and as ``stopping`` those that wait for a logged run of their own task.
    waits: Mapping[str, int] = field(default_factory=dict)
    #: The agents and machines of those logged runs.
    stopping: tuple[tuple[str, str | None], ...] = ()
    #: The tags that nothing holds any more, and that have no machine yet.
    picking: int = 0
    #: The logged runs that cannot be settled, because nobody finds their beads. Only
    #: the doctor names them.
    lost_runs: tuple[str, ...] = ()
    #: The canceled and logged runs that have been stopping for too long. Only the
    #: doctor names them, too.
    slow_stops: tuple[Stop, ...] = ()
    #: Since when the machine rests, and when it last looked. ``None`` while it is busy.
    rest: RestMark | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "schema_version": 2,
            "command": "dispatch.status",
            "ok": True,
            "intake": self.intake,
            "trip": (
                None
                if self.trip_reason is None
                else {"reason": self.trip_reason, "tripped_at": self.trip_at}
            ),
            "budget": {
                "day": self.budget_day,
                "used": self.budget_used,
            },
            "counts": dict(self.counts),
            "last_tick": dict(self.last_tick) if self.last_tick else None,
            "rest": self.rest.to_json() if self.rest else None,
            "late_links": self.late_links.to_json() if self.late_links else None,
            "live_updates": self.live_updates.to_json(),
            "last_lane": dict(self.last_lane) if self.last_lane else None,
            "start_times": self.start_times.to_json(),
            "waits": {
                "total": sum(self.waits.values()),
                "by_state": dict(self.waits),
                "stopping": [
                    {"agent": agent, "machine": machine}
                    for agent, machine in self.stopping
                ],
            },
            "picking": self.picking,
            "lost_runs": len(self.lost_runs),
        }


def dispatch_status(
    config: BobSaseConfig,
    *,
    env: Mapping[str, str] | None = None,
    clock: Clock | None = None,
) -> DispatchStatus:
    """Read-only dispatch snapshot: it never creates, migrates, or writes the ledger."""
    from bob_sase.ledger import ledger_path
    from bob_sase.ledger.store import snapshot_ledger
    from bob_sase.logged_runs import load_lost_runs
    from bob_sase.rest import load_rest

    with snapshot_ledger(ledger_path(env), clock=clock) as ledger:
        if ledger is None:
            day = new_york_day((clock or _utc_now)())
            return DispatchStatus(
                intake=_intake_mode(config, tripped=False),
                trip_reason=None,
                trip_at=None,
                budget_day=day.isoformat(),
                budget_used=0,
                counts={},
                last_tick=None,
            )
        trip = ledger.active_trip()
        day = new_york_day(ledger.now())
        anchored = ledger.observations(S.ANCHORED)
        return DispatchStatus(
            intake=_intake_mode(config, tripped=trip is not None),
            trip_reason=trip.reason if trip else None,
            trip_at=iso(trip.tripped_at) if trip else None,
            budget_day=day.isoformat(),
            budget_used=ledger.budget_used(day),
            counts=ledger.counts_by_state(),
            last_tick=load_last_tick(ledger),
            late_links=load_late_check(ledger),
            live_updates=load_live_status(ledger),
            last_lane=load_last_tick(ledger, key=LAST_LANE_KEY),
            start_times=load_start_times(ledger),
            waits=Counter(
                obs.wait_state for obs in anchored if obs.wait_state is not None
            ),
            stopping=tuple(run for obs in anchored if (run := obs.stopping_run)),
            picking=sum(obs.reason == PICKS for obs in anchored),
            lost_runs=load_lost_runs(ledger),
            slow_stops=slow_stops(ledger),
            rest=load_rest(ledger),
        )


def pause_dispatch(
    env: Mapping[str, str] | None = None, *, reason: str = PAUSED
) -> str:
    """Set the intake trip. Harvest keeps running."""
    with open_ledger(env, wait_seconds=LOCK_BACK_SECONDS) as ledger:
        trip = ledger.trip(reason)
        return trip.reason


def resume_dispatch(reason: str, env: Mapping[str, str] | None = None) -> str | None:
    """Clear the active trip. ``reason`` is stored for the audit trail."""
    text = reason.strip()
    if not text:
        raise ValueError("resume needs a reason")
    with open_ledger(env, wait_seconds=LOCK_BACK_SECONDS) as ledger:
        ledger.set_meta(RESUME_REASON_KEY, text)
        trip = ledger.clear_trip()
        return trip.reason if trip else None


def _intake_mode(config: BobSaseConfig, *, tripped: bool) -> str:
    if tripped:
        return "tripped"
    return "on" if config.dispatch.enabled else "off"


def _utc_now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "HARVEST_COUNT_KEYS",
    "LAST_LANE_KEY",
    "LAST_TICK_KEY",
    "LOCK_BACK_SECONDS",
    "PAUSED",
    "RESUME_REASON_KEY",
    "UNPROVEN",
    "WAITING_REASON",
    "DispatchStatus",
    "Harvest",
    "HarvestBob",
    "agents_to_follow",
    "dispatch_status",
    "load_last_tick",
    "pause_dispatch",
    "record_last_tick",
    "resume_dispatch",
    "run_harvest",
]
