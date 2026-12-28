"""The tasks one Bob task links to, and which of them its bead may show.

A link counts wherever it sits: on a managed Depends-On, Blocks, Links, or
Linked-from line, or inside the title, a requirement, or a note. Only direct links
reach the bead. :mod:`bob_sase.linked_walk` follows outgoing links further for the
files that copy those tasks. :mod:`bob_sase.late_links` looks again after
the bead was drafted.

**Privacy.** A linked task appears on a bead only if it could have been dispatched to
that bead's project itself (:meth:`LinkedTaskFinder._may_show`). The rest are counted
and never named.

**Never in the way.** Everything here is best effort: :meth:`LinkedTaskFinder.find`
never raises, and a task it cannot read is only counted. No count or error names vault
text.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from enum import IntEnum
from itertools import chain
from typing import TYPE_CHECKING, Any, Final, Protocol

from bob_sase.config import BobSaseConfig
from bob_sase.mirror import (
    MirrorPolicy,
    is_private_target,
    leaks_links,
    render_task_mirror,
    short_title,
    unlinked,
)
from bob_sase.models import (
    AgentList,
    AgentNote,
    AgentRequest,
    LinkTarget,
    RelationTarget,
)
from bob_sase.sase_client import SaseProject
from bob_sase.scan import Refusal, Route, qualify_exposure, route_request
from bob_sase.visibility import StoreVisibility

if TYPE_CHECKING:
    from bob_sase.intake import Directory
    from bob_sase.ledger import Ledger

#: Linked tasks read for one bead. The rest are only counted.
LINKED_TASK_LIMIT: Final = 20
#: Seconds one pass spends gathering, and then uploading copies. The dispatch tick
#: holds the ledger lock.
GATHER_SECONDS: Final = 30.0
WALK_SECONDS: Final = 10.0
COPY_SECONDS: Final = 30.0


class LinkBob(Protocol):
    """The ``bob`` verbs the finder calls."""

    def request_for_task(self, locator: str) -> AgentRequest: ...

    def list_agents(self) -> AgentList: ...


class TimeBudget:
    """The seconds one pass may spend on one kind of work.

    A step that has begun is never cut off. Once the time is spent, no other begins.
    """

    def __init__(self, seconds: float, clock: Callable[[], float]) -> None:
        self._left = seconds
        self._clock = clock

    @property
    def spent(self) -> bool:
        return self._left <= 0

    @contextmanager
    def step(self) -> Iterator[None]:
        started = self._clock()
        try:
            yield
        finally:
            self._left -= self._clock() - started


class LinkStrength(IntEnum):
    """Which link speaks for a pair of tasks that several links join."""

    mention = 0
    plain = 1
    dependency = 2
    labelled = 3


@dataclass(frozen=True, repr=False)
class TaskLink:
    """How one linked task joins this one.

    The task that holds the link is on the left: this one, unless ``incoming``. So
    ``label`` reads ``this — <label> → other``, or ``other — <label> → this``.
    """

    target: LinkTarget
    label: str
    strength: LinkStrength
    sentence: str = ""
    incoming: bool = False


@dataclass(frozen=True, repr=False)
class LinkedTask:
    """One linked task this bead may show, as Bob reads it now."""

    link: TaskLink
    request: AgentRequest
    #: Its title, safe to show on the bead. Empty when it has none that is.
    title: str
    bead_id: str | None = None

    @property
    def needs_copy(self) -> bool:
        """It has a row that cannot say everything, and no bead that does."""
        snapshot = self.request.snapshot
        return bool(
            self.bead_id is None
            and self.title
            and (snapshot.rows or snapshot.attachments)
        )


@dataclass(frozen=True, repr=False)
class LinkedNote:
    """A whole note that a managed line names. It is no task, so it only gets a row."""

    link: TaskLink
    name: str


@dataclass(frozen=True)
class LinkedTasks:
    """Every linked task a bead may show, and how many it leaves out."""

    tasks: tuple[LinkedTask, ...] = field(default=(), repr=False)
    notes: tuple[LinkedNote, ...] = field(default=(), repr=False)
    #: Failed the privacy rule.
    private: int = 0
    #: Could not be read, or its label would put raw links on a bead.
    unreadable: int = 0
    #: Past :data:`LINKED_TASK_LIMIT`.
    over_limit: int = 0

    @property
    def bound_beads(self) -> dict[str, str]:
        """Each shown task's locator and bead, for links in the task's own text."""
        return {
            task.link.target.locator: task.bead_id
            for task in self.tasks
            if task.link.target.locator and task.bead_id
        }

    @property
    def titles(self) -> dict[str, str]:
        """Each shown task's locator and title, for links in the task's own text."""
        return {
            task.link.target.locator: task.title
            for task in self.tasks
            if task.link.target.locator and task.title
        }


def task_links(
    request: AgentRequest, *, held_only: bool = False
) -> tuple[TaskLink, ...]:
    """Each task ``request`` links to, once, by its strongest link.

    Managed lines come first, then the task's own text. A link to the task itself is
    skipped, and so is one to a whole note, a heading, or a block that is no task.
    """
    found: dict[str, TaskLink] = {}
    for link in _every_link(request, held_only=held_only):
        target = link.target
        if target.kind != "task" or target.locator == request.locator:
            continue
        key = target.locator or ""
        if key not in found or link.strength > found[key].strength:
            found[key] = link
    return tuple(found.values())


def linked_notes(
    request: AgentRequest, private_sources: frozenset[str], *, held_only: bool = False
) -> tuple[LinkedNote, ...]:
    """Each whole note a managed line names, once, by its strongest link.

    A private note is left out, as a link to it in the text would be.
    """
    found: dict[str, LinkedNote] = {}
    for kind, item in _managed_targets(request):
        if held_only and kind != "links":
            continue
        target = item.target
        name = " ".join((item.display or target.stem or "").split())
        if (
            target.kind != "note"
            or target.fragment_kind
            or not name
            or is_private_target(target, private_sources)
        ):
            continue
        link = _managed_link(kind, item)
        key = target.path or name
        if key not in found or link.strength > found[key].link.strength:
            found[key] = LinkedNote(link, name)
    return tuple(found.values())


def _managed_targets(request: AgentRequest) -> Iterator[tuple[str, RelationTarget]]:
    for relation in request.snapshot.relations or ():
        for item in relation.targets:
            yield relation.kind, item


def _every_link(request: AgentRequest, *, held_only: bool) -> Iterator[TaskLink]:
    snapshot = request.snapshot
    for kind, item in _managed_targets(request):
        if not held_only or kind in {"depends-on", "links"}:
            yield _managed_link(kind, item)
    for parts in chain(
        [snapshot.title_parts or ()], (row.parts for row in snapshot.rows or ())
    ):
        for part in parts:
            if part.t == "link" and part.target is not None:
                yield TaskLink(part.target, "mentions", LinkStrength.mention)


def _managed_link(kind: str, item: RelationTarget) -> TaskLink:
    incoming = kind in {"blocks", "linked-from"}
    if kind in {"depends-on", "blocks"}:
        return TaskLink(
            item.target, "depends on", LinkStrength.dependency, incoming=incoming
        )
    if item.mention:
        return TaskLink(
            item.target, "mentions", LinkStrength.mention, incoming=incoming
        )
    if item.label is None:
        return TaskLink(item.target, "links to", LinkStrength.plain, incoming=incoming)
    return TaskLink(
        item.target,
        item.label,
        LinkStrength.labelled,
        sentence=item.label_description or "",
        incoming=incoming,
    )


@dataclass(frozen=True)
class _TaskBead:
    id: str
    visibility: str | None


class LinkedTaskFinder:
    """Gathers linked tasks for the beads of one pass.

    It lists the agent notes at most once, and only when a task links to another.
    Pass ``agents`` when the caller has already listed them. ``ledger`` finds the bead
    of a task drafted moments ago, whose agent note does not exist yet. ``gathering``
    replaces the finder's own time limit for reading.
    """

    def __init__(
        self,
        *,
        bob: LinkBob,
        directory: Directory,
        config: BobSaseConfig,
        ledger: Ledger | None = None,
        agents: Iterable[AgentNote] | None = None,
        analyzer: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
        gathering: TimeBudget | None = None,
    ) -> None:
        self._bob = bob
        self._directory = directory
        self._config = config
        self._ledger = ledger
        self._analyzer = analyzer
        self._gathering = gathering or TimeBudget(GATHER_SECONDS, clock)
        self._walking = TimeBudget(WALK_SECONDS, clock)
        self._records: dict[str, AgentRequest] = {}
        #: What the beads of this pass may spend uploading copies of linked tasks.
        self.copying = TimeBudget(COPY_SECONDS, clock)
        self._beads_unknown = False
        self._notes = None if agents is None else {note.stem: note for note in agents}
        self._public: dict[str, bool] = {}
        self.private_sources = frozenset(
            stem.casefold() for stem in config.private_sources or ()
        )

    def find(
        self,
        request: AgentRequest,
        *,
        project: SaseProject | None,
        visibility: str | None,
    ) -> LinkedTasks:
        """The tasks ``request`` links to, for its bead in ``project``.

        ``visibility`` is who the bead was reserved for. Anything but ``public`` or
        ``private`` hides every linked task.
        """
        if not self._config.linked_tasks.enabled or project is None:
            return LinkedTasks()
        links = task_links(request)
        found = self.read(
            links[:LINKED_TASK_LIMIT], project=project, visibility=visibility
        )
        return replace(
            found,
            notes=linked_notes(request, self.private_sources),
            over_limit=max(0, len(links) - LINKED_TASK_LIMIT),
        )

    def read(
        self,
        links: Iterable[TaskLink],
        *,
        project: SaseProject,
        visibility: str | None,
        further: bool = False,
    ) -> LinkedTasks:
        """The tasks at the other end of ``links``, under the rules of :meth:`find`."""
        tasks: list[LinkedTask] = []
        private = unreadable = 0
        for link in links:
            if self._gathering.spent or (further and self._walking.spent):
                unreadable += 1
                continue
            try:
                with (
                    self._gathering.step(),
                    self._walking.step() if further else nullcontext(),
                ):
                    found = self._read(link, project, visibility)
            except Exception:
                # A linked task never holds or fails its bead, whatever went wrong.
                unreadable += 1
                continue
            if found is None:
                private += 1
            elif leaks_links(f"{link.label}\n{link.sentence}"):
                unreadable += 1
            else:
                tasks.append(found)
        return LinkedTasks(tuple(tasks), private=private, unreadable=unreadable)

    def bead_of(self, target: LinkTarget) -> str | None:
        """The bead of ``target``'s newest generation, whoever may see it."""
        bead = self._bead_of(target.locator, target.agent_stems)
        return None if bead is None else bead.id

    def _read(
        self, link: TaskLink, project: SaseProject, visibility: str | None
    ) -> LinkedTask | None:
        """The linked task, or ``None`` when this bead must not show it."""
        if link.target.locator is None:
            raise ValueError("a linked task has no locator")
        locator = link.target.locator
        if locator not in self._records:
            self._records[locator] = self._bob.request_for_task(locator)
        linked = self._records[locator]
        bead = self._bead_of(linked.locator, linked.link_stems)
        if (
            bead is None
            and self._beads_unknown
            and linked.link_stems
            and visibility == "public"
        ):
            raise ValueError("nothing says whether its bead is private")
        if not self._may_show(linked, bead, project, visibility):
            return None
        return LinkedTask(
            link, linked, self._title(linked), None if bead is None else bead.id
        )

    def _title(self, linked: AgentRequest) -> str:
        """Its title as its own bead would show it, or nothing if that is unsafe.

        Links inside it read as Bob displays them: those tasks are a second step away,
        so nothing has checked whether this bead may name them.
        """
        render = render_task_mirror(
            linked, MirrorPolicy.bead, private_sources=self.private_sources
        )
        title = unlinked(short_title(linked, render, linked.block_id))
        return "" if leaks_links(title) else title

    # ------------------------------------------------------------------ #
    # Privacy
    # ------------------------------------------------------------------ #

    def _may_show(
        self,
        linked: AgentRequest,
        bead: _TaskBead | None,
        project: SaseProject,
        visibility: str | None,
    ) -> bool:
        """Whether ``linked`` could have been dispatched to this bead's project."""
        store = StoreVisibility(
            None,
            "public"
            if visibility == "public"
            else "private"
            if visibility == "private"
            else "unknown",
            "none",
        )
        route = Route(project, "override", "", project.name)
        if qualify_exposure(linked, route, store, self._config):
            return False
        if not store.treated_public:
            return True
        if bead is not None and bead.visibility != "public":
            return False
        return self._routes_public(linked)

    def _routes_public(self, linked: AgentRequest) -> bool:
        """Whether ``linked`` itself belongs to one project with a public bead store."""
        from bob_sase.sase_block import route_sase_block

        projects = self._directory.projects()
        routed = route_request(linked, projects, self._config.routes)
        if isinstance(routed, Refusal) or not self._is_public(routed.project):
            return False
        if linked.sase_block.is_absent:
            return True
        # A ``+project`` in its own block beats its notes, and may name a private one.
        own = route_sase_block(
            linked, projects=projects, config=self._config, analyzer=self._analyzer
        ).route
        return own is not None and self._is_public(own.project)

    def _is_public(self, project: SaseProject) -> bool:
        from bob_sase.store import beads_store_fresh

        if project.key not in self._public:
            store = beads_store_fresh(self._directory, project)
            self._public[project.key] = store.visibility == "public"
        return self._public[project.key]

    # ------------------------------------------------------------------ #
    # Beads
    # ------------------------------------------------------------------ #

    def _bead_of(self, locator: str | None, stems: tuple[str, ...]) -> _TaskBead | None:
        """The newest generation with a bead, claimed on any machine."""
        notes = self._agent_notes()
        found = [_newest(notes, stem) for stem in stems]
        # Bob lists a task's agents in line order, so the last one linked wins.
        for note in reversed(found):
            if note is not None and note.bead is not None:
                return _TaskBead(note.bead, note.visibility)
        if self._ledger is not None and locator is not None:
            current = self._ledger.claimed_request(locator)
            if current is not None and current.bead_id is not None:
                # The claim writes this same visibility to the agent note.
                return _TaskBead(current.bead_id, current.visibility)
        return None

    def _agent_notes(self) -> Mapping[str, AgentNote]:
        if self._notes is None:
            # A failed list is not tried again: the ledger still knows recent beads.
            self._notes = {}
            try:
                agents = self._bob.list_agents().agents
            except Exception:
                self._beads_unknown = True
                return self._notes
            self._notes = {note.stem: note for note in agents}
        return self._notes


def _newest(notes: Mapping[str, AgentNote], stem: str) -> AgentNote | None:
    """The last generation with a bead, following ``next`` from ``stem``."""
    newest: AgentNote | None = None
    seen: set[str] = set()
    note = notes.get(stem)
    while note is not None and note.stem not in seen:
        seen.add(note.stem)
        if note.bead is not None:
            newest = note
        note = None if note.next is None else notes.get(note.next)
    return newest


__all__ = [
    "COPY_SECONDS",
    "GATHER_SECONDS",
    "LINKED_TASK_LIMIT",
    "WALK_SECONDS",
    "LinkBob",
    "LinkStrength",
    "LinkedNote",
    "LinkedTask",
    "LinkedTaskFinder",
    "LinkedTasks",
    "TaskLink",
    "TimeBudget",
    "linked_notes",
    "task_links",
]
