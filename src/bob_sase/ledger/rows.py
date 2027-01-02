"""The dispatch ledger's row types and the pure helpers behind them.

Rows are frozen snapshots read back after each write; the ledger never hands
out live cursors. Times are stored as UTC ISO 8601 with microseconds, so they
sort as text.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final, cast
from zoneinfo import ZoneInfo

from bob_sase.journal import state_dir
from bob_sase.ledger.states import TERMINAL_STATES, LedgerError, LedgerState
from bob_sase.scan import Destination
from bob_sase.visibility import Visibility

CLAIM_SOURCES: Final = frozenset({"intake", "macro", "skill", "cli"})
DB_FILE: Final = "dispatch.sqlite"
LOCK_FILE: Final = "dispatch.lock"
#: Held by whoever is next for :data:`LOCK_FILE`, while it waits.
TURN_FILE: Final = "dispatch-turn.lock"
#: How long a tag has to stay the same when bob cannot say when the vault last synced.
UNSYNCED_SETTLE_SECONDS: Final = 60
#: The day budgets roll over at midnight here, whatever the host's zone.
NEW_YORK: Final = ZoneInfo("America/New_York")
CHANGED: Final = "task changed"
EXTERNAL_REF_PREFIX: Final = "bob:req:"


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #


def ledger_path(env: Mapping[str, str] | None = None) -> Path:
    return state_dir(env) / DB_FILE


def lock_path(env: Mapping[str, str] | None = None) -> Path:
    return state_dir(env) / LOCK_FILE


def turn_path(env: Mapping[str, str] | None = None) -> Path:
    return state_dir(env) / TURN_FILE


def run_lock_path(name: str, env: Mapping[str, str] | None = None) -> Path:
    """The lock that keeps two runs of the job ``name`` apart."""
    return state_dir(env) / f"dispatch-{name}.lock"


def new_york_day(at: datetime) -> date:
    """The ``America/New_York`` calendar day ``at`` falls on (DST-aware)."""
    return aware(at).astimezone(NEW_YORK).date()


def request_digest(request_id: str) -> str:
    """``digest12``: the first 12 hex of SHA-256 over the request ID."""
    return hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:12]


def request_fingerprint(
    *,
    intent_digest: str,
    destination: Destination,
    visibility: str,
    mode: str,
    sase_block_digest: str | None = None,
    requires_cmdsub_gate: bool = False,
) -> str:
    """What a request was reserved as; a later mismatch is drift."""
    parts: tuple[str, ...] = (
        intent_digest,
        destination.key,
        destination.name,
        visibility,
        mode,
    )
    if sase_block_digest is not None or requires_cmdsub_gate:
        parts += (sase_block_digest or "", "1" if requires_cmdsub_gate else "0")
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def aware(at: datetime) -> datetime:
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError(f"the ledger needs timezone-aware times, got {at!r}")
    return at


def iso(at: datetime) -> str:
    return aware(at).astimezone(UTC).isoformat(timespec="microseconds")


def when(text: str) -> datetime:
    return datetime.fromisoformat(text)


def merged_facts(known: str | None, facts: Mapping[str, str | None]) -> str | None:
    """``known``, the JSON of an agent note's run facts, after an update with ``facts``.

    bob keeps a fact that an update omits, and so does this. ``observed_at`` is left
    out: it says when the agent was seen, not something new about it.
    """
    merged = {} if known is None else dict(json.loads(known))
    merged.update(
        (key, value)
        for key, value in facts.items()
        if value is not None and key != "observed_at"
    )
    return json.dumps(merged, sort_keys=True) if merged else None


def maybe_when(text: str | None) -> datetime | None:
    return None if text is None else when(text)


def state_of(text: str) -> LedgerState:
    try:
        return LedgerState(text)
    except ValueError as exc:
        raise LedgerError(f"the ledger holds an unknown state {text!r}") from exc


def maybe_state_of(text: str | None) -> LedgerState | None:
    return None if text is None else state_of(text)


def _maybe_column(
    row: sqlite3.Row, name: str, default: str | None = None
) -> str | None:
    """Read an optional migrated text column, returning ``default`` if absent."""
    try:
        value = row[name]
    except (IndexError, KeyError):
        return default
    return default if value is None else cast(str, value)


def _maybe_column_int(row: sqlite3.Row, name: str, default: int = 0) -> int:
    """Read a migrated optional integer column, returning ``default`` if absent."""
    try:
        value = row[name]
    except (IndexError, KeyError):
        return default
    return default if value is None else int(value)


def utc_now() -> datetime:
    return datetime.now(UTC)


def default_request_id() -> str:
    return str(uuid.uuid4())


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ObservedLine:
    """One ``#agent``-tagged task line as ``bob agents requests`` reports it."""

    locator: str
    occurrence: int
    residence: str
    intent_digest: str


#: How the ``reason`` of an anchored line starts while its task waits for another one.
#: The state of the most urgent wait follows, as in ``waits:needs_you``.
WAITS: Final = "waits:"
#: How it starts while a logged run of the same task may still have agents at work. The
#: run's agent and its machine follow, with a tab between them.
STOPS: Final = "stops:"
#: The reason of an anchored tag that nothing holds, while bob has to pick its machine.
#: Not a wait: the time it takes counts as part of the start.
PICKS: Final = "picks"
#: What :attr:`Observation.wait_state` says then.
STOPPING: Final = "stopping"


@dataclass(frozen=True)
class Observation:
    """A tagged line intake is working on."""

    id: int
    locator: str
    occurrence: int
    residence: str
    intent_digest: str
    state: LedgerState
    reason: str | None
    block_id: str | None
    request_id: str | None
    sightings: int
    first_seen: datetime
    last_seen: datetime
    state_since: datetime
    #: When the tag came to this machine, whatever was edited since (schema v18).
    arrived_at: datetime | None = None

    @property
    def wait_state(self) -> str | None:
        """Why intake leaves this tag alone for now; ``None`` when it does not."""
        if self.state is not LedgerState.ANCHORED or self.reason is None:
            return None
        if self.stopping_run is not None:
            return STOPPING
        code = self.reason.removeprefix(WAITS)
        return None if code == self.reason else code

    @property
    def stopping_run(self) -> tuple[str, str | None] | None:
        """The agent and machine of the logged run that holds this tag, if one does."""
        if self.state is not LedgerState.ANCHORED or self.reason is None:
            return None
        if not self.reason.startswith(STOPS):
            return None
        agent, _, machine = self.reason.removeprefix(STOPS).partition("\t")
        return agent, machine or None

    def is_confirmed(self, settle_seconds: int, synced_at: datetime | None) -> bool:
        """Whether the last sighting shows that the tag is meant.

        It was seen twice, ``settle_seconds`` apart, with one ``intent_digest``, and a
        whole vault sync ran in between. ``synced_at`` is when the last finished sync
        began, as bob said before the last sighting. ``None`` when bob cannot say; then
        only time can tell.
        """
        spread = (self.last_seen - self.first_seen).total_seconds()
        if self.sightings < 2:
            return False
        if synced_at is None:
            return spread >= max(settle_seconds, UNSYNCED_SETTLE_SECONDS)
        return spread >= settle_seconds and synced_at >= self.first_seen

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Observation:
        return cls(
            id=row["id"],
            locator=row["locator"],
            occurrence=row["occurrence"],
            residence=row["residence"],
            intent_digest=row["intent_digest"],
            state=state_of(row["state"]),
            reason=row["reason"],
            block_id=row["block_id"],
            request_id=row["request_id"],
            sightings=row["sightings"],
            first_seen=when(row["first_seen"]),
            last_seen=when(row["last_seen"]),
            state_since=when(row["state_since"]),
            arrived_at=maybe_when(_maybe_column(row, "arrived_at")),
        )


@dataclass(frozen=True)
class BaselineEntry:
    """A tag that was already present when dispatch was first enabled."""

    locator: str
    occurrence: int
    residence: str
    intent_digest: str
    recorded_at: datetime


@dataclass(frozen=True)
class TaskSwarm:
    """The agents one ``sase`` block starts, as they were checked at the reservation."""

    #: SASE's hash of the names, models, waits, owner, project, and output stores.
    fingerprint: str
    #: The agent that returns the bead, by its name without the bead ID.
    owner: str
    agents: int
    #: More agents than ``swarms.ask_over`` allowed without asking.
    asks: bool = False


@dataclass(frozen=True)
class Request:
    """One request generation."""

    request_id: str
    digest12: str
    anchor: str
    generation: int
    block_id: str
    residence: str
    intent_digest: str
    destination: Destination
    visibility: Visibility
    fingerprint: str
    budget_day: date
    state: LedgerState
    reason: str | None
    held_from: LedgerState | None
    held_since: datetime | None
    bead_id: str | None
    gate_request_id: str | None
    launch_attempts: int
    failure_count: int
    created_at: datetime
    state_since: datetime
    updated_at: datetime
    #: Launch gates staged so far (schema v2 and later).
    gates_staged: int = 0
    #: ``pending``, ``answered``, or ``closed``; ``None`` before any gate.
    gate_state: str | None = None
    #: When a launch was handed to sase; set before the call returns.
    launch_submitted_at: datetime | None = None
    #: The launch acknowledgement: sase's proc ID, and when it was recorded.
    launch_proc_id: str | None = None
    launch_acked_at: datetime | None = None
    #: The agent-note state and reason last written; ``None``: no note yet.
    note_state: str | None = None
    note_reason: str | None = None
    #: What the bridge last did to the bead: ``closed``, ``ready`` or ``left_open``.
    #: For a canceled task also ``canceling`` until its agents are gone, or
    #: ``finished`` when the bead had been closed before the cancel. A logged run gets
    #: these three in the same way, whatever its state.
    bead_settled: str | None = None
    #: Whether this generation was drafted under ``enforcement.enabled``.
    enforced: bool = False
    #: Approved-launch grant facts (schema v4 and later); NULL until granted.
    grant_state: str | None = None
    granted_at: datetime | None = None
    #: Redo change-request UUID that minted this generation (schema v5);
    #: NULL for generations intake reserved.
    redo_change_id: str | None = None
    #: Dispatch mode (``direct``, ``plan``, ``research``; schema v6).
    mode: str = "direct"
    #: The bead-owning swarm member: a research clan's ``.final`` lead, or its ``.plan``
    #: planner when it has one (v6). For a task swarm, the owner that SASE planned.
    lead_agent: str | None = None
    #: Sparse progress text last written to the agent note (schema v6).
    note_progress: str | None = None
    #: Canonical ``file:explicit:<id>`` report artifact written on review (v6).
    report_artifact: str | None = None
    #: SASE notification ID of the current launch gate (schema v7).
    gate_notification_id: str | None = None
    #: Sparse ``gate_id`` last written on the agent note (schema v7).
    note_gate_id: str | None = None
    #: The already-running worker and its claiming run. Intake launches have neither.
    worker_agent: str | None = None
    worker_run: str | None = None
    claim_source: str = "intake"
    #: Retained per-worker plan questions (schema v9); NULL means none.
    #: JSON object mapping child worker ID to opaque notification ID (or "").
    plan_question: str | None = None
    #: Exact sase-block digest, or None for a legacy request (schema v10).
    sase_block_digest: str | None = None
    #: Human gate is mandatory when the block uses shell command substitution.
    requires_cmdsub_gate: bool = False
    #: Derived Bob bead size; None preserves the legacy mode-derived size.
    bead_size: str | None = None
    #: Whether research delivery requested a linker (schema v10).
    research_linker: bool = False
    #: Content-bound task-mirror digest recorded at draft/redo (schema v11).
    mirror_digest: str | None = None
    #: This request can only launch through its recovered individual gate (v12).
    gate_only: bool = False
    #: The draft recorded which linked tasks its bead has (schema v13).
    links_recorded: bool = False
    #: When the late check last read this task's links (v13).
    links_checked_at: datetime | None = None
    #: When the task was first seen canceled; ``None`` while it reads open (v14).
    cancel_seen_at: datetime | None = None
    #: The ``observed_at`` last written to the agent note, and the other run facts
    #: written so far as a JSON object; ``None`` before the first (v17).
    note_observed_at: datetime | None = None
    note_facts: str | None = None
    #: When the tag of this generation came to this machine, and when SASE admitted its
    #: launch (v18). Without a tag, as for a redo, or without a grant, there is none.
    tag_arrived_at: datetime | None = None
    admitted_at: datetime | None = None
    #: A proven unused intake generation retired before claim (v19).
    withdrawn: bool = False
    #: Who worked on the request before another run took it over (v20). ``worker_agent``
    #: and ``worker_run`` are then the new one. ``None`` until that happens.
    first_worker: str | None = None
    #: The agents its block starts, when there are several and SASE picks the owner
    #: (v21). A declared swarm such as ``#research_swarm`` has none of this.
    swarm: TaskSwarm | None = None
    #: What the agent note says about the other agents of the swarm, and whether harvest
    #: still has to look at them once more (v22, :mod:`bob_sase.contributions`).
    contributions_digest: str | None = None
    contributions_open: bool = False

    @property
    def swarm_owner(self) -> str | None:
        """The agent that returns the bead for a task swarm, by its full name.

        ``lead_agent`` has it from the claim on, and a takeover changes that one.
        """
        if self.swarm is None or self.bead_id is None:
            return None
        return self.lead_agent or f"{self.bead_id}.{self.swarm.owner}"

    @property
    def preclaim(self) -> bool:
        """Only intake owns this reservation, including a hold at that step."""
        step = self.held_from if self.state is LedgerState.HELD else self.state
        return (
            step in (LedgerState.RESERVED, LedgerState.DRAFTED)
            and self.claim_source == "intake"
            and self.redo_change_id is None
        )

    @property
    def no_claim_evidence(self) -> bool:
        """Even a missing agent note cannot erase evidence of a claim."""
        return (
            self.claim_source == "intake"
            and not self.launch_attempts
            and not self.failure_count
            and not self.gates_staged
            and not self.gate_only
            and all(
                value is None
                for value in (
                    self.redo_change_id,
                    self.worker_agent,
                    self.worker_run,
                    self.lead_agent,
                    self.plan_question,
                    self.report_artifact,
                    self.note_state,
                    self.note_reason,
                    self.note_progress,
                    self.note_gate_id,
                    self.note_observed_at,
                    self.note_facts,
                    self.gate_request_id,
                    self.gate_state,
                    self.gate_notification_id,
                    self.grant_state,
                    self.granted_at,
                    self.admitted_at,
                    self.launch_submitted_at,
                    self.launch_proc_id,
                    self.launch_acked_at,
                )
            )
        )

    @property
    def awaits_claim(self) -> bool:
        """Candidate only. The task link can be ahead of the ledger."""
        s = LedgerState
        return (
            self.no_claim_evidence
            and self.bead_settled in (None, "canceling", "closed")
            and (self.preclaim or (self.state is s.REVOKED and self.bead_id is None))
        )

    @property
    def never_claimed(self) -> bool:
        """For legacy drops the caller must also check Bob and the bead store."""
        return self.state is LedgerState.DROPPED and (
            self.withdrawn
            or (
                self.no_claim_evidence
                and self.bead_settled in (None, "closed")
                and self.reason in ("task closed", "task canceled", "task changed")
            )
        )

    @property
    def cleanup_pending(self) -> bool:
        return (
            self.never_claimed
            and self.bead_id is not None
            and self.bead_settled != "closed"
        )

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def single_worker(self) -> bool:
        """Whether one agent at a time delivers this, in direct or plan mode."""
        return self.mode in ("direct", "plan") and self.swarm is None

    @property
    def grant_backed(self) -> bool:
        """This generation recorded a grant intent or journal grant fact."""
        return self.grant_state is not None

    @property
    def requires_individual_gate(self) -> bool:
        """Whether launch authority requires a one-request human gate."""
        return (
            self.requires_cmdsub_gate
            or self.gate_only
            or (self.swarm is not None and self.swarm.asks)
        )

    @property
    def has_note(self) -> bool:
        """A claim wrote this request's agent note."""
        return self.note_state is not None

    @property
    def approved(self) -> bool:
        """Launch approved at its gate, but not yet handed to sase."""
        return self.state is LedgerState.LAUNCHING and (
            self.launch_submitted_at is None
        )

    @property
    def acknowledged(self) -> bool:
        return self.launch_acked_at is not None

    @property
    def external_ref(self) -> str:
        """The drafted bead's ``external_ref``: ``bob:req:<digest12>``."""
        return f"{EXTERNAL_REF_PREFIX}{self.digest12}"

    @property
    def digest_ok(self) -> bool:
        """The stored ``digest12`` still matches the request ID."""
        return request_digest(self.request_id) == self.digest12

    @property
    def effective_size(self) -> str:
        """The persisted block size or legacy size derived from the mode."""
        if self.bead_size is not None:
            return self.bead_size
        from bob_sase.task_types import mode_size

        return mode_size(self.mode)

    @property
    def planner_owned(self) -> bool:
        """This research request's block asked for a planner.

        A present block stores ``BOB_PLAN_SIZE`` exactly when it plans, so the
        reserved size answers without a column of its own. A request without a
        block never qualifies: a claim's planner is known only from its swarm.
        """
        from bob_sase.task_types import BOB_PLAN_SIZE

        return (
            self.mode == "research"
            and self.sase_block_digest is not None
            and self.effective_size == BOB_PLAN_SIZE
        )

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Request:
        return cls(
            request_id=row["request_id"],
            digest12=row["digest12"],
            anchor=row["anchor"],
            generation=row["generation"],
            block_id=row["block_id"],
            residence=row["residence"],
            intent_digest=row["intent_digest"],
            destination=Destination(row["project_key"], row["project_name"]),
            visibility=cast(Visibility, row["visibility"]),
            fingerprint=row["fingerprint"],
            budget_day=date.fromisoformat(row["budget_day"]),
            state=state_of(row["state"]),
            reason=row["reason"],
            held_from=maybe_state_of(row["held_from"]),
            held_since=maybe_when(row["held_since"]),
            bead_id=row["bead_id"],
            gate_request_id=row["gate_request_id"],
            launch_attempts=row["launch_attempts"],
            failure_count=row["failure_count"],
            created_at=when(row["created_at"]),
            state_since=when(row["state_since"]),
            updated_at=when(row["updated_at"]),
            gates_staged=row["gates_staged"],
            gate_state=row["gate_state"],
            launch_submitted_at=maybe_when(row["launch_submitted_at"]),
            launch_proc_id=row["launch_proc_id"],
            launch_acked_at=maybe_when(row["launch_acked_at"]),
            note_state=row["note_state"],
            note_reason=row["note_reason"],
            bead_settled=row["bead_settled"],
            enforced=bool(row["enforced"]),
            grant_state=row["grant_state"],
            granted_at=maybe_when(row["granted_at"]),
            redo_change_id=_maybe_column(row, "redo_change_id"),
            mode=_maybe_column(row, "mode", "direct") or "direct",
            lead_agent=_maybe_column(row, "lead_agent"),
            note_progress=_maybe_column(row, "note_progress"),
            report_artifact=_maybe_column(row, "report_artifact"),
            gate_notification_id=_maybe_column(row, "gate_notification_id"),
            note_gate_id=_maybe_column(row, "note_gate_id"),
            worker_agent=_maybe_column(row, "worker_agent"),
            worker_run=_maybe_column(row, "worker_run"),
            claim_source=_maybe_column(row, "claim_source", "intake") or "intake",
            plan_question=_maybe_column(row, "plan_question"),
            sase_block_digest=_maybe_column(row, "sase_block_digest"),
            requires_cmdsub_gate=bool(
                _maybe_column_int(row, "requires_cmdsub_gate", 0)
            ),
            bead_size=_maybe_column(row, "bead_size"),
            research_linker=bool(_maybe_column_int(row, "research_linker", 0)),
            mirror_digest=_maybe_column(row, "mirror_digest"),
            gate_only=bool(_maybe_column_int(row, "gate_only", 0)),
            links_recorded=bool(_maybe_column_int(row, "links_recorded", 0)),
            links_checked_at=maybe_when(_maybe_column(row, "links_checked_at")),
            cancel_seen_at=maybe_when(_maybe_column(row, "cancel_seen_at")),
            note_observed_at=maybe_when(_maybe_column(row, "note_observed_at")),
            note_facts=_maybe_column(row, "note_facts"),
            tag_arrived_at=maybe_when(_maybe_column(row, "tag_arrived_at")),
            withdrawn=bool(_maybe_column_int(row, "withdrawn")),
            admitted_at=maybe_when(_maybe_column(row, "admitted_at")),
            first_worker=_maybe_column(row, "first_worker"),
            swarm=_maybe_swarm(row),
            contributions_digest=_maybe_column(row, "contributions_digest"),
            contributions_open=bool(_maybe_column_int(row, "contributions_open")),
        )


def _maybe_swarm(row: sqlite3.Row) -> TaskSwarm | None:
    fingerprint = _maybe_column(row, "swarm_fingerprint")
    owner = _maybe_column(row, "swarm_owner")
    if fingerprint is None or owner is None:
        return None
    return TaskSwarm(
        fingerprint=fingerprint,
        owner=owner,
        agents=_maybe_column_int(row, "swarm_agents", 0),
        asks=bool(_maybe_column_int(row, "swarm_asks", 0)),
    )


@dataclass(frozen=True)
class LinkedTarget:
    """One linked task that a request's bead already has: a row, a link, or both."""

    locator: str
    #: The linked task's bead, once this bead links to it.
    bead_id: str | None = None
    #: The file on this bead that copies the linked task.
    file: str | None = None

    @property
    def block_id(self) -> str:
        """What a task keeps when it is archived or moved. Empty without one."""
        return self.locator.partition("#^")[2]


@dataclass(frozen=True)
class LiveText:
    """How far one bead's task text has been kept current with its Bob task (v15).

    ``checked_digest`` and ``writing_digest`` cover the task's lines and the notes above
    it, so any edit or move changes them. ``watch_digest`` is a digest of the text the
    bead would get.
    """

    request_id: str
    #: The renderer that wrote the text on the bead. ``None`` for a bead drafted
    #: before v15.
    renderer_version: int | None = None
    #: The task as it read when the bead last needed nothing, or could not have it.
    checked_digest: str | None = None
    checked_at: datetime | None = None
    #: The newest text that the bead lacks, and when it was first read.
    watch_digest: str | None = None
    watch_since: datetime | None = None
    #: When the bead first lacked something, whatever has changed since.
    unsent_since: datetime | None = None
    #: Set from just before a write until its commit is known to be published.
    writing_digest: str | None = None
    #: Texts written so far, and when the last one was.
    updates: int = 0
    updated_at: datetime | None = None
    #: Why the newest text could not go to the bead: a code, never text.
    reason: str | None = None
    reason_since: datetime | None = None
    #: When the task was first seen done, until it reads open again (v16).
    done_since: datetime | None = None
    #: Whether the task's ``sase`` block is not the one the run started with (v16).
    block_changed: bool = False
    #: How many changes the run returned without. ``None`` until that is known; then it
    #: never changes again (v16).
    missed: int | None = None

    @property
    def followed(self) -> bool:
        """Whether live updates ever looked at this bead."""
        return (self.checked_at or self.unsent_since) is not None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> LiveText:
        values = {name: row[name] for name in cls.__dataclass_fields__}
        values["block_changed"] = bool(values["block_changed"])
        for name in _LIVE_TIMES:
            values[name] = maybe_when(values[name])
        return cls(**values)

    def to_row(self) -> dict[str, str | int | None]:
        values: dict[str, str | int | None] = {}
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            values[name] = iso(value) if isinstance(value, datetime) else value
        return values


_LIVE_TIMES: Final = (
    "checked_at",
    "watch_since",
    "unsent_since",
    "updated_at",
    "reason_since",
    "done_since",
)


@dataclass(frozen=True)
class LiveNote:
    """One note that told a bead's agent what changed."""

    note_id: str
    sent_at: datetime
    #: It says that the task was marked done, and not what the task asks for (v16).
    done: bool = False
    #: When every agent that has to read it had read it (v16).
    read_at: datetime | None = None


@dataclass(frozen=True)
class LiveCopy:
    """The same note on the epic that the bead's plan became (v16)."""

    note_id: str
    epic_id: str
    #: The ID of the epic's note.
    copy_id: str


@dataclass(frozen=True)
class Reservation:
    """What :meth:`Ledger.reserve` did: a new generation, or the current one."""

    request: Request
    created: bool


@dataclass(frozen=True)
class Trip:
    """One automatic intake trip; active while ``cleared_at`` is unset."""

    id: int
    reason: str
    tripped_at: datetime
    cleared_at: datetime | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Trip:
        return cls(
            id=row["id"],
            reason=row["reason"],
            tripped_at=when(row["tripped_at"]),
            cleared_at=maybe_when(row["cleared_at"]),
        )


__all__ = [
    "CLAIM_SOURCES",
    "DB_FILE",
    "EXTERNAL_REF_PREFIX",
    "LOCK_FILE",
    "NEW_YORK",
    "BaselineEntry",
    "LinkedTarget",
    "LiveCopy",
    "LiveNote",
    "LiveText",
    "Observation",
    "ObservedLine",
    "Request",
    "Reservation",
    "Trip",
    "aware",
    "default_request_id",
    "iso",
    "ledger_path",
    "lock_path",
    "maybe_state_of",
    "maybe_when",
    "merged_facts",
    "new_york_day",
    "request_digest",
    "request_fingerprint",
    "state_of",
    "utc_now",
    "when",
]
