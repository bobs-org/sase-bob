"""Canceled tasks: cancel the bead, and let SASE stop whoever works for it.

This is the dispatch tick's first stage (:mod:`bob_sase.tick`). It runs on every
tick, whatever the intake switch says, and reads the task of every unfinished
request:

1. **Wait.** The status keys pass through ``[-]`` on their way to other states,
   and a sync can catch a task there. So a cancel counts only once the task still
   reads ``[-]`` after a vault sync that began at least :data:`SETTLE` after the
   first sighting. Until then the request launches nothing and no other stage
   decides anything about it. A task that reads open again, or that is missing,
   moved, or another machine's, was not canceled.
2. **Cancel.** The bead closes ``canceled``, with everything open below it, as the
   person's own cancel. SASE then stops the agents behind it.
3. **Drop.** Only when SASE says that nothing is left does the agent note read
   ``dropped`` and the request end. Until then each tick asks again, so a tick
   that died anywhere is finished by the next one.

A run that a person logged is none of this: :mod:`bob_sase.logged_runs` finishes those,
in the same stage and with the time that is left.

``[x]`` cancels nothing: before launch it drops the request as ever, and an agent
that runs may finish.

A person can also cancel the bead in SASE. Harvest asks :meth:`CancelDesk.follow`
about those, so that the stopped agents do not read as a failure.

With a sase that cannot stop a canceled bead's agents, all of this is off, and a
canceled task is handled like a done one. Calling the work canceled while its
agents carry on would be worse.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from typing import Final, Protocol

from bob_sase import preclaim
from bob_sase.draft import GONE_CODES
from bob_sase.errors import BobCommandError, BobSaseError, TaskCancelPendingError
from bob_sase.for_bead import bead_note_facts
from bob_sase.gateway import ForBeadSupport, detect_for_bead_support
from bob_sase.intake import NotWriterError
from bob_sase.launch_gate import (
    DROPPED_NOTE,
    journal_rows,
    lookup_owned_grant,
    read_admission_status,
)
from bob_sase.ledger import Ledger, LedgerError, LedgerState, Request
from bob_sase.ledger.rows import iso, when
from bob_sase.models import (
    CANCELED_LANE,
    CLOSED_LANES,
    AgentList,
    AgentNote,
    AgentRequest,
    RefuseResult,
    UpdateResult,
    owner_of,
)
from bob_sase.sase_api import (
    Admission,
    BeadCancels,
    Beads,
    CanceledWork,
    RunReads,
    SaseApiError,
    bead_attach_available,
)

S = LedgerState

#: How long after the first sighting the vault sync that confirms it must begin.
SETTLE: Final = timedelta(seconds=60)
#: Why the bead closes. Bead stores are public, so this never quotes the vault.
BEAD_REASON: Final = "task canceled in Bob"
#: What the agent note says, unless some work landed first.
TASK_CANCELED: Final = "task canceled"
BEAD_CANCELED: Final = "bead canceled"
#: ``bead_settled`` from the moment a cancel counts until nothing is left of it.
CANCELING: Final = "canceling"
#: ``bead_settled`` when the bead had been closed some other way by then. The
#: request then ends the way it would for a done task.
FINISHED: Final = "finished"
#: How long one request's agents get to stop, and when a tick begins no other.
#: Closing a child epic that was created too late takes SASE 20 seconds.
STOP_SECONDS: Final = 25.0
STAGE_SECONDS: Final = 60.0
#: How long a stop may take before the doctor names it.
SLOW_STOP: Final = timedelta(minutes=15)
#: Ledger ``meta``: when each request that reads :data:`CANCELING` was first seen so.
STOPS_KEY: Final = "canceling_since"
#: Ledger ``meta``: the launched runs that work on no other bead, as the last full scan
#: read them (:func:`load_unlinked`).
UNLINKED_KEY: Final = "unlinked_runs"

#: One run: its request, its project, and its own bead.
RunKey = tuple[str, str, str]

CANCEL_COUNT_KEYS: Final = ("cancel_seen", "canceling", "canceled")


class CancelBob(Protocol):
    """The ``bob`` verbs this stage calls."""

    def list_agents(self) -> AgentList: ...

    def request_for_task(self, locator: str) -> AgentRequest: ...

    def vault_synced_at(self) -> datetime | None: ...

    def refuse(self, *, task: str, clear: bool) -> RefuseResult: ...

    def dispatch_update(
        self,
        *,
        agent: str,
        request: str,
        state: str,
        reason: str | None = None,
        progress: str | None = None,
        gate_id: str | None = None,
        for_bead: str | None = None,
        for_bead_state: str | None = None,
    ) -> UpdateResult: ...


@dataclass
class TaskReads:
    """The task of each open request, as one tick read it.

    This stage reads them all, and the update stage after it asks for the same ones
    (:mod:`bob_sase.live_updates`), so Bob answers once.
    """

    bob: CancelBob
    reads: RunReads | None = None
    #: When the last finished sync began. Every task here was read after that.
    synced_at: datetime | None = None
    _begun: bool = False
    _notes: Mapping[str, AgentNote] | None = None
    _lines: dict[str, AgentRequest | BobCommandError] = field(default_factory=dict)

    def begin(self, *, synced: bool) -> None:
        """Call before reading any task. ``synced`` asks Bob about its last sync.

        The first call of a tick decides: a later answer could name a sync that some
        of the tasks were read before.
        """
        if not self._begun:
            self._begun = True
            self.synced_at = self.bob.vault_synced_at() if synced else None

    def notes(self) -> Mapping[str, AgentNote]:
        """Every agent note by its stem."""
        if self._notes is None:
            listed = self.bob.list_agents()
            if listed.warnings and self.reads is not None:
                self.reads.keep_awake("bob_warnings")
            self._notes = {note.stem: note for note in listed.agents}
        return self._notes

    def note(self, request: Request) -> AgentNote | None:
        """The request's agent note, if it has one."""
        return self.notes().get(request.bead_id or "")

    def line(self, request: Request, *, again: bool = False) -> AgentRequest:
        """The request's task, wherever it is now.

        Asks through the agent note, whose link bob updates when the task moves.
        ``again`` reads it anew.
        """
        found = None if again else self._lines.get(request.request_id)
        if found is None:
            note = self.note(request)
            locator = (None if note is None else note.task) or request.anchor
            try:
                found = self.bob.request_for_task(locator)
            except BobCommandError as exc:
                found = exc
            self._lines[request.request_id] = found
        if isinstance(found, BobCommandError):
            raise found
        return found


@dataclass
class CancelDesk:
    """Canceled tasks and beads over one ledger (the caller holds the lock)."""

    ledger: Ledger
    bob: CancelBob
    sase: BeadCancels
    admission: Admission | None = None
    beads: Beads | None = None
    monotonic: Callable[[], float] = time.monotonic
    counts: Counter[str] = field(default_factory=Counter)
    #: What the run has read, which also says whether the next tick may rest.
    reads: RunReads | None = None
    #: Whether to take the last full scan's word for runs without a link. Only the short
    #: lane does, because reading their beads can open every project's store.
    trust_unlinked: bool = False
    #: Whether the update stage needs to know about the last sync, too.
    ask_sync: Callable[[], bool] = lambda: False
    #: What :meth:`run` read, for the stages after this one.
    tasks: TaskReads = field(init=False)
    #: When this tick's stage begins no other request.
    ends_at: float = field(default=0.0, init=False)
    #: The runs known to work on no other bead: from the last full scan, or this one's.
    _unlinked: set[RunKey] = field(default_factory=set, init=False)

    def __post_init__(self) -> None:
        self.tasks = TaskReads(self.bob, self.reads)

    @cached_property
    def _sees_links(self) -> bool:
        """Whether this sase knows ``works_on``, so that its absence says something."""
        return bead_attach_available()

    @cached_property
    def for_bead_support(self) -> ForBeadSupport:
        """Share the update help probe with harvest for this tick."""
        return detect_for_bead_support(self.bob)

    # ------------------------------------------------------------------ #
    # What the other stages ask
    # ------------------------------------------------------------------ #

    def waits(self, request: Request) -> bool:
        """Whether a cancel of this request's task is waiting or under way.

        Nothing may launch for it then, and no other stage may settle it.
        """
        return request.cancel_seen_at is not None and self.decides(request)

    def finishing(self, request: Request) -> bool:
        """Whether the cancel counts already, so only this stage may act on it."""
        return request.bead_settled == CANCELING and self.waits(request)

    def undecided(self, request: Request, line: AgentRequest) -> bool:
        """Whether ``line`` reads canceled and this stage has yet to decide on it."""
        return line.lane == CANCELED_LANE and self.decides(request)

    def check(self, request: Request, line: AgentRequest) -> None:
        """Raise :class:`TaskCancelPendingError` while ``line`` is undecided."""
        if self.undecided(request, line):
            raise TaskCancelPendingError

    def decides(self, request: Request) -> bool:
        """Whether a cancel of this request's task is for this stage to settle."""
        return (
            not request.is_terminal
            and request.bead_settled != FINISHED
            and self.sase.ready()
        )

    def logged(self, request: Request) -> bool:
        """Whether a person has filed the run, so that every stage leaves it alone."""
        note = self.tasks.note(request)
        return note is not None and note.is_logged

    def follow(self, request: Request) -> bool:
        """Retire ``request`` if a person canceled its bead in SASE.

        False when nobody did. While some of its agents are left, the note stays
        as it is.
        """
        if request.bead_id is None or not self.sase.ready():
            return False
        work = self.sase.inspect(request.destination.key, request.bead_id)
        if work is None:
            return False
        if not work.remaining:
            self._drop(request, _reason(work, BEAD_CANCELED))
        else:
            # Neither the request nor the counts say that something is left to stop.
            self.keep_awake("agents_stopping")
        return True

    def keep_awake(self, why: str) -> None:
        """Say that the next tick may not rest (:mod:`bob_sase.rest`)."""
        if self.reads is not None:
            self.reads.keep_awake(why)

    # ------------------------------------------------------------------ #
    # The tick stage
    # ------------------------------------------------------------------ #

    def run(self) -> Mapping[str, int]:
        """One tick's pass; raises :class:`NotWriterError` on bob's pin."""
        self.ends_at = self.monotonic() + STAGE_SECONDS
        requests = [
            request
            for request in self.ledger.requests()
            if not request.is_terminal
            # An interrupted attach belongs to the claiming worker until LAUNCHED.
            and (request.claim_source == "intake" or request.state is S.LAUNCHED)
        ]
        if not requests or not self.sase.ready():
            return dict(self.counts)
        self.tasks = TaskReads(self.bob, self.reads)
        self.tasks.begin(
            synced=any(request.cancel_seen_at for request in requests)
            or self.ask_sync()
        )
        tasks_available = True
        try:
            requests = [item for item in requests if not self.logged(item)]
        except BobSaseError:
            self.counts["deferred"] += 1
            # SASE can still stop a run even if Bob cannot list the notes.
            tasks_available = False
        before = load_unlinked(self.ledger)
        self._unlinked = set(before) if self.trust_unlinked else set()
        # Cancels under way come last: a slow one never keeps a new one waiting.
        waiting = sorted(requests, key=self.finishing)
        for number, request in enumerate(waiting):
            if self.monotonic() >= self.ends_at:
                self.keep_awake("out_of_time")
                # A link never changes, so what was known of the rest still holds.
                self._unlinked |= before & {_run_key(row) for row in waiting[number:]}
                break
            try:
                self._one(request, tasks_available=tasks_available)
            except NotWriterError:
                raise
            except (BobSaseError, LedgerError):
                self.counts["deferred"] += 1
        if not self.trust_unlinked and self._unlinked != before:
            runs = json.dumps(sorted(self._unlinked))
            self.ledger.set_meta(UNLINKED_KEY, runs)
        return dict(self.counts)

    def _one(self, request: Request, *, tasks_available: bool) -> None:
        named = None if self._works_on_nothing(request) else self._named_cancel(request)
        if named is not None:
            # SASE's close is already settled. Persist the stop before doing
            # anything that might fail, just as for a confirmed task cancel.
            if not self.finishing(request):
                request = self._annotate(
                    request, cancel_seen_at=self.ledger.now(), bead_settled=CANCELING
                )
            self._finish(request, named)
            return
        if self.finishing(request):
            self._finish(request)
            return
        if not tasks_available:
            return
        canceled = self._reads_canceled(request)
        if canceled is None:
            return
        finished = request.bead_settled == FINISHED
        if not canceled:
            if finished:
                request = self._annotate(request, bead_settled=None)
            if request.cancel_seen_at is not None:
                self._annotate(request, cancel_seen_at=None)
            return
        if finished:
            return
        if request.cancel_seen_at is None:
            request = self._annotate(request, cancel_seen_at=self.ledger.now())
            self.counts["cancel_seen"] += 1
        elif (
            self.tasks.synced_at is not None
            and self.tasks.synced_at >= request.cancel_seen_at + SETTLE
        ):
            self._finish(self._annotate(request, bead_settled=CANCELING))
            return
        self.withdraw_grant(request)

    def _works_on_nothing(self, request: Request) -> bool:
        """Whether the last full scan already settled :meth:`_named_cancel` for it.

        Only for a launched run that nobody is stopping. A stop under way needs the
        bead again, for the reason that it began with.
        """
        return (
            self.trust_unlinked
            and request.state is S.LAUNCHED
            and request.cancel_seen_at is None
            and request.bead_settled != CANCELING
            and _run_key(request) in self._unlinked
        )

    def _named_cancel(self, request: Request) -> str | None:
        """A person's stop order on the bead this run works on, including keep."""
        if self.beads is None or request.bead_id is None:
            return None
        project = request.destination.key
        run = self.beads.bead(project, request.bead_id)
        if (
            run is None
            or run.id != request.bead_id
            or run.external_ref != request.external_ref
        ):
            return None
        if run.works_on is None:
            if request.state is S.LAUNCHED and self._sees_links:
                self._unlinked.add(_run_key(request))
            return None
        target = run.works_on.bead_id
        reason = f"{target} was canceled"
        if run.is_closed:
            # A previous attempt may have closed the run but not stopped
            # all its agents yet. A completed run still goes to review.
            return (
                reason
                if self.finishing(request) and run.close_reason == reason
                else None
            )
        return reason if self.sase.target_canceled(project, target) else None

    def _reads_canceled(self, request: Request) -> bool | None:
        """Whether the task reads canceled now; ``None`` when bob cannot say."""
        try:
            line = self.tasks.line(request)
        except BobCommandError as exc:
            if exc.error_code in GONE_CODES:
                return False
            self.counts["deferred"] += 1
            return None
        return owner_of(line).owned and line.lane == CANCELED_LANE

    # ------------------------------------------------------------------ #
    # The cancel
    # ------------------------------------------------------------------ #

    def _finish(self, request: Request, named_reason: str | None = None) -> None:
        """Cancel the bead, stop its agents, and drop the request once all is done."""
        work: CanceledWork | None = None
        found = None
        line = None
        bead_id = request.bead_id
        if request.awaits_claim:
            if self.beads is None:
                self.counts["deferred"] += 1
                return
            try:
                line = self.tasks.line(request, again=True)
            except BobCommandError as exc:
                if exc.error_code not in GONE_CODES:
                    raise
                line = None
            found = preclaim.recover(
                self.ledger, self.bob, self.beads, request, line, canceling=True
            )
            if found.linked:
                request = preclaim.record_claim(self.ledger, request)
                found = None
            else:
                bead_id = found.bead_id
        if bead_id is not None:
            work = self.sase.cancel(
                request.destination.key,
                bead_id,
                reason=named_reason or BEAD_REASON,
                seconds=STOP_SECONDS,
                withdrawal=request if found else None,
            )
            if work is None:
                # Its agent closed the bead first. Harvest says how that ended.
                self._annotate(request, bead_settled=FINISHED)
                return
            if work.remaining:
                self.counts["canceling"] += 1
                return
        reason = _reason(work, named_reason or TASK_CANCELED)
        if found:
            intent = None
            if line and line.lane not in CLOSED_LANES and owner_of(line).owned:
                # The task may have reopened while the confirmed stop retried.
                self.bob.refuse(task=line.locator, clear=True)
                if line.mode:
                    intent = line.intent_digest
            found.withdraw(
                self.ledger, request, reason, intent=intent, closed=bead_id is not None
            )
            self.counts["withdrawn"] += 1
            self.counts["canceled"] += 1
            return
        self._drop(self.withdraw_grant(request), reason)

    def _drop(self, request: Request, reason: str) -> None:
        """Write the note first: until it is written, the request stays open."""
        if request.has_note and not self._write_dropped(request, reason):
            return
        dropped = self.ledger.transition(
            request.request_id, expect=request.state, to=S.DROPPED, reason=reason
        )
        if dropped.bead_id is not None:
            self._annotate(dropped, bead_settled="closed")
        self.counts["canceled"] += 1

    def _write_dropped(self, request: Request, reason: str) -> bool:
        assert request.bead_id is not None
        fields: dict[str, str] = {}
        if request.note_progress:
            fields["progress"] = ""
        if request.note_gate_id:
            fields["gate_id"] = ""
        fields.update(self.named_bead_facts(request.destination.key, request.bead_id))
        try:
            result = self.bob.dispatch_update(
                agent=request.bead_id,
                request=request.request_id,
                state=DROPPED_NOTE,
                reason=reason,
                **fields,
            )
        except BobCommandError as exc:
            if exc.error_code == "not_writer":
                raise NotWriterError(exc.message, hint=exc.hint) from exc
            if exc.error_code == "agent_note_missing":
                return True
            raise
        if result.raw.get("stale_run") is True:
            self.counts["deferred"] += 1
            return False
        self._annotate(
            request,
            note_state=DROPPED_NOTE,
            note_reason=reason,
            note_progress=None,
            note_gate_id=None,
        )
        self.counts["notes"] += 1
        return True

    def named_bead_facts(self, project: str, bead_id: str) -> Mapping[str, str]:
        """What the note says about the bead that an ended run worked on, if any."""
        run = None if self.beads is None else self.beads.bead(project, bead_id)
        if not (run and run.works_on and self.for_bead_support.flags):
            return {}
        assert self.beads is not None
        return bead_note_facts(
            self.beads,
            project,
            run,
            ended=True,
            supports_closed_elsewhere=self.for_bead_support.closed_elsewhere,
        )

    def withdraw_grant(self, request: Request) -> Request:
        """Take back a launch approval that nothing has used yet.

        SASE launches approved beads by itself, also while a cancel is waiting. A
        launch that is on its way cannot be taken back; the cancel stops it.
        """
        if (
            self.admission is None
            or request.grant_state in (None, "revoked", "retired")
            or request.state is S.LAUNCHED
            or request.acknowledged
        ):
            return request
        grants, _reservations, issue = journal_rows(
            read_admission_status(self.admission)
        )
        grant = None if issue else lookup_owned_grant(request, grants).row
        if grant is None or grant.get("state") not in ("granted", "admitted"):
            return request
        try:
            revoked = self.admission.revoke(request.destination.key, request.request_id)
        except SaseApiError:
            return request
        if revoked.get("state") != "revoked":
            return request
        self.counts["revoked"] += 1
        return self._annotate(request, grant_state="revoked")

    def _annotate(self, request: Request, **values: object) -> Request:
        return self.ledger.annotate(request.request_id, expect=request.state, **values)


def _run_key(request: Request) -> RunKey:
    return request.request_id, request.destination.key, request.bead_id or ""


def load_unlinked(ledger: Ledger) -> frozenset[RunKey]:
    """The launched runs whose beads named no other one at the last full scan.

    A run gets that link when it is created or never, so the answer does not age. It is
    no decision about a cancel. Whatever cannot be read here is looked up as usual.
    """
    try:
        rows = json.loads(ledger.get_meta(UNLINKED_KEY) or "[]")
        found = [(request_id, project, run) for request_id, project, run in rows]
    except (ValueError, TypeError):
        return frozenset()
    if not all(isinstance(part, str) for row in found for part in row):
        return frozenset()
    return frozenset(found)


@dataclass(frozen=True)
class Stop:
    """A canceled or logged run that something still keeps from ending."""

    #: Its bead, or its request while it has none.
    name: str
    since: datetime


def record_stops(ledger: Ledger) -> None:
    """Remember when each stop under way was first seen.

    No column of the request says that: every other write moves ``updated_at``, and a
    logged run may have no ``cancel_seen_at``.
    """
    before = _stop_times(ledger)
    now = ledger.now()
    after = {
        request.request_id: before.get(request.request_id, now)
        for request in ledger.requests()
        if request.bead_settled == CANCELING
    }
    if after != before:
        times = {request_id: iso(since) for request_id, since in after.items()}
        ledger.set_meta(STOPS_KEY, json.dumps(times, sort_keys=True))


def slow_stops(ledger: Ledger) -> tuple[Stop, ...]:
    """The stops that take longer than :data:`SLOW_STOP`, the oldest first."""
    times, now = _stop_times(ledger), ledger.now()
    found = [
        Stop(request.bead_id or request.request_id, times[request.request_id])
        for request in ledger.requests()
        if request.bead_settled == CANCELING and request.request_id in times
    ]
    slow = [stop for stop in found if now - stop.since > SLOW_STOP]
    return tuple(sorted(slow, key=lambda stop: (stop.since, stop.name)))


def _stop_times(ledger: Ledger) -> dict[str, datetime]:
    try:
        found = json.loads(ledger.get_meta(STOPS_KEY) or "{}")
        return {str(key): when(since) for key, since in found.items()}
    except (ValueError, TypeError, AttributeError):
        return {}


def _reason(work: CanceledWork | None, canceled: str) -> str:
    """What the note says: that it was canceled, or what landed in spite of that."""
    commits = 0 if work is None else work.commits
    if not commits:
        return canceled
    return f"{commits} commit{'' if commits == 1 else 's'} landed"


__all__ = [
    "BEAD_CANCELED",
    "BEAD_REASON",
    "CANCELING",
    "CANCEL_COUNT_KEYS",
    "FINISHED",
    "SETTLE",
    "SLOW_STOP",
    "STAGE_SECONDS",
    "STOPS_KEY",
    "STOP_SECONDS",
    "TASK_CANCELED",
    "UNLINKED_KEY",
    "CancelBob",
    "CancelDesk",
    "Stop",
    "TaskReads",
    "load_unlinked",
    "record_stops",
    "slow_stops",
]
