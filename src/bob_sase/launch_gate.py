"""The gate-authority path for dispatch requests.

This is the dispatch tick's fourth stage (:mod:`bob_sase.tick`). With ``gate``
authority it runs on every tick, whatever the intake switch says, and handles
human Launch/Drop answers. The ledger selects this path or approved launch;
the two paths never launch the same request:

1. **Stage.** Each ``claimed`` request gets one ``custom`` gate whose request
   ID is ``bob-launch-<bead>`` (so creating it again is a no-op), titled
   ``Launch <bead>?``, whose body shows the bead ID and
   ``→ <project> 🔒|🌐 · <size>``. Its options are **Launch** and **Drop**,
   and it has no timeout. When one tick finds more than
   ``dispatch.batch_gate_over`` new claims, they share one batch gate
   (``Launch <n> agent requests?``) instead. The ledger records the gate
   *before* it is created (``gated``), so a crash leaves a missing gate the
   next tick creates; the agent note moves to ``needs_you`` (reason
   ``launch``).
2. **Launch** (the gate's command, :func:`gate_command`). It runs in whichever
   process answers the gate, exits 0 on every path, and prints one JSON
   ``{"status": "ok|refused|busy|partial|failed", "detail": …}``. Under the
   ledger lock it compare-and-sets ``gated -> launching`` (a second answer is
   a no-op), then re-checks every request at execution: its generation and
   bead, its route and destination, store visibility and exposure,
   that the task is still open, and that this host is bob's writer (a
   no-op ``anchor`` replay). Drift holds it with the specific reason and nothing
   launches. A task that reads canceled stays approved until
   :mod:`bob_sase.cancel` has settled whether it is. Otherwise it calls
   ``submit_task_launch_for_project`` and records the proc as the
   acknowledgement. At most
   ``dispatch.tick_launch_cap`` start at once; the rest stay approved
   (``launching``) and the next ticks start them after the same re-check. An
   exception after the launch was handed to sase leaves it unacknowledged;
   harvest resolves it and nothing ever relaunches blindly.
3. **Drop.** The bead closes (``canceled``, "dropped from the launch gate"),
   the request and its note become ``dropped``, and the task line is never
   touched again.
4. **Revoke.** A claimed request held ``dispatch.held_revoke_hours``, or with
   ``dispatch.max_failed_launches`` failed launches, loses bridge authority:
   its gate is cancelled, it becomes ``revoked``, its note ``Held · handed to
   triage``, and its bead moves to ``ready`` so TaskTriage raises its normal
   gate. This is the only path that sets ``ready``; the bridge never acts on
   that bead again.

Every effect outside the ledger (a gate, a bead close, a bead hand-off, a note
state) is recorded in the ledger after it happens and retried by the next
tick until it is, so a crash at any point converges.

Nothing here puts vault text in the ledger, the counts, or a command's
output; the gate body carries only the bead ID and destination.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast

from bob_sase import preclaim
from bob_sase.block_reservation import (
    BEAD_CHANGED,
    BEAD_UNAVAILABLE,
    SWARM_CHANGED,
    bead_recipe_matches,
    live_block_matches,
    recheck_mode,
    reservation_drift,
    reserved_swarm,
    swarm_fingerprint,
)
from bob_sase.config import BobSaseConfig
from bob_sase.draft import GONE_CODES, DispatchBob
from bob_sase.errors import BobCommandError, TaskCancelPendingError
from bob_sase.for_bead import lost_attachment
from bob_sase.gateway import (
    GatewaySupport,
    detect_gateway_support,
    resolve_pending_gate_id,
)
from bob_sase.intake import (
    CHANGED,
    Directory,
    NotWriterError,
)
from bob_sase.launch_refusal import is_acknowledged_gate, read_refusal
from bob_sase.ledger import (
    LAUNCH_ROLLBACK_KEY,
    Clock,
    Ledger,
    LedgerBusyError,
    LedgerError,
    LedgerState,
    Request,
    ledger_path,
    open_ledger,
)
from bob_sase.models import (
    CLOSED_LANES,
    AgentList,
    AgentRequest,
    UpdateResult,
    is_moved_reason,
    moved_reason,
    owner_of,
)
from bob_sase.sase_api import (
    ADMISSION_VIA,
    BRIDGE_BY,
    Admission,
    BeadCancels,
    BeadRecord,
    Beads,
    Gates,
    Launcher,
    RunReads,
    SaseApiError,
    find_bead,
    live_updates_on,
)
from bob_sase.task_types import BOB_TASK_TYPE

if TYPE_CHECKING:
    from bob_sase.cancel import CancelDesk
    from bob_sase.scan import ScanItem

S = LedgerState

#: Launch gate request IDs: ``bob-launch-<bead>``, then ``-2``, ``-3`` …
GATE_PREFIX: Final = "bob-launch-"
BATCH_PREFIX: Final = "bob-launch-batch-"
LAUNCH: Final = "launch"
DROP: Final = "drop"
OPTIONS: Final = (LAUNCH, DROP)
GATE_QUERY: Final = "launch OR drop"
COMMAND_PATHS: Final[Mapping[str, str]] = {
    option: f"commands/{option}" for option in OPTIONS
}
GATE_SENDER: Final = "bob-dispatch"
GATE_ICON: Final = "🤖"
LOCK_ICON: Final[Mapping[str, str]] = {"private": "🔒", "public": "🌐"}

#: Agent-note states and reasons this stage writes.
NEEDS_YOU: Final = "needs_you"
QUEUED: Final = "queued"
HELD_NOTE: Final = "held"
DROPPED_NOTE: Final = "dropped"
LAUNCH_REASON: Final = "launch"
TRIAGE_REASON: Final = "handed to triage"
DROP_CLOSE_REASON: Final = "dropped from the launch gate"
#: Hold reasons the launch re-check writes (``task changed`` is task drift).
TASK_CLOSED: Final = "task closed"
#: Retired re-check reasons: nothing here writes them now, but a request held
#: before the upgrade still carries one and must resume.
REVIEW_BACKLOG: Final = "review backlog"
DAILY_CAP: Final = "daily cap"
PAUSED: Final = "dispatch paused"
NOT_WRITER: Final = "not writer"
GATE_CLOSED: Final = "gate closed"
#: Hold reason when the ledger's launch authority names no real path.
AUTHORITY: Final = "launch authority"
#: Re-check holds that clear on their own: they resume without a new tag.
TRANSIENT_HOLDS: Final = frozenset(
    {PAUSED, REVIEW_BACKLOG, DAILY_CAP, AUTHORITY, NOT_WRITER, BEAD_UNAVAILABLE}
)
#: Local grant intent recorded before the journal grant call.
GRANT_INTENT: Final = "intent"
#: Journal grant states a retry may return and the ledger may store.
GRANT_STATES: Final = frozenset({"granted", "admitted", "retired", "revoked"})
#: Exact JSON detail a Launch/Drop replay prints after authority moved.
APPROVED_REFUSED_DETAIL: Final = (
    "launch authority moved to approved launch; nothing changed"
)

#: What :meth:`LaunchDesk.recheck` raises when nothing can be decided yet.
UNDECIDED: Final = (BobCommandError, SaseApiError, TaskCancelPendingError)
#: A request gets at most this many gates; a last one that closes with no
#: effect holds it instead.
MAX_GATES: Final = 3
#: An answered gate whose request is still ``gated`` (its command stayed busy
#: or failed) is replaced after this long.
RESTAGE_GRACE: Final = timedelta(minutes=5)
#: How long a gate command waits for a running tick to release the ledger.
LOCK_WAIT_SECONDS: Final = 90.0

Status = Literal["ok", "refused", "busy", "partial", "failed"]
STATUSES: Final[tuple[Status, ...]] = ("ok", "refused", "busy", "partial", "failed")
#: Every count this stage adds to the tick's (``held`` and ``deferred`` are
#: shared with intake).
GATE_COUNT_KEYS: Final = (
    "gated",
    "restaged",
    "launched",
    "unacked",
    "dropped",
    "revoked",
    "notes",
    "granted",
)


class GateBob(DispatchBob, Protocol):
    """The ``bob`` verbs the launch gate calls."""

    def list_agents(self) -> AgentList: ...
    def dispatch_update(
        self,
        *,
        agent: str,
        request: str,
        state: str,
        reason: str | None = None,
        gate_id: str | None = None,
    ) -> UpdateResult: ...


# --------------------------------------------------------------------------- #
# The gate spec
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class GateMember:
    """What a launch gate shows for one request: bead ID and destination."""

    bead_id: str
    project: str
    visibility: str
    size: str
    requires_cmdsub_gate: bool = False
    sase_block_text: str | None = None
    sase_block_digest: str | None = None
    block_digest: str | None = None
    #: The agents of a swarm that needs a yes for its size, in launch order.
    swarm_agents: tuple[str, ...] = ()

    @property
    def destination(self) -> str:
        lock = LOCK_ICON.get(self.visibility, "")
        where = f"{self.project} {lock}".rstrip()
        return f"→ {where} · {self.size}"

    @classmethod
    def of(cls, request: Request, bead: BeadRecord) -> GateMember:
        assert request.bead_id is not None
        return cls(
            bead_id=request.bead_id,
            project=request.destination.name,
            visibility=request.visibility,
            size=bead.size or request.effective_size,
        )


def gate_id_for(bead_id: str, staged: int = 0) -> str:
    """The request ID of a request's next per-request gate."""
    base = f"{GATE_PREFIX}{bead_id}"
    return base if staged == 0 else f"{base}-{staged + 1}"


def batch_gate_id(bead_ids: Iterable[str]) -> str:
    """One batch gate's request ID, a function of its members."""
    key = "\n".join(sorted(bead_ids)).encode("utf-8")
    return f"{BATCH_PREFIX}{hashlib.sha256(key).hexdigest()[:12]}"


def gate_title(members: Sequence[GateMember]) -> str:
    if len(members) == 1:
        if members[0].swarm_agents:
            count = len(members[0].swarm_agents)
            return f"Launch {count} agents for {members[0].bead_id}?"
        return f"Launch {members[0].bead_id}?"
    return f"Launch {len(members)} agent requests?"


def gate_notes(members: Sequence[GateMember]) -> list[str]:
    notes = []
    for member in members:
        if member.swarm_agents:
            names = ", ".join(member.swarm_agents)
            notes.append(f"{len(member.swarm_agents)} agents: {names}")
        notes.append(f"{member.bead_id} {member.destination}")
    return notes


def swarm_agent_names(item: ScanItem) -> tuple[str, ...]:
    """Each agent of ``item``'s swarm as a gate lists it, with the owner marked."""
    if item.swarm is None:
        return ()
    owner = item.swarm.owner_name
    return tuple(
        f"{agent.name} (owner)" if agent.name == owner else agent.name
        for agent in item.swarm.agents
    )


def command_body(option: str, gate_id: str) -> str:
    """The Python a gate option's command runs: :func:`gate_command`."""
    return (
        "from bob_sase.launch_gate import gate_command\n"
        f"raise SystemExit(gate_command({option!r}, {gate_id!r}))\n"
    )


RESULT_SCHEMA: Final[Mapping[str, Any]] = {
    "type": "object",
    "required": ["status", "detail"],
    "properties": {
        "status": {"enum": list(STATUSES)},
        "detail": {"type": "string"},
    },
    "additionalProperties": False,
}
_OPTION_COPY: Final[Mapping[str, tuple[str, str]]] = {
    LAUNCH: ("Launch", "🚀"),
    DROP: ("Drop", "✕"),
}


def gate_spec(
    gate_id: str,
    members: Sequence[GateMember],
    *,
    command_script: Callable[[str], str],
) -> dict[str, Any]:
    """The schema-v3 ``custom`` gate request for one launch gate."""
    if not members:
        raise ValueError("a launch gate needs at least one request")
    options = [
        {
            "id": option,
            "label": _OPTION_COPY[option][0],
            "icon": _OPTION_COPY[option][1],
            "feedback": "disabled",
            "command": {"argv": [COMMAND_PATHS[option]]},
            "result_schema": dict(RESULT_SCHEMA),
        }
        for option in OPTIONS
    ]
    resources = [
        {
            "path": COMMAND_PATHS[option],
            "role": "command",
            "content": command_script(command_body(option, gate_id)),
        }
        for option in OPTIONS
    ]
    cmdsub_members = [member for member in members if member.requires_cmdsub_gate]
    if cmdsub_members and len(members) != 1:
        raise ValueError("command-substitution gates must be individual")
    if len(members) != 1 and any(member.swarm_agents for member in members):
        raise ValueError("swarm-size gates must be individual")
    payload: dict[str, Any] = {
        "source": "bob_dispatch",
        "beads": [member.bead_id for member in members],
    }
    presentation: dict[str, Any] = {
        "sender": GATE_SENDER,
        "icon": GATE_ICON,
        "title": gate_title(members),
        "notes": gate_notes(members),
        "tags": ["bob", "dispatch"],
    }
    if members[0].swarm_agents:
        payload["swarm_agents"] = len(members[0].swarm_agents)
    if cmdsub_members:
        member = cmdsub_members[0]
        if (
            member.sase_block_text is None
            or member.sase_block_digest is None
            or member.block_digest is None
        ):
            raise ValueError("command-substitution gate requires exact block facts")
        presentation["title"] = f"Confirm $(...) launch {member.bead_id}?"
        presentation["notes"] = [
            *gate_notes(members),
            "This SASE block contains $(...) shell command substitution and "
            "requires manual review.",
            f"sase_block_digest: {member.sase_block_digest}",
            f"block_digest: {member.block_digest}",
        ]
        fence = "`" * max(
            3,
            max(
                (len(run) for run in re.findall(r"`+", member.sase_block_text)),
                default=0,
            )
            + 1,
        )
        line_ending = "" if member.sase_block_text.endswith("\n") else "\n"
        preview = (
            f"sase_block_digest: {member.sase_block_digest}\n"
            f"block_digest: {member.block_digest}\n\n"
            f"{fence}\n{member.sase_block_text}{line_ending}"
            f"{fence}\n"
        )
        presentation["preview"] = "preview/sase_block.md"
        resources.append(
            {
                "path": "preview/sase_block.md",
                "role": "preview",
                "content": preview,
            }
        )
        payload.update(
            {
                "requires_cmdsub_gate": True,
                "sase_block_digest": member.sase_block_digest,
                "block_digest": member.block_digest,
            }
        )
    return {
        "schema_version": 3,
        "kind": "custom",
        "request_id": gate_id,
        "producer": {"agent": GATE_SENDER},
        "payload": payload,
        "presentation": presentation,
        "query": GATE_QUERY,
        "primary_branch": [LAUNCH],
        "options": options,
        "resources": resources,
        "auto": False,
    }


# --------------------------------------------------------------------------- #
# What one gate answer did
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class GateOutcome:
    """A gate command's one JSON line: a status and bead-ID-only detail."""

    status: Status
    detail: str

    def to_json(self) -> dict[str, str]:
        return {"status": self.status, "detail": self.detail}


def _ids(requests: Iterable[Request]) -> str:
    return ", ".join(str(r.bead_id) for r in requests)


# --------------------------------------------------------------------------- #
# The desk: the stage and the gate commands over one locked ledger
# --------------------------------------------------------------------------- #

LaunchResult = Literal["launched", "unacked", "held", "deferred"]


class LaunchDesk:
    """Gates, launches, drops, and revokes over one ledger (lock held)."""

    def __init__(
        self,
        *,
        ledger: Ledger,
        bob: GateBob,
        directory: Directory,
        config: BobSaseConfig,
        beads: Beads,
        gates: Gates,
        launcher: Launcher,
        admission: Admission | None = None,
        skip_grants: bool = False,
        gateway_support: GatewaySupport | None = None,
        analyzer: Any | None = None,
        cancels: CancelDesk | None = None,
        reads: RunReads | None = None,
    ) -> None:
        self.ledger = ledger
        self.bob = bob
        self.directory = directory
        self.config = config
        self.beads = beads
        self.gates = gates
        self.launcher = launcher
        self.admission = admission
        self.skip_grants = skip_grants
        self.gateway_support = gateway_support
        self.analyzer = analyzer
        self.cancels = cancels
        self.reads = reads
        self.counts: Counter[str] = Counter()
        self._note_states: dict[str, str] | None = None

    # ------------------------------------------------------------------ #
    # The tick stage
    # ------------------------------------------------------------------ #

    def _intake_requests(self, *states: LedgerState) -> Iterable[Request]:
        """Attached workers own their notes and beads, even across a crash.

        A request whose task may be canceled stays as it is until that is settled.
        """
        return (
            request
            for request in self.ledger.requests(*states)
            if request.claim_source == "intake"
            and not (self.cancels is not None and self.cancels.waits(request))
        )

    def run_stage(self) -> Counter[str]:
        """One tick's pass; raises :class:`NotWriterError` on bob's pin."""
        from bob_sase.enforcement import detect_mode_capabilities

        self._mode_capabilities = detect_mode_capabilities(
            plan_enabled=self.config.enforcement.enabled and self.config.modes.plan,
            research_enabled=(
                self.config.enforcement.enabled and self.config.modes.research
            ),
        )
        self._load_note_states()
        if self._note_states is None:
            self.counts["deferred"] += 1
        self._recover_grant_backed()
        self._revoke_due()
        authority = self.ledger.launch_authority()
        if authority == "approved":
            if self._note_states is None:
                self.counts["deferred"] += 1
            else:
                self._recover_revoked_grants()
                self._resume_cmdsub_holds()
                self._stage_cmdsub_gates()
                self._repair_gated()
                self._launch_approved()
                if (
                    self.admission is not None
                    and not self.skip_grants
                    and self.ledger.get_meta(LAUNCH_ROLLBACK_KEY) != "active"
                ):
                    self._grant_claimed()
        elif self.ledger.launch_decisions_enabled():
            if self._note_states is None:
                self.counts["deferred"] += 1
            else:
                self._launch_approved()
                self._resume_cmdsub_holds()
                self._resume_grantable_holds()
                self._stage_new()
                self._repair_gated()
        self._cleanup_gates()
        self._follow_through(self._intake_requests(S.DROPPED, S.REVOKED))
        self._sync_notes(self._intake_requests())
        return self.counts

    def _revoke_due(self) -> None:
        dispatch = self.config.dispatch
        overdue = timedelta(hours=dispatch.held_revoke_hours)
        now = self.ledger.now()
        for request in self._intake_requests(S.GATED, S.HELD):
            if request.awaits_claim:
                continue
            held_long = (
                request.state is S.HELD
                and request.held_since is not None
                and now - request.held_since >= overdue
            )
            if request.grant_backed:
                if held_long:
                    self._revoke_grant_hold(request)
                continue
            if is_acknowledged_gate(request) and read_refusal(
                self.admission, request, request.launch_proc_id
            ):
                continue  # harvest drops it, or revokes it after another proof check
            if held_long or request.failure_count >= dispatch.max_failed_launches:
                self._record_revocation(request)

    def _record_revocation(self, request: Request) -> None:
        # A missing bead cannot be handed to triage.
        reason = (
            BEAD_UNAVAILABLE if request.reason == BEAD_UNAVAILABLE else TRIAGE_REASON
        )
        self.ledger.transition(
            request.request_id, expect=request.state, to=S.REVOKED, reason=reason
        )
        self.counts["revoked"] += 1

    def _recover_grant_backed(self) -> None:
        """Persist matching journal grants before eligibility, timeout, or close."""
        if self.admission is None:
            return
        pending = [
            request
            for request in self._intake_requests()
            if request.grant_backed and not request.is_terminal
        ]
        if not pending:
            return
        snapshot = read_admission_status(self.admission)
        grants, _reservations, issue = journal_rows(snapshot)
        if issue:
            if self.reads is not None:
                self.reads.keep_awake("no_journal")
            return
        for request in pending:
            self._apply_owned_grant(request, grants)

    def _apply_owned_grant(
        self, request: Request, grants: Sequence[Mapping[str, Any]]
    ) -> Request | None:
        """Persist a matching owned grant. ``None`` means this request defers."""
        lookup = lookup_owned_grant(request, grants)
        if lookup.conflict:
            self.counts["deferred"] += 1
            return None
        if lookup.row is None:
            return request
        if lookup.row.get("state") not in GRANT_STATES:
            self.counts["deferred"] += 1
            return None
        was_intent = request.grant_state == GRANT_INTENT
        try:
            updated = persist_owned_grant(self.ledger, request, lookup.row)
        except (TypeError, LedgerError):
            self.counts["deferred"] += 1
            return None
        if was_intent and updated.grant_state in ("granted", "admitted"):
            self.counts["granted"] += 1
        return updated

    def _revoke_grant_hold(self, request: Request) -> None:
        """Revoke the journal grant, then record ``revoked`` for triage.

        A reservation that won the race refuses revoke: keep checking proof
        and never hand a possibly running worker to triage. A retired grant can
        no longer be revoked, and a refused launch may be about to be dropped, so
        harvest decides both.
        """
        if request.grant_state == "retired" or self._launch_refused(request):
            return
        if request.grant_state in GRANT_STATES and request.grant_state != "revoked":
            if self.admission is None or request.bead_id is None:
                self.counts["deferred"] += 1
                return
            try:
                payload = self.admission.revoke(
                    request.destination.key, request.request_id
                )
            except SaseApiError:
                self.counts["deferred"] += 1
                return
            if payload.get("state") != "revoked":
                self.counts["deferred"] += 1
                return
            self.ledger.annotate(
                request.request_id, expect=request.state, grant_state="revoked"
            )
            request = self._fresh(request)
        self._record_revocation(request)

    def _launch_refused(self, request: Request) -> bool:
        """Whether the request's submitted launch verifiably started no agent."""
        if self.admission is None:
            return False
        try:
            found = self.admission.reservation(
                request.destination.key, request.request_id
            )
        except SaseApiError:
            return False
        if found is None or found.get("bead_id") != request.bead_id:
            return False
        return read_refusal(self.admission, request, found.get("proc_id")) is not None

    def _grant_claimed(self) -> None:
        """Grant eligible claimed generations; never create a gate or submit."""
        self._resume_grantable_holds()
        for request in self._intake_requests(S.CLAIMED):
            if not self._note_dropped(request) and self._grant_eligible(request):
                self._grant_one(request)

    def _resume_grantable_holds(self) -> None:
        """Retry a temporary hold without requiring a new tag."""
        self._resume_transient_holds(cmdsub=False)

    def _resume_cmdsub_holds(self) -> None:
        """Retry a gate-only hold; it then needs an individual gate.

        Runs under both authorities. A resumed request is ``claimed`` again,
        never grant-eligible, so only a fresh individual human gate can launch
        it. Command-substitution requests also re-read the exact block.
        """
        self._resume_transient_holds(cmdsub=True)

    def _resume_transient_holds(self, *, cmdsub: bool) -> None:
        for request in self._intake_requests(S.HELD):
            if request.held_from is not S.CLAIMED:
                continue
            if request.requires_individual_gate != cmdsub:
                continue
            if request.grant_state in GRANT_STATES:
                continue
            if request.reason not in TRANSIENT_HOLDS:
                continue
            try:
                reason = self.recheck(request)
            except UNDECIDED:
                self.counts["deferred"] += 1
                continue
            if reason is None:
                self.ledger.transition(request.request_id, expect=S.HELD, to=S.CLAIMED)

    def _recover_revoked_grants(self) -> None:
        """Return cleared revoked grants through one individual human gate."""
        if self.admission is None:
            return
        candidates = [
            request
            for request in self._intake_requests(S.CLAIMED, S.HELD)
            if (request.state is S.CLAIMED or request.held_from is S.CLAIMED)
            and request.launch_submitted_at is None
            and request.launch_proc_id is None
            and request.launch_acked_at is None
            and not self._note_dropped(request)
        ]
        if not candidates:
            return
        grants, reservations, issue = journal_rows(
            read_admission_status(self.admission)
        )
        if issue:
            self.counts["deferred"] += 1
            return
        for request in candidates:
            lookup = lookup_owned_grant(request, grants)
            if lookup.conflict:
                continue
            grant = lookup.row
            if grant is None or grant.get("state") != "revoked":
                continue
            matching_reservations = [
                row
                for row in reservations
                if row.get("project") == request.destination.key
                and row.get("request_id") == request.request_id
            ]
            if len(matching_reservations) > 1:
                self.counts["deferred"] += 1
                continue
            if matching_reservations:
                reservation = matching_reservations[0]
                if (
                    reservation.get("bead_id") != request.bead_id
                    or reservation.get("state") != "released"
                ):
                    continue
                if read_refusal(self.admission, request, reservation.get("proc_id")):
                    continue  # harvest settles a refused launch; a gate repeats it
            try:
                reason = self.recheck(request)
            except UNDECIDED:
                self.counts["deferred"] += 1
                continue
            if reason is not None:
                if request.grant_state != "revoked":
                    request = self.ledger.annotate(
                        request.request_id,
                        expect=request.state,
                        grant_state="revoked",
                    )
                if request.state is S.HELD:
                    self.ledger.transition(
                        request.request_id,
                        expect=S.HELD,
                        to=S.HELD,
                        reason=reason,
                    )
                else:
                    self.ledger.transition(
                        request.request_id,
                        expect=S.CLAIMED,
                        to=S.HELD,
                        reason=reason,
                    )
                    self.counts["held"] += 1
                continue
            self.ledger.annotate(
                request.request_id,
                expect=request.state,
                gate_only=True,
                grant_state=None,
                granted_at=None,
            )
            if request.state is S.HELD:
                self.ledger.transition(request.request_id, expect=S.HELD, to=S.CLAIMED)

    @staticmethod
    def _grant_eligible(request: Request) -> bool:
        if (
            request.claim_source != "intake"
            or request.state is not S.CLAIMED
            or request.bead_id is None
            or request.requires_individual_gate
        ):
            return False
        if request.launch_submitted_at is not None:
            return False
        if request.gate_state in ("pending", "answered"):
            return False
        return request.grant_state not in GRANT_STATES

    def _grant_one(self, request: Request) -> None:
        assert self.admission is not None
        bead_id = request.bead_id
        assert bead_id is not None
        snapshot = read_admission_status(self.admission)
        if snapshot is None:
            self.counts["deferred"] += 1
            return
        grants, _reservations, issue = journal_rows(snapshot)
        if issue:
            self.counts["deferred"] += 1
            return
        recovered = self._apply_owned_grant(request, grants)
        if recovered is None:
            return
        request = recovered
        if request.grant_state in GRANT_STATES:
            return
        try:
            reason = self.recheck(request)
        except UNDECIDED:
            self.counts["deferred"] += 1
            return
        if reason is not None:
            self._hold(request, reason)
            return
        if request.grant_state != GRANT_INTENT:
            request = self.ledger.annotate(
                request.request_id, expect=S.CLAIMED, grant_state=GRANT_INTENT
            )
        try:
            payload = self.admission.grant(
                project=request.destination.key,
                bead_id=bead_id,
                request_id=request.request_id,
                generation=request.generation,
            )
        except SaseApiError:
            retry = read_admission_status(self.admission)
            if retry is not None:
                grants, _reservations, issue = journal_rows(retry)
                if not issue:
                    recovered = self._apply_owned_grant(self._fresh(request), grants)
                    if recovered is None or recovered.grant_state in GRANT_STATES:
                        return
            self.counts["deferred"] += 1
            return
        if not grant_matches_request(payload, request):
            self.counts["deferred"] += 1
            return
        persist_owned_grant(self.ledger, request, payload)
        self.counts["granted"] += 1

    def _launch_approved(self) -> None:
        """Start approved launches, at most ``tick_launch_cap`` this tick."""
        cap = self.config.dispatch.tick_launch_cap
        started = 0
        for request in self._intake_requests(S.LAUNCHING):
            if started >= cap:
                break
            if self._note_dropped(request):
                continue
            if request.approved and self.launch(request) in ("launched", "unacked"):
                started += 1

    def _stage_new(self) -> None:
        ordinary: list[tuple[Request, GateMember]] = []
        for request in self._intake_requests(S.CLAIMED):
            if request.grant_backed or self._note_dropped(request):
                continue
            member = self._member(request)
            if member is not None:
                if request.requires_individual_gate:
                    self._stage(gate_id_for(member.bead_id), [(request, member)])
                else:
                    ordinary.append((request, member))
        if not ordinary:
            return
        if len(ordinary) > self.config.dispatch.batch_gate_over:
            gate_id = batch_gate_id(member.bead_id for _, member in ordinary)
            self._stage(gate_id, ordinary)
            return
        for request, member in ordinary:
            self._stage(gate_id_for(member.bead_id), [(request, member)])

    def _stage_cmdsub_gates(self) -> None:
        """Give every request requiring individual review its own gate."""
        for request in self._intake_requests(S.CLAIMED):
            if (
                not request.requires_individual_gate
                or request.grant_backed
                or self._note_dropped(request)
            ):
                continue
            member = self._member(request)
            if member is not None:
                self._stage(gate_id_for(member.bead_id), [(request, member)])

    def _stage(
        self, gate_id: str, members: Sequence[tuple[Request, GateMember]]
    ) -> None:
        ids: list[str] = []
        for request, _ in members:
            self.ledger.stage_gate(
                request.request_id, expect=request.state, gate_request_id=gate_id
            )
            ids.append(request.request_id)
            if request.state is S.CLAIMED:
                self.counts["gated"] += 1
            else:
                self.counts["restaged"] += 1
        notification_id = self._create(gate_id, [member for _, member in members])
        if notification_id is None:
            return
        stored = notification_id or None
        for rid in ids:
            found = self.ledger.request(rid)
            if found is None:
                continue
            self.ledger.annotate(rid, expect=found.state, gate_notification_id=stored)

    def _create(self, gate_id: str, members: Sequence[GateMember]) -> str | None:
        try:
            spec = gate_spec(gate_id, members, command_script=self.gates.command_script)
            ref = self.gates.create(spec)
        except SaseApiError:
            # Recorded as gated already: the next tick creates the missing gate.
            self.counts["deferred"] += 1
            return None
        return getattr(ref, "notification_id", None) or ""

    def _missing_bead(self, request: Request) -> Literal["held", "deferred"]:
        """Only a claim can resume from held. Preserve a gate or click until timeout."""
        if request.state in (S.GATED, S.LAUNCHING) and (
            self.ledger.now() - request.state_since
            < timedelta(hours=self.config.dispatch.held_revoke_hours)
        ):
            self.counts["deferred"] += 1
            return "deferred"
        self._hold(request, BEAD_UNAVAILABLE)
        return "held"

    def _member(self, request: Request) -> GateMember | None:
        """Build the gate's view of a request from its bead."""
        assert request.bead_id is not None
        try:
            bead = find_bead(self.beads, request.destination.key, request.bead_id)
        except SaseApiError:
            self.counts["deferred"] += 1
            return None
        if bead is None:
            self._missing_bead(request)
            return None
        if bead.is_closed:
            self._hold(request, BEAD_CHANGED)
            return None
        member = GateMember.of(request, bead)
        asks = request.swarm is not None and request.swarm.asks
        if not request.requires_cmdsub_gate and not asks:
            return member
        try:
            reason = self.recheck(request)
            line = None
            agents: tuple[str, ...] = ()
            if reason is None:
                line = self.bob.request_for_task(request.anchor)
                if asks:
                    item = self._classify(request, line)
                    agents = swarm_agent_names(item)
                    if swarm_fingerprint(reserved_swarm(item)) != swarm_fingerprint(
                        request.swarm
                    ):
                        reason = SWARM_CHANGED
        except UNDECIDED:
            self.counts["deferred"] += 1
            return None
        if reason is not None:
            if reason == BEAD_UNAVAILABLE:
                self._missing_bead(request)
            elif reason in TRANSIENT_HOLDS and request.state is not S.CLAIMED:
                # A gated request cannot resume at claimed: keep it gated and
                # recreate its gate once the temporary condition clears.
                self.counts["deferred"] += 1
            else:
                # Keep the real reason: a temporary hold resumes on its own
                # and then needs a fresh individual gate.
                self._hold(request, reason)
            return None
        assert line is not None
        if not live_block_matches(request, line) or line.sase_block.text is None:
            self._hold(request, CHANGED)
            return None
        if not self._bead_matches(request, bead):
            self._hold(request, BEAD_CHANGED)
            return None
        member = replace(member, swarm_agents=agents)
        if not request.requires_cmdsub_gate:
            return member
        return replace(
            member,
            requires_cmdsub_gate=True,
            sase_block_text=line.sase_block.text,
            sase_block_digest=request.sase_block_digest,
            block_digest=line.digest,
        )

    def _repair_gated(self) -> None:
        """Create missing gates; replace answered ones that took no effect."""
        groups: dict[str, list[Request]] = defaultdict(list)
        for request in self._intake_requests(S.GATED):
            if self._note_dropped(request):
                continue
            groups[str(request.gate_request_id)].append(request)
        now = self.ledger.now()
        for gate_id, requests in groups.items():
            try:
                state = self.gates.state(gate_id)
            except SaseApiError:
                self.counts["deferred"] += 1
                continue
            if state == "pending":
                continue
            if state == "missing":
                members = [self._member(request) for request in requests]
                found = [member for member in members if member is not None]
                if found:
                    self._create(gate_id, found)
                continue
            for request in requests:
                if request.gate_state != "answered":
                    # Start the grace: its command may still be waiting for us.
                    self.ledger.annotate(
                        request.request_id, expect=S.GATED, gate_state="answered"
                    )
                elif now - request.updated_at >= RESTAGE_GRACE:
                    self._restage(request)

    def _restage(self, request: Request) -> None:
        if request.gates_staged >= MAX_GATES:
            self._hold(request, GATE_CLOSED)
            return
        member = self._member(request)
        if member is not None:
            gate_id = gate_id_for(member.bead_id, request.gates_staged)
            self._stage(gate_id, [(request, member)])

    def _cleanup_gates(self) -> None:
        """Cancel the pending gate of every request that left ``gated``."""
        open_gates: dict[str, list[Request]] = defaultdict(list)
        for request in self._intake_requests():
            if request.gate_state == "pending" and request.state is not S.GATED:
                open_gates[str(request.gate_request_id)].append(request)
        for gate_id, requests in open_gates.items():
            members = self.ledger.requests_for_gate(gate_id)
            if any(member.state is S.GATED for member in members):
                continue
            try:
                self.gates.cancel(gate_id, reason="request_left_gate")
            except SaseApiError:
                self.counts["deferred"] += 1
                continue
            for request in requests:
                self.ledger.annotate(
                    request.request_id, expect=request.state, gate_state="closed"
                )

    def _follow_through(self, requests: Iterable[Request]) -> None:
        """Close dropped requests' beads; hand revoked requests' to triage."""
        for request in requests:
            bead_id = request.bead_id
            if bead_id is None or request.bead_settled is not None:
                continue
            project = request.destination.key
            try:
                if request.state is S.DROPPED:
                    reason = request.reason or DROP_CLOSE_REASON
                    if request.never_claimed:
                        if not request.withdrawn and preclaim.note_for(
                            self.bob, request, bead_id
                        ):
                            # Older drops can be missing their claim history.
                            continue
                        self.beads.close(
                            project, bead_id, reason=reason, withdrawal=request
                        )
                    else:
                        self.beads.close(project, bead_id, reason=reason)
                    settled = "closed"
                elif request.state is S.REVOKED:
                    bead = self.beads.bead(project, bead_id)
                    if bead is None and request.reason == BEAD_UNAVAILABLE:
                        continue
                    if (
                        bead
                        and bead.works_on
                        and (
                            not request.has_note
                            or lost_attachment(
                                self.beads, project, bead_id, bead.works_on
                            )
                        )
                    ):
                        # Triage would bypass the claim that protects this target.
                        self.beads.close(
                            project, bead_id, reason="run no longer attached"
                        )
                        request = self.ledger.transition(
                            request.request_id,
                            expect=S.REVOKED,
                            to=S.DROPPED,
                            reason="run no longer attached",
                        )
                        settled = "closed"
                    else:
                        self.beads.hand_to_triage(project, bead_id)
                        settled = "ready"
                else:  # pragma: no cover - callers pass dropped or revoked
                    continue
            except (SaseApiError, BobCommandError):
                self.counts["deferred"] += 1
                continue
            self.ledger.annotate(
                request.request_id, expect=request.state, bead_settled=settled
            )

    def _sync_notes(self, requests: Iterable[Request]) -> None:
        """Write each claimed note's dispatch state where the ledger moved on."""
        if self._note_states is None:
            return
        for request in requests:
            desired = desired_note(request)
            if desired is None or not request.has_note:
                continue
            if self._note_dropped(request):
                continue
            state, reason = desired
            gate_id = self._resolved_gate_id(request, state)
            extra = gate_id is not None and (gate_id or None) != (
                request.note_gate_id or None
            )
            if desired == (request.note_state, request.note_reason) and not extra:
                continue
            self._write_note(request, state, reason, gate_id=gate_id)

    def _note_dropped(self, request: Request) -> bool:
        """Whether the card was dropped or its run logged, which others finish."""
        return (
            self._note_states is not None
            and request.bead_id is not None
            and self._note_states.get(request.bead_id) == DROPPED_NOTE
        )

    def _load_note_states(self) -> bool:
        try:
            self._note_states = {
                note.stem: DROPPED_NOTE if note.is_logged else note.state
                for note in self.bob.list_agents().agents
            }
        except Exception:
            self._note_states = None
        return self._note_states is not None

    def _publish_gate_id(self) -> bool:
        if not self.config.gateway.gate_id:
            return False
        if self.gateway_support is None:
            self.gateway_support = detect_gateway_support(self.bob)
        return self.gateway_support.ready

    def _resolved_gate_id(self, request: Request, state: str) -> str | None:
        if not self._publish_gate_id():
            return None
        return resolve_pending_gate_id(
            state=state,
            launch_notification_id=request.gate_notification_id,
        )

    def _write_note(
        self,
        request: Request,
        state: str,
        reason: str | None,
        *,
        gate_id: str | None = None,
    ) -> None:
        assert request.bead_id is not None
        kwargs: dict[str, object] = {
            "agent": request.bead_id,
            "request": request.request_id,
            "state": state,
            "reason": reason,
        }
        if gate_id is not None:
            kwargs["gate_id"] = gate_id
        try:
            self.bob.dispatch_update(**kwargs)  # type: ignore[arg-type]
        except TypeError:
            self.bob.dispatch_update(
                agent=request.bead_id,
                request=request.request_id,
                state=state,
                reason=reason,
            )
        except BobCommandError as exc:
            code = exc.error_code
            if code == "not_writer":
                raise NotWriterError(exc.message, hint=exc.hint) from exc
            if code == "agent_note_missing":
                # Nothing to keep in step: stop trying.
                self.ledger.annotate(
                    request.request_id,
                    expect=request.state,
                    note_state=None,
                    note_reason=None,
                )
            else:
                self.counts["deferred"] += 1
            return
        annotations: dict[str, object] = {
            "note_state": state,
            "note_reason": reason,
        }
        if gate_id is not None:
            annotations["note_gate_id"] = gate_id or None
        self.ledger.annotate(
            request.request_id,
            expect=request.state,
            **annotations,
        )
        self.counts["notes"] += 1

    def _hold(self, request: Request, reason: str) -> None:
        if is_moved_reason(reason):
            self._drop_moved(request, reason)
            return
        if request.state in (S.CLAIMED, S.GATED, S.LAUNCHING):
            self.ledger.transition(
                request.request_id, expect=request.state, to=S.HELD, reason=reason
            )
            self.counts["held"] += 1

    def _drop_moved(self, request: Request, reason: str) -> None:
        """Drop a pre-launch request that moved; cancel gate, grant, and bead."""
        if request.state not in {S.CLAIMED, S.GATED, S.LAUNCHING, S.HELD}:
            return
        try:
            moved = self.ledger.transition(
                request.request_id, expect=request.state, to=S.DROPPED, reason=reason
            )
        except Exception:
            self.counts["deferred"] += 1
            return
        self.counts["dropped"] += 1
        gate_id = moved.gate_request_id
        if gate_id:
            try:
                self.gates.cancel(str(gate_id), reason=reason)
            except SaseApiError:
                self.counts["deferred"] += 1
        if (
            moved.grant_state in GRANT_STATES
            and moved.grant_state not in ("revoked", "retired")
            and self.admission is not None
        ):
            try:
                payload = self.admission.revoke(moved.destination.key, moved.request_id)
            except SaseApiError:
                self.counts["deferred"] += 1
            else:
                if payload.get("state") == "revoked":
                    self.ledger.annotate(
                        moved.request_id,
                        expect=S.DROPPED,
                        grant_state="revoked",
                    )
                    self.counts["revoked"] += 1
        self._follow_through([moved])
        self._settle_notes([moved])

    # ------------------------------------------------------------------ #
    # Launch: the re-check at execution, then the submit
    # ------------------------------------------------------------------ #

    def launch(self, request: Request) -> LaunchResult:
        """Re-check one approved request, then hand it to sase (or hold it)."""
        assert request.bead_id is not None
        if self.reads is not None:
            # The bead as it is now, not as the run first read it.
            self.reads.forget_beads(request.destination.key)
        try:
            reason = self.recheck(request)
        except UNDECIDED:
            # A busy vault or bead store: the next tick re-checks it.
            self.counts["deferred"] += 1
            return "deferred"
        if reason == BEAD_UNAVAILABLE:
            return self._missing_bead(request)
        if reason is not None:
            self._hold(request, reason)
            return "deferred" if is_moved_reason(reason) else "held"
        self.ledger.annotate(
            request.request_id,
            expect=S.LAUNCHING,
            launch_submitted_at=self.ledger.now(),
        )
        try:
            ack = self.launcher.submit(request.destination.key, request.bead_id)
        except Exception:
            # Maybe started, maybe not: harvest proves it; never relaunch here.
            self.counts["unacked"] += 1
            return "unacked"
        self.ledger.annotate(
            request.request_id,
            expect=S.LAUNCHING,
            launch_proc_id=ack.proc_id,
            launch_acked_at=self.ledger.now(),
        )
        self.counts["launched"] += 1
        return "launched"

    def recheck(self, request: Request) -> str | None:
        """Why ``request`` must not launch now, or ``None`` (cheap checks first).

        Raises one of :data:`UNDECIDED` when bob or the bead store could not
        answer, or when the task reads canceled and that has not settled.
        """
        if not self.ledger.launch_decisions_enabled():
            return AUTHORITY
        if not self.config.dispatch.enabled or self.ledger.active_trip() is not None:
            return PAUSED
        if not request.digest_ok or request.bead_id is None:
            return CHANGED
        try:
            line = self.bob.request_for_task(request.anchor)
        except BobCommandError as exc:
            if exc.error_code in GONE_CODES:
                return CHANGED
            raise
        if self.cancels is not None:
            self.cancels.check(request, line)
        if line.lane in CLOSED_LANES:
            return TASK_CLOSED
        if not owner_of(line).owned:
            return moved_reason(owner_of(line))
        if request.bead_id not in line.link_stems:
            return CHANGED
        item = self._classify(request, line)
        route_reason = reservation_drift(request, item)
        if route_reason is not None:
            return route_reason
        writer = self._writer_check(request, line)
        if writer is not None:
            return writer
        bead = find_bead(self.beads, request.destination.key, request.bead_id)
        if bead is None:
            return BEAD_UNAVAILABLE
        if not self._bead_matches(request, bead) or bead.works_on != item.works_on:
            return BEAD_CHANGED
        if bead.works_on is not None:
            return lost_attachment(
                self.beads, request.destination.key, bead.id, bead.works_on
            )
        return None

    def _classify(self, request: Request, line: AgentRequest) -> ScanItem:
        from bob_sase.scan import classify

        return classify(
            line,
            projects=self.directory.projects(),
            config=self.config,
            visibility=self.directory.visibility,
            mode=recheck_mode(request),
            capabilities=getattr(self, "_mode_capabilities", None),
            analyzer=self.analyzer,
        )

    def _writer_check(self, request: Request, line: AgentRequest) -> str | None:
        """bob's writer pin, probed by replaying the anchor (a no-op write)."""
        if not line.dispatch_ready:
            return CHANGED
        assert line.intent_digest is not None and line.note_revision is not None
        assert line.occurrence is not None
        try:
            self.bob.anchor(
                task=request.anchor,
                intent_digest=line.intent_digest,
                note_revision=line.note_revision,
                occurrence=line.occurrence,
            )
        except BobCommandError as exc:
            code = exc.error_code
            if code == "not_writer":
                return NOT_WRITER
            if code == "wrong_machine":
                return moved_reason(owner_of(line))
            if code == "task_closed":
                if self.cancels is not None and self.cancels.decides(request):
                    raise TaskCancelPendingError from exc  # done, or canceled?
                return TASK_CLOSED
            if code == "digest_mismatch" and live_updates_on(self.config):
                raise  # edited in this very moment: ask again next tick
            if code == "digest_mismatch" or code in GONE_CODES:
                return CHANGED
            raise
        return None

    @staticmethod
    def _bead_matches(request: Request, bead: BeadRecord) -> bool:
        """The bead is still this generation's, open, and nobody's worker yet."""
        return (
            bead.status == "open"
            and bead.task_type == BOB_TASK_TYPE
            and bead.external_ref == request.external_ref
            and bead.fields.get("request_digest") == request.digest12
            and bead.fields.get("mode", "direct") == request.mode
            and bead.fields.get("generation") == str(request.generation)
            and bead_recipe_matches(request, bead)
        )

    # ------------------------------------------------------------------ #
    # The gate commands
    # ------------------------------------------------------------------ #

    def answer(self, option: str, gate_id: str) -> GateOutcome:
        """What a Launch or Drop answer to ``gate_id`` does."""
        if not self._load_note_states():
            return GateOutcome("failed", "card state unavailable; nothing changed")
        approved = self.ledger.launch_authority() == "approved"
        if not self.ledger.launch_decisions_enabled():
            return GateOutcome(
                "refused",
                "nothing changed: launch authority is invalid; nothing changed",
            )
        members = self.ledger.requests_for_gate(gate_id)
        gated = [
            request
            for request in members
            if request.claim_source == "intake" and request.state is S.GATED
        ]
        if approved and (
            not gated or not all(request.requires_individual_gate for request in gated)
        ):
            return GateOutcome("refused", APPROVED_REFUSED_DETAIL)
        if not gated:
            return GateOutcome(
                "refused", "nothing changed: this gate was already answered"
            )
        if option == DROP:
            return self._drop(gated)
        return self._approve(gated)

    def _approve(self, gated: Sequence[Request]) -> GateOutcome:
        approved = [self._close_gate(request, S.LAUNCHING) for request in gated]
        cap = self.config.dispatch.tick_launch_cap
        results: Counter[str] = Counter()
        held: list[Request] = []
        for request in approved:
            if results["launched"] + results["unacked"] >= cap:
                results["queued"] += 1
                continue
            result = self.launch(request)
            results["queued" if result == "deferred" else result] += 1
            if result == "held":
                held.append(self._fresh(request))
        self._settle_notes(approved)
        return _approve_outcome(results, held, len(approved))

    def _fresh(self, request: Request) -> Request:
        found = self.ledger.request(request.request_id)
        assert found is not None
        return found

    def _drop(self, gated: Sequence[Request]) -> GateOutcome:
        dropped = [self._close_gate(request, S.DROPPED) for request in gated]
        self.counts["dropped"] += len(dropped)
        before = self.counts["deferred"]
        self._follow_through(dropped)
        self._settle_notes(dropped)
        pending = self.counts["deferred"] - before
        detail = f"dropped {_ids(dropped)}"
        if pending:
            return GateOutcome("partial", f"{detail}; closing a bead retries")
        return GateOutcome("ok", detail)

    def _close_gate(self, request: Request, to: LedgerState) -> Request:
        moved = self.ledger.transition(request.request_id, expect=S.GATED, to=to)
        return self.ledger.annotate(moved.request_id, expect=to, gate_state="closed")

    def _settle_notes(self, requests: Iterable[Request]) -> None:
        """Best-effort note writes from a gate command; the tick retries."""
        with suppress(NotWriterError):
            self._sync_notes(self._fresh(request) for request in requests)


def desired_note(request: Request) -> tuple[str, str | None] | None:
    """The agent-note state and reason this stage keeps in step, if any."""
    if request.grant_backed and request.state is S.CLAIMED:
        if request.grant_state in ("granted", "admitted"):
            return QUEUED, None
        return None
    if request.state is S.GATED:
        return NEEDS_YOU, LAUNCH_REASON
    if request.state is S.LAUNCHING:
        return QUEUED, None
    if request.state in (S.HELD, S.REVOKED):
        return HELD_NOTE, request.reason
    if request.state is S.DROPPED:
        return DROPPED_NOTE, request.reason
    return None


@dataclass(frozen=True)
class OwnedGrantLookup:
    """One request's journal grant: matching row, absent, or a conflict."""

    row: Mapping[str, Any] | None = None
    conflict: bool = False


def grant_identity_matches(payload: Mapping[str, Any], request: Request) -> bool:
    """The journal row names this generation, this bridge, and this request."""
    try:
        generation = int(payload.get("generation", 0))
    except (TypeError, ValueError):
        return False
    return (
        payload.get("project") == request.destination.key
        and payload.get("bead_id") == request.bead_id
        and payload.get("request_id") == request.request_id
        and generation == request.generation
        and payload.get("via") == ADMISSION_VIA
        and payload.get("by") == BRIDGE_BY
    )


def grant_matches_request(payload: Mapping[str, Any], request: Request) -> bool:
    """The journal row is this generation, this bridge, and a known state."""
    return (
        grant_identity_matches(payload, request)
        and payload.get("state") in GRANT_STATES
    )


def lookup_owned_grant(
    request: Request, grants: Sequence[Mapping[str, Any]]
) -> OwnedGrantLookup:
    """Find this request's owned journal grant, or flag a conflicting row."""
    found: Mapping[str, Any] | None = None
    for row in grants:
        if (
            row.get("project") != request.destination.key
            or row.get("request_id") != request.request_id
        ):
            continue
        if not grant_identity_matches(row, request):
            return OwnedGrantLookup(conflict=True)
        found = row
    return OwnedGrantLookup(row=found)


def persist_owned_grant(
    ledger: Ledger, request: Request, payload: Mapping[str, Any]
) -> Request:
    """Write the journal grant state and timestamp onto the matching local row.

    A row that has both already stays untouched. Every tick and every lane pass comes
    by here, and a write would tell harvest that the request changed.
    """
    annotations: dict[str, object] = {"grant_state": str(payload["state"])}
    granted_at = payload.get("granted_at")
    if granted_at is not None:
        annotations["granted_at"] = _granted_at(granted_at)
    current = ledger.request(request.request_id)
    if (
        current is not None
        and current.state is request.state
        and all(getattr(current, key) == value for key, value in annotations.items())
    ):
        return current
    return ledger.annotate(request.request_id, expect=request.state, **annotations)


def journal_rows(
    status: Mapping[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Split a status payload into grant and reservation rows, or a sanitized issue."""
    if status is None:
        return [], [], "core journal is unavailable"
    grants, reservations = status.get("grants"), status.get("reservations")
    if not isinstance(grants, list) or not isinstance(reservations, list):
        return [], [], "core journal facts are unavailable"
    if any(not isinstance(row, Mapping) for row in (*grants, *reservations)):
        return [], [], "core journal facts are unavailable"
    return [dict(row) for row in grants], [dict(row) for row in reservations], None


def read_admission_status(api: Admission) -> Mapping[str, Any] | None:
    try:
        result = api.status()
    except Exception:
        return None
    return result if isinstance(result, Mapping) else None


def _grant_matches(payload: Mapping[str, Any], request: Request) -> bool:
    return grant_matches_request(payload, request)


def _granted_at(value: object) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"granted_at is not a timestamp: {type(value).__name__}")
    return datetime.fromtimestamp(int(value), tz=UTC)


def _approve_outcome(
    results: Counter[str], held: Sequence[Request], total: int
) -> GateOutcome:
    launched, unacked = results["launched"], results["unacked"]
    queued = results["queued"]
    if len(held) == total:
        reasons = sorted({str(request.reason) for request in held})
        return GateOutcome(
            "refused",
            f"nothing launched: {_ids(held)} held ({', '.join(reasons)})",
        )
    if unacked == total:
        return GateOutcome(
            "failed", "launch not confirmed; harvest checks it, nothing relaunches"
        )
    parts = [f"launched {launched}"]
    if queued:
        parts.append(f"queued {queued} for the next ticks")
    if held:
        parts.append(f"held {_ids(held)}")
    if unacked:
        parts.append(f"{unacked} not confirmed")
    status: Status = "ok" if not held and not unacked else "partial"
    return GateOutcome(status, "; ".join(parts))


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #


def run_gates(
    *,
    ledger: Ledger,
    bob: GateBob,
    directory: Directory,
    config: BobSaseConfig,
    beads: Beads,
    gates: Gates,
    launcher: Launcher,
    admission: Admission | None = None,
    skip_grants: bool = False,
    gateway_support: GatewaySupport | None = None,
    analyzer: Any | None = None,
    cancels: CancelDesk | None = None,
    reads: RunReads | None = None,
) -> dict[str, int]:
    """One tick's launch-gate pass; counts only."""
    desk = LaunchDesk(
        ledger=ledger,
        bob=bob,
        directory=directory,
        config=config,
        beads=beads,
        gates=gates,
        launcher=launcher,
        admission=admission,
        skip_grants=skip_grants,
        gateway_support=gateway_support,
        analyzer=analyzer,
        cancels=cancels,
        reads=reads,
    )
    return dict(desk.run_stage())


def answer_gate(
    option: str,
    gate_id: str,
    *,
    env: Mapping[str, str] | None = None,
    config: BobSaseConfig | None = None,
    bob: GateBob | None = None,
    directory: Directory | None = None,
    beads: Beads | None = None,
    gates: Gates | None = None,
    launcher: Launcher | None = None,
    cancels: BeadCancels | None = None,
    clock: Clock | None = None,
    wait_seconds: float = LOCK_WAIT_SECONDS,
) -> GateOutcome:
    """Answer one launch gate on this host, under the ledger's writer lock."""
    if option not in OPTIONS:
        return GateOutcome("refused", "nothing changed: unknown gate option")
    if not ledger_path(env).is_file():
        return GateOutcome(
            "refused",
            "nothing changed: this host has no dispatch ledger; answer on the writer",
        )
    from bob_sase.bob_client import BobClient
    from bob_sase.cancel import CancelBob, CancelDesk
    from bob_sase.config import load_config
    from bob_sase.sase_api import SaseBeadCancels, SaseBeads, SaseGates, SaseLauncher
    from bob_sase.tick import default_directory

    config = config or load_config()
    bob = bob or BobClient(config.bob_bin, env=env)
    try:
        with open_ledger(env, clock=clock, wait_seconds=wait_seconds) as ledger:
            desk = LaunchDesk(
                ledger=ledger,
                bob=bob,
                directory=directory or default_directory(env),
                config=config,
                beads=beads or SaseBeads(),
                gates=gates or SaseGates(),
                launcher=launcher or SaseLauncher(),
                cancels=CancelDesk(
                    ledger=ledger,
                    bob=cast(CancelBob, bob),
                    sase=cancels or SaseBeadCancels(),
                ),
            )
            return desk.answer(option, gate_id)
    except LedgerBusyError:
        return GateOutcome(
            "busy",
            "nothing changed: the dispatch ledger stayed busy; a new gate follows",
        )
    except LedgerError as exc:
        return GateOutcome(
            "failed", f"the dispatch ledger refused ({type(exc).__name__})"
        )


def gate_command(option: str, gate_id: str) -> int:
    """A launch gate option's command: one JSON line, exit 0 on every path."""
    with suppress(Exception):
        sys.stdin.read()  # the (empty) option input
    try:
        outcome = answer_gate(option, gate_id)
    except Exception as exc:
        outcome = GateOutcome(
            "failed",
            f"unexpected {type(exc).__name__}; harvest checks any launch, "
            "nothing relaunches",
        )
    print(json.dumps(outcome.to_json(), sort_keys=True))
    return 0


__all__ = [
    "APPROVED_REFUSED_DETAIL",
    "AUTHORITY",
    "BATCH_PREFIX",
    "CLOSED_LANES",
    "DAILY_CAP",
    "DROP",
    "DROP_CLOSE_REASON",
    "GATE_CLOSED",
    "GATE_COUNT_KEYS",
    "GATE_PREFIX",
    "GRANT_INTENT",
    "GRANT_STATES",
    "LAUNCH",
    "LAUNCH_REASON",
    "LOCK_WAIT_SECONDS",
    "MAX_GATES",
    "NOT_WRITER",
    "OPTIONS",
    "PAUSED",
    "RESTAGE_GRACE",
    "RESULT_SCHEMA",
    "REVIEW_BACKLOG",
    "TASK_CLOSED",
    "TRANSIENT_HOLDS",
    "TRIAGE_REASON",
    "UNDECIDED",
    "GateBob",
    "GateMember",
    "GateOutcome",
    "LaunchDesk",
    "OwnedGrantLookup",
    "answer_gate",
    "batch_gate_id",
    "command_body",
    "desired_note",
    "gate_command",
    "gate_id_for",
    "gate_notes",
    "gate_spec",
    "gate_title",
    "grant_identity_matches",
    "grant_matches_request",
    "journal_rows",
    "lookup_owned_grant",
    "persist_owned_grant",
    "read_admission_status",
    "run_gates",
    "swarm_agent_names",
]
