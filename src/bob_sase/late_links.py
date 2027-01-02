"""Links that a Bob task gains after its bead was drafted.

Most links on a dispatched task arrive later. So harvest reads each task again, once an
hour, until three days after its run ended. It adds what the bead lacks, and it never
edits or removes anything:

- A linked task that has a bead becomes a bead link at once. No agent has to read one.
- A linked task without a bead waits while the agent runs, because a new note would
  make that agent stop and read it. Before or after the run it goes into one note, with
  files for tasks with content or outgoing links.

The privacy rule, the rows, and the files are the ones a draft uses
(:mod:`bob_sase.linked_tasks`). The ledger remembers what each bead has, so a store is
opened only when there is something to add.

One pass can take several ticks. The tick holds the ledger lock, so a tick stops after
:data:`CHECK_SECONDS` and the next one goes on from there. Nothing here holds or fails a
request, and every result is a count.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, Protocol, cast

from bob_sase.config import BobSaseConfig
from bob_sase.draft import _draft_links
from bob_sase.errors import BobCommandError, BobSaseError
from bob_sase.intake import Directory
from bob_sase.ledger import Ledger, LedgerState, LinkedTarget, Request
from bob_sase.ledger.rows import iso
from bob_sase.linked_reports import Authors
from bob_sase.linked_section import REPORT_RULE, late_note, note_row, task_row
from bob_sase.linked_tasks import (
    LINKED_TASK_LIMIT,
    LinkedTaskFinder,
    LinkedTasks,
    TaskLink,
    TimeBudget,
    task_links,
)
from bob_sase.linked_walk import walk_copies
from bob_sase.models import AgentList, AgentNote, AgentRequest
from bob_sase.sase_api import Beads, LateLinks, SaseApiError
from bob_sase.sase_client import SaseProject
from bob_sase.store import (
    CopyPlan,
    Uploader,
    beads_store_fresh,
    host_uploader_for,
    owner_authorizes_public,
    upload_copies,
)

S = LedgerState

#: How often each task is read again, and for how long after its run ended.
CHECK_EVERY: Final = timedelta(hours=1)
WATCH_AFTER_END: Final = timedelta(days=3)
#: Seconds one tick may spend here.
CHECK_SECONDS: Final = 30.0
#: Meta key for the last pass (counts and times only).
LATE_CHECK_KEY: Final = "late_links"
#: Counts a tick reports.
LATE_COUNT_KEYS: Final = ("late_links", "late_notes", "late_failed")

#: Where a request's run stands: not begun, under way, or over.
Phase = Literal["waiting", "running", "ended"]
#: What became of one bead: read, no longer watched, or out of time.
_Outcome = Literal["checked", "over", "cut"]

_ADDRESS: Final = re.compile(
    r"(?:\[\[)?([^\[\]|#]+?)(?:\.md)?#\^([^\[\]|]+?)(?:\|[^\]]*)?(?:\]\])?"
)


class LateBob(Protocol):
    """The ``bob`` reads the check makes. It writes nothing to the vault."""

    def list_agents(self) -> AgentList: ...

    def show_agent(self, stem: str) -> AgentNote: ...

    def request_for_task(self, locator: str) -> AgentRequest: ...


class Deadline(TimeBudget):
    """A budget that all time counts against, from the moment it is made."""

    def __init__(self, seconds: float, clock: Callable[[], float]) -> None:
        super().__init__(seconds, clock)
        self._end = clock() + seconds

    @property
    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())


@dataclass(frozen=True)
class LateCheck:
    """One pass over the watched beads, in counts only."""

    started_at: datetime
    #: ``None`` while beads are left for the next tick.
    finished_at: datetime | None = None
    watched: int = 0
    links: int = 0
    notes: int = 0
    #: Links and notes that were not written, and tasks that could not be read. The
    #: next pass tries each again.
    failed: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "started_at": iso(self.started_at),
            "finished_at": None if self.finished_at is None else iso(self.finished_at),
            "watched": self.watched,
            "links": self.links,
            "notes": self.notes,
            "failed": self.failed,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> LateCheck:
        finished = data["finished_at"]
        return cls(
            datetime.fromisoformat(data["started_at"]),
            None if finished is None else datetime.fromisoformat(finished),
            *(int(data[key]) for key in ("watched", "links", "notes", "failed")),
        )


def load_late_check(ledger: Ledger) -> LateCheck | None:
    """The last pass, finished or not. ``None`` before the first one."""
    raw = ledger.get_meta(LATE_CHECK_KEY)
    try:
        return None if raw is None else LateCheck.from_json(json.loads(raw))
    except (KeyError, TypeError, ValueError):
        return None


def due_check(ledger: Ledger, config: BobSaseConfig) -> LateCheck | None:
    """The pass to start or to go on with now, or ``None`` when none is due."""
    if not config.linked_tasks.enabled:
        return None
    now = ledger.now()
    check = load_late_check(ledger)
    if check is None or (
        check.finished_at is not None and now - check.started_at >= CHECK_EVERY
    ):
        return LateCheck(now)
    return check if check.finished_at is None else None


def run_late_check(
    *,
    ledger: Ledger,
    bob: LateBob,
    directory: Directory,
    config: BobSaseConfig,
    beads: Beads,
    image_uploader: object | None = None,
    clock: Callable[[], float] = time.monotonic,
    others_may_write: Callable[[], AbstractContextManager[None]] = nullcontext,
    within: TimeBudget | None = None,
) -> dict[str, int]:
    """Start the hourly pass when it is due, or go on with one that ran out of time.

    ``others_may_write`` lends out the ledger lock. It is entered before each bead.
    ``within`` is the time that the whole tick has left.
    """
    check = due_check(ledger, config)
    if check is None:
        return {}
    try:
        notes = {note.stem: note for note in bob.list_agents().agents}
    except BobSaseError:
        # Without the agent notes nothing can be checked. The next tick asks again.
        return {"deferred": 1}
    seconds = CHECK_SECONDS if within is None else min(CHECK_SECONDS, within.remaining)
    deadline = Deadline(seconds, clock)
    done = _Pass(
        ledger=ledger,
        bob=bob,
        directory=directory,
        config=config,
        beads=beads,
        image_uploader=image_uploader,
        notes=notes,
        deadline=deadline,
        finder=LinkedTaskFinder(
            bob=bob,
            directory=directory,
            config=config,
            ledger=ledger,
            beads=beads,
            agents=notes.values(),
            clock=clock,
            gathering=deadline,
        ),
        check=check,
        others_may_write=others_may_write,
    ).run()
    return {
        "late_links": done.links - check.links,
        "late_notes": done.notes - check.notes,
        "late_failed": done.failed - check.failed,
    }


@dataclass
class _Pass:
    """One tick's share of a pass."""

    ledger: Ledger
    bob: LateBob
    directory: Directory
    config: BobSaseConfig
    beads: Beads
    image_uploader: object | None
    notes: Mapping[str, AgentNote]
    deadline: Deadline
    finder: LinkedTaskFinder
    check: LateCheck
    others_may_write: Callable[[], AbstractContextManager[None]] = nullcontext
    _audiences: dict[str, str] = field(default_factory=dict)

    def run(self) -> LateCheck:
        # Saved first, so a crash resumes this pass instead of starting another.
        self._save()
        first = finished = True
        for request, note in self._due():
            if self.deadline.spent:
                finished = False
                break
            with self.others_may_write():
                pass
            if self.deadline.spent:  # the wait for the lock took it all
                finished = False
                break
            now = self.ledger.request(request.request_id)
            if now is None or _is_over(now):
                continue
            request = now
            try:
                outcome = self._check(request, note, first=first)
            except Exception:
                # One bad task, answer, or store never keeps the rest waiting.
                self._count(failed=1)
                outcome = "checked"
            if outcome == "cut":
                finished = False
                break
            self.ledger.mark_links_checked(request.request_id)
            self._count(watched=int(outcome == "checked"))
            first = False
        if finished:
            self.check = replace(self.check, finished_at=self.ledger.now())
        self._save()
        return self.check

    def _due(self) -> list[tuple[Request, AgentNote]]:
        """Each claimed bead this pass has not read yet, with its agent note.

        Dropped and logged requests are left out, and so are canceled tasks and runs
        that ended long ago. A run ends before its note says so, so the note alone
        settles most of those.
        """
        due = []
        for request in self.ledger.requests():
            note = self.notes.get(request.bead_id or "")
            if (
                note is None
                or note.bead != request.bead_id
                or note.state == "dropped"
                or note.is_logged
                or _is_over(request)
                or (request.is_terminal and self._too_old(_settled_at(request, note)))
                or (
                    request.links_checked_at is not None
                    and request.links_checked_at >= self.check.started_at
                )
            ):
                continue
            due.append((request, note))
        return due

    def _too_old(self, ended: datetime) -> bool:
        return self.ledger.now() - ended > WATCH_AFTER_END

    def _count(self, **more: int) -> None:
        self.check = replace(
            self.check,
            **{key: getattr(self.check, key) + n for key, n in more.items()},
        )

    def _save(self) -> None:
        self.ledger.set_meta(LATE_CHECK_KEY, json.dumps(self.check.to_json()))

    # ------------------------------------------------------------------ #
    # One bead
    # ------------------------------------------------------------------ #

    def _check(self, request: Request, note: AgentNote, *, first: bool) -> _Outcome:
        """Add what this bead lacks.

        A bead whose reading runs out of time is left for the next tick, which gives it
        a whole budget. The ``first`` one of a tick has had that, so it takes what it
        got, or it would keep every later bead waiting.
        """
        phase = self._phase(request, note)
        line = None if phase is None else self._task(note)
        if phase is None or line is None:
            return "over"
        links = self._news(request, line, phase)
        if links:
            project = next(
                (
                    item
                    for item in self.directory.projects()
                    if item.key == request.destination.key
                ),
                None,
            )
            if project is None:
                self._count(failed=1)
                return "checked"
            found = self.finder.read(
                links,
                project=project,
                visibility=request.visibility,
                authors=Authors.for_request(request),
            )
            if self.deadline.spent and not first:
                return "cut"
            # The freshly read task may have gained or lost a bead since the
            # referring task was read. Apply the same rules to the current bead.
            current = tuple(
                task
                for task in found.tasks
                if _wanted(request, phase, links[task.link], task.bead_id)
            )
            if current or found.notes:
                self._add(
                    request,
                    project,
                    replace(found, tasks=current),
                    phase,
                    line.locator,
                    links,
                )
        return "checked"

    def _phase(self, request: Request, note: AgentNote) -> Phase | None:
        """Where the run stands, or ``None`` once it ended too long ago."""
        if request.is_terminal:
            # `bob agents list` does not say when the run ended.
            ended = _instant(self.bob.show_agent(note.stem).ended_at)
            old = self._too_old(ended or _settled_at(request, note))
            return None if old else "ended"
        started = (
            request.state is S.LAUNCHED
            or request.launch_submitted_at is not None
            # A claim's worker was running before the bead was.
            or request.claim_source != "intake"
            or note.state == "running"
        )
        return "running" if started else "waiting"

    def _task(self, note: AgentNote) -> AgentRequest | None:
        """The bead's task where it is now, or ``None`` when it is gone.

        Bob moves the note's address when it archives the task, but it has missed some,
        so the archive is asked as well.
        """
        if note.task is None:
            return None
        for address in (note.task, archived_address(note.task)):
            if address is None:
                continue
            try:
                return self.bob.request_for_task(address)
            except BobCommandError as exc:
                if exc.error_code != "task_not_found":
                    raise
        return None

    def _news(
        self, request: Request, line: AgentRequest, phase: Phase
    ) -> dict[TaskLink, LinkedTarget | None]:
        """Each candidate link and what the bead already has for that task.

        A linked task keeps its block ID when it is archived or moved. So one that is
        new here, with the ID of one that is gone, is that same task.
        """
        links = task_links(line, authors=Authors.for_request(request))
        here = {link.key for link in links}
        known = {
            target.locator: target
            for target in self.ledger.linked_targets(request.request_id)
        }
        gone = {
            target.block_id: target
            for target in known.values()
            if target.block_id and target.locator not in here
        }
        room = LINKED_TASK_LIMIT - len(known)
        news = {}
        for link in links:
            locator = link.key
            if not locator or (link.target.report and phase == "running"):
                continue
            target = known.get(locator)
            if target is None and link.target.report and link.target.locator in known:
                # A draft made with an older Bob only knew the reading task.
                target = known[link.target.locator]
                self.ledger.move_linked_target(
                    request.request_id, target.locator, locator
                )
            if target is None:
                target = gone.pop(LinkedTarget(locator).block_id, None)
                if target is not None:
                    self.ledger.move_linked_target(
                        request.request_id, target.locator, locator
                    )
            bead = (
                self.finder.bead_of(link.target) if link.target.kind == "task" else None
            )
            if not _wanted(request, phase, target, bead):
                continue
            if target is None:
                if room <= 0:
                    continue
                room -= 1
            news[link] = target
        return news

    def _add(
        self,
        request: Request,
        project: SaseProject,
        found: LinkedTasks,
        phase: Phase,
        owner: str,
        candidates: Mapping[TaskLink, LinkedTarget | None],
    ) -> None:
        """Write the links and the note, then remember what the bead has now."""
        found = walk_copies(
            found,
            finder=self.finder,
            owner=owner,
            direct_reads=len(candidates),
            project=project,
            visibility=request.visibility,
            existing=[
                target.file
                for target in self.ledger.linked_targets(request.request_id)
                if target.file is not None
            ],
        )
        links = _draft_links(found)
        rows = tuple(
            task
            for task in found.tasks
            if (
                task.bead_id is None
                or (
                    task.report_facts
                    and candidates[task.link] is None
                    and request.links_recorded
                )
            )
            and task_row(task) is not None
        )
        notes = tuple(note for note in found.notes if note_row(note))
        shown = LinkedTasks(rows, notes)
        if not links and not rows and not notes:
            return
        audience = self._audience(request, project)
        if audience is None:
            self._count(failed=len(links) + bool(rows or notes))
            return
        wires = self._copies(project, found, audience) if rows else {}
        files = {locator: str(wire["name"]) for locator, wire in wires.items()}
        reading_rule = False
        if any(item.report_facts for item in shown.items):
            bead = self.beads.bead(project.key, cast(str, request.bead_id))
            reading_rule = bead is None or REPORT_RULE not in bead.description
        late = LateLinks(
            links=links,
            note=late_note(
                self.finder.with_plans(rows, project, public=found.public),
                files,
                notes=notes,
                reading_rule=reading_rule,
            ),
            attachments=tuple(wires.values()),
            before_run=phase == "waiting",
        )
        try:
            result = self.beads.add_late_links(
                project.key, cast(str, request.bead_id), late
            )
        except SaseApiError:
            self._count(failed=len(links) + bool(rows or notes))
            return
        self._count(
            links=result.links_added, notes=result.notes_added, failed=result.failed
        )
        has = [
            LinkedTarget(task.link.key, task.bead_id)
            for task in found.tasks
            if task.bead_id in result.linked
            # A run can start between our check and the write. Retry the
            # report row after it ends, even if SASE already added the link.
            and (result.noted or task not in rows)
        ]
        if result.noted:
            has += [
                LinkedTarget(
                    item.link.key, file=files.get(item.link.target.locator or "")
                )
                for item in shown.items
            ]
        self.ledger.record_linked_targets(request.request_id, has)

    def _audience(self, request: Request, project: SaseProject) -> str | None:
        """Who reads the bead store now, or ``None`` when nothing may be added.

        The rule is a draft's: what was reserved for a private store never reaches a
        public one.
        """
        if project.key not in self._audiences:
            store = beads_store_fresh(self.directory, project)
            self._audiences[project.key] = str(store.visibility)
        audience = self._audiences[project.key]
        if audience == "private":
            return audience
        allowed = request.visibility == "public" and owner_authorizes_public(
            self.config, project
        )
        return audience if audience == "public" and allowed else None

    def _copies(
        self,
        project: SaseProject,
        linked: LinkedTasks,
        audience: str,
    ) -> dict[str, Mapping[str, Any]]:
        """The uploaded file of each task that needs one, by its locator."""

        def uploader() -> Uploader:
            if self.image_uploader is not None:
                return cast(Uploader, self.image_uploader)
            return host_uploader_for(project, self.config, audience)

        copies = linked.copies
        if not copies:
            return {}
        return upload_copies(
            CopyPlan(linked, copies, self.finder.copying, uploader, lambda: audience),
            audience,
        )


def _wanted(
    request: Request, phase: Phase, target: LinkedTarget | None, bead: str | None
) -> bool:
    if bead is None:
        # Nothing says which rows a bead drafted before v13 has.
        return target is None and request.links_recorded and phase != "running"
    return bead != request.bead_id and (target is None or target.bead_id != bead)


def archived_address(task: str) -> str | None:
    """Where Bob files the task at ``task`` once it is archived, block ID unchanged.

    ``None`` for an address in the archive already, and for one without a block ID.
    """
    match = _ADDRESS.fullmatch(task.strip())
    if match is None:
        return None
    note, block = match.groups()
    if note.startswith("done/") or note.endswith("_done"):
        return None
    if "/" in note:
        return f"done/{note}_done.md#^{block}"
    # A bare name says nothing about folders, and Bob finds the archive by name too.
    return f"[[{note}_done#^{block}]]"


def _is_over(request: Request) -> bool:
    """Whether nobody will work on this bead: its task was dropped or canceled."""
    return request.state is S.DROPPED or request.cancel_seen_at is not None


def _settled_at(request: Request, note: AgentNote) -> datetime:
    """When the note took its present state."""
    return _instant(note.state_since) or request.state_since


def _instant(text: str | None) -> datetime | None:
    try:
        at = None if text is None else datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at is None or at.tzinfo is not None else at.replace(tzinfo=UTC)


__all__ = [
    "CHECK_EVERY",
    "CHECK_SECONDS",
    "LATE_CHECK_KEY",
    "LATE_COUNT_KEYS",
    "WATCH_AFTER_END",
    "Deadline",
    "LateBob",
    "LateCheck",
    "archived_address",
    "due_check",
    "load_late_check",
    "run_late_check",
]
