"""Logged runs: stop whatever is left of a run that a person filed, and say so.

``bob agents drop --log`` files a run in its task's Agent Log and stamps ``logged_at``
on the agent note. That asks the run's owner, the machine that dispatched it, to finish
the run. The next run on the task waits until the owner has stamped ``log_settled_at``.

This is the second half of the tick's first stage, after the canceled tasks
(:mod:`bob_sase.cancel`). It takes every logged run that is not settled, whatever state
the ledger has for it: ``review``, ``failed``, ``declined`` and ``dropped`` are over for
every other stage, but a failed run can have an open bead and agents that still work.
Logging is a person's explicit act, so nothing has to settle first.

1. **Stop.** An open bead closes ``canceled``, and SASE stops the agents behind it, as
   for a canceled task. A bead that was closed as done keeps its result. Then it is
   enough that none of the run's named agents is live.
2. **Settle.** The note reads ``dropped`` with the reason it had, and gets its second
   stamp. Its outcome, summary and evidence stay.
3. **End.** The ledger's request ends as ``dropped``.

Each tick repeats this from the start until all of it is done, so a tick that died
anywhere is finished by the next one. Every other stage leaves a logged run alone.

A run that this ledger does not know, as after a loss of the file, is settled from its
bead. If nobody finds that either, the run is not settled, and ``sase bob doctor`` names
it.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, Protocol

from bob_sase import fanout, sase_api
from bob_sase.cancel import CANCELING, FINISHED, STOP_SECONDS, CancelDesk
from bob_sase.enforcement import (
    legacy_research_clan_name,
    research_clan_from_lead,
    research_clan_name,
)
from bob_sase.errors import BobCommandError, BobSaseError
from bob_sase.harvest import (
    agent_matches_generation,
    child_plan_agents,
    read_issue_tree,
)
from bob_sase.intake import NotWriterError
from bob_sase.launch_gate import DROPPED_NOTE
from bob_sase.ledger import (
    EXTERNAL_REF_PREFIX,
    Ledger,
    LedgerError,
    LedgerState,
    Request,
    request_digest,
)
from bob_sase.models import AgentNote, UpdateResult
from bob_sase.sase_api import (
    CANCELED_RESOLUTION,
    Agents,
    BeadRecord,
    Beads,
    ResearchClanLookup,
    SaseTaskSwarms,
    TaskSwarmLookup,
)
from bob_sase.swarm_owner import is_live
from bob_sase.task_swarm import member_agents

S = LedgerState

#: Why the bead closes. Bead stores are public, so this never quotes the vault.
LOG_REASON: Final = "run logged in Bob"
#: Ledger ``meta``: the agent notes whose beads nobody finds, as a JSON list.
LOST_KEY: Final = "logged_lost"

LOG_COUNT_KEYS: Final = ("log_settled",)

#: The states that a settled run's request stays in. Bob logs no accepted run.
_ENDED: Final = frozenset({S.DROPPED, S.ACCEPTED})


class LogBob(Protocol):
    """The ``bob`` verbs this stage calls."""

    def owns_note(self, note: AgentNote) -> bool: ...

    def dispatch_update(
        self,
        *,
        agent: str,
        request: str,
        state: str,
        reason: str | None = None,
        for_bead: str | None = None,
        for_bead_state: str | None = None,
        log_settled: bool = False,
    ) -> UpdateResult: ...


@dataclass(frozen=True)
class _Run:
    """One logged run: its note, and its request if this ledger has that."""

    note: AgentNote
    request_id: str
    request: Request | None

    @property
    def is_due(self) -> bool:
        """Whether anything is left to do, also after a crash behind the note."""
        if self.note.log_settled_at is None:
            return True
        row = self.request
        return row is not None and (
            row.state not in _ENDED or row.bead_settled == CANCELING
        )

    @property
    def order(self) -> tuple[bool, str]:
        """A run that would not stop at once never keeps a new one waiting."""
        tried = self.request is not None and self.request.bead_settled == CANCELING
        return tried, self.note.logged_at or ""


@dataclass
class LogDesk:
    """The logged runs of one machine (the caller holds the ledger's lock)."""

    ledger: Ledger
    bob: LogBob
    beads: Beads
    agents: Agents
    #: It has read the agent notes already, and it knows when the stage's time is up.
    cancels: CancelDesk
    research_clan: ResearchClanLookup | None = None
    task_swarms: TaskSwarmLookup | None = None
    counts: Counter[str] = field(default_factory=Counter)

    def run(self) -> Mapping[str, int]:
        """One tick's pass; raises :class:`NotWriterError` on bob's pin."""
        try:
            notes = self.cancels.tasks.notes()
        except BobSaseError:
            self.counts["deferred"] += 1
            return dict(self.counts)
        requests = {row.request_id: row for row in self.ledger.requests()}
        due = [
            run
            for note in notes.values()
            if note.is_logged and note.origin == "dispatch" and note.request
            for run in [_Run(note, note.request, requests.get(note.request))]
            if run.is_due
        ]
        before = load_lost_runs(self.ledger)
        lost = set(before) & {run.note.stem for run in due}
        for run in sorted(due, key=lambda run: run.order):
            if self.cancels.monotonic() >= self.cancels.ends_at:
                self.cancels.keep_awake("out_of_time")
                break
            try:
                found = self._one(run)
            except NotWriterError:
                raise
            except (BobSaseError, LedgerError):
                self.counts["deferred"] += 1
                continue
            if found:
                lost.discard(run.note.stem)
            else:
                lost.add(run.note.stem)
        if lost != set(before):
            self.ledger.set_meta(LOST_KEY, json.dumps(sorted(lost)))
        return dict(self.counts)

    def _one(self, run: _Run) -> bool:
        """Bring one run closer to its end. False when nobody finds its bead."""
        if run.request is None:
            # Every machine sees the note, and only its owner may stop the run.
            if not self.bob.owns_note(run.note):
                return True
        elif run.request.bead_settled != CANCELING:
            # The short lane follows what has this mark.
            run = _Run(
                run.note,
                run.request_id,
                self._annotate(run.request, bead_settled=CANCELING),
            )
        found = self._find_bead(run)
        if found is None:
            self.counts["deferred"] += 1
            return False
        project, bead = found
        settled = self._stop(run, project, bead)
        if settled is None:
            return True
        if self._settle_note(run, project, bead):
            if run.request is not None:
                self._end(run.request, run.note, settled)
            self.counts["log_settled"] += 1
        return True

    # ------------------------------------------------------------------ #
    # The bead
    # ------------------------------------------------------------------ #

    def _find_bead(self, run: _Run) -> tuple[str, BeadRecord] | None:
        """The run's bead and its project."""
        row = run.request
        bead_id = (row.bead_id if row else None) or run.note.bead or run.note.stem
        if row is not None:
            bead = self.beads.bead(row.destination.key, bead_id)
            return None if bead is None else (row.destination.key, bead)
        # An ID alone can belong to a later bead. The request it was made for cannot.
        external_ref = f"{EXTERNAL_REF_PREFIX}{request_digest(run.request_id)}"
        for project in sorted(sase_api.bead_project_keys(bead_id)):
            bead = self.beads.bead(project, bead_id)
            if bead is not None and bead.external_ref == external_ref:
                return project, bead
        return None

    # ------------------------------------------------------------------ #
    # Stop
    # ------------------------------------------------------------------ #

    def _stop(self, run: _Run, project: str, bead: BeadRecord) -> str | None:
        """How the bead ended, once nothing is left of the run. ``None`` until then."""
        canceled = bead.resolution == CANCELED_RESOLUTION
        if not bead.is_closed or canceled:
            if self.cancels.sase.ready():
                work = self.cancels.sase.cancel(
                    project, bead.id, reason=LOG_REASON, seconds=STOP_SECONDS
                )
                if work is not None:
                    if not work.remaining:
                        return "closed"
                    self.counts["canceling"] += 1
                    return None
                # Its agent closed the bead first, so this copy of it is old.
                bead = self.beads.bead(project, bead.id) or bead
            elif not bead.is_closed:
                # This sase cannot stop anyone, and nobody may say that it did.
                self.counts["deferred"] += 1
                return None
        if not self._everyone_left(run, project, bead):
            return None
        return "closed" if canceled else FINISHED

    def _everyone_left(self, run: _Run, project: str, bead: BeadRecord) -> bool:
        """Whether none of the run's named agents is live. Unreadable means not yet."""
        rows = read_issue_tree(self.beads, project)
        if rows is None:
            self.counts["deferred"] += 1
            return False
        row = run.request
        names = self._names(run, bead) | child_plan_agents(rows, bead.id)
        if row is None or row.swarm is not None:
            swarm = (self.task_swarms or SaseTaskSwarms()).lookup(bead.id)
            if swarm is not None:
                if swarm.unreadable:
                    self.counts["deferred"] += 1
                    return False
                names |= member_agents(swarm)
        for name in sorted(names):
            lookup = self.agents.lookup(name)
            if lookup.unavailable:
                self.counts["deferred"] += 1
                return False
            if (
                row is not None
                and name == row.worker_agent
                and not agent_matches_generation(row, lookup.agent)
            ):
                continue  # Another run has the name now.
            if is_live(lookup):
                self.counts["canceling"] += 1
                return False
        return True

    def _names(self, run: _Run, bead: BeadRecord) -> set[str]:
        """The worker, whoever holds the bead, and every member of a swarm."""
        row = run.request
        owners = {bead.assignee}
        if row is not None:
            owners |= {row.worker_agent, row.lead_agent}
        names = {name.strip() for name in owners if name and name.strip()}
        if (row.mode if row is not None else run.note.mode) == "research":
            clans = {research_clan_from_lead(name, bead.id) for name in names}
            # Nothing may have recorded the owner.
            clans |= {research_clan_name(bead.id), legacy_research_clan_name(bead.id)}
            for clan in clans:
                names |= {
                    fanout.owner_of(clan, planner=False),
                    fanout.owner_of(clan, planner=True),
                }
                if self.research_clan is None:
                    continue
                found = self.research_clan.lookup_clan(clan)
                if found is not None:
                    names |= {found.lead_name, *found.researchers}
                    if found.linker_name:
                        names.add(found.linker_name)
        return names | {bead.id}

    # ------------------------------------------------------------------ #
    # Settle
    # ------------------------------------------------------------------ #

    def _settle_note(self, run: _Run, project: str, bead: BeadRecord) -> bool:
        """Stamp the note first: until it is written, the run is not over."""
        try:
            result = self.bob.dispatch_update(
                agent=run.note.stem,
                request=run.request_id,
                state=DROPPED_NOTE,
                reason=run.note.reason,
                log_settled=True,
                **self.cancels.named_bead_facts(project, bead.id),
            )
        except BobCommandError as exc:
            if exc.error_code == "not_writer":
                raise NotWriterError(exc.message, hint=exc.hint) from exc
            raise
        if result.raw.get("stale_run") is True:
            self.counts["deferred"] += 1
            return False
        self.counts["notes"] += 1
        return True

    def _end(self, request: Request, note: AgentNote, settled: str) -> None:
        if not request.is_terminal:
            request = self.cancels.withdraw_grant(request)
        # Before the last step, so that no other stage closes the bead for a Drop.
        request = self._annotate(
            request,
            bead_settled=settled,
            note_state=DROPPED_NOTE,
            note_reason=note.reason,
            note_gate_id=None,
        )
        if request.state not in _ENDED:
            self.ledger.transition(
                request.request_id,
                expect=request.state,
                to=S.DROPPED,
                reason=note.reason,
            )

    def _annotate(self, request: Request, **values: object) -> Request:
        return self.ledger.annotate(request.request_id, expect=request.state, **values)


def load_lost_runs(ledger: Ledger) -> tuple[str, ...]:
    """The logged runs whose beads the last pass did not find, for the doctor."""
    raw = ledger.get_meta(LOST_KEY)
    try:
        found = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        return ()
    return tuple(map(str, found)) if isinstance(found, list) else ()


__all__ = [
    "LOG_COUNT_KEYS",
    "LOG_REASON",
    "LOST_KEY",
    "LogBob",
    "LogDesk",
    "load_lost_runs",
]
