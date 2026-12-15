"""``sase bob scan --dry-run``: classify every tagged Bob task, launch nothing.

Each task from ``bob agents requests`` gets a **route** (which enabled SASE
project it would run in), its project's **bead store visibility**
(:mod:`bob_sase.visibility`), and every **refusal** that would stop a
dispatch. This epic only previews: nothing is written to the vault or to a
bead store, and nothing launches.

**Routing.** Walk the task's ``parent_chain`` from its residence note up to
the root; the first note that names an enabled SASE project wins. On each
note, in order:

1. a ``bob_sase.routes`` override for the note's stem (it beats every Bob-side
   signal on that note);
2. the note's ``sase_project:`` frontmatter;
3. the note's stem;
4. each of its ``project_name_aliases``.

Names match a project's key, display name, or SASE aliases, ignoring case. An
override or ``sase_project:`` that names no enabled project refuses instead of
falling through: an explicit route is never second-guessed. No match at all
refuses with a hint. bob-sase never guesses.

**Refusals**, in the order they are reported: derived Blocked,
``#agent_plan``/``#agent_research`` (a later epic), Gmail-derived, recurring,
a ``^prj`` line, no route, and a public (or unknown) bead store whose project
is not in ``bob_sase.public_ok``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Final, Literal

from bob_sase.config import BobSaseConfig
from bob_sase.models import AgentRequest, ParentChainEntry
from bob_sase.sase_client import SaseProject
from bob_sase.visibility import StoreVisibility

SCAN_SCHEMA_VERSION: Final = 1
#: Every dispatch in the coming #agent loop defaults to this bead size.
DEFAULT_SIZE: Final = "medium"
#: Request modes that launch in a later epic.
LATER_MODES: Final = {"agent_plan": "#agent_plan", "agent_research": "#agent_research"}

RouteVia = Literal["override", "sase_project", "stem", "alias"]


@dataclass(frozen=True)
class Refusal:
    """Why one task would not be dispatched."""

    code: str
    message: str

    def to_json(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class Route:
    """The SASE project a task would run in, and which signal chose it."""

    project: SaseProject
    via: RouteVia
    note: str
    value: str

    def to_json(self) -> dict[str, Any]:
        return {
            "project": self.project.name,
            "project_key": self.project.key,
            "via": self.via,
            "note": self.note,
            "value": self.value,
        }


@dataclass(frozen=True)
class ScanItem:
    """One tagged task, classified."""

    request: AgentRequest
    route: Route | None
    store: StoreVisibility | None
    refusals: tuple[Refusal, ...]
    size: str = DEFAULT_SIZE

    @property
    def launchable(self) -> bool:
        return not self.refusals

    def to_json(self) -> dict[str, Any]:
        request = self.request
        return {
            "locator": request.locator,
            "block_id": request.block_id,
            "digest": request.digest,
            "lane": request.lane,
            "mode": request.mode,
            "size": self.size,
            "title": request.snapshot.title,
            "residence": request.residence,
            "route": self.route.to_json() if self.route else None,
            "store": self.store.to_json() if self.store else None,
            "launchable": self.launchable,
            "refusal": self.refusals[0].to_json() if self.refusals else None,
            "refusals": [refusal.to_json() for refusal in self.refusals],
        }


@dataclass(frozen=True)
class ScanReport:
    """``sase bob scan --dry-run``."""

    items: tuple[ScanItem, ...]
    warnings: tuple[str, ...] = ()

    @property
    def launchable(self) -> int:
        return sum(1 for item in self.items if item.launchable)

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": SCAN_SCHEMA_VERSION,
            "command": "scan",
            "ok": True,
            "dry_run": True,
            "counts": {
                "tagged": len(self.items),
                "launchable": self.launchable,
                "refused": len(self.items) - self.launchable,
            },
            "tasks": [item.to_json() for item in self.items],
            "warnings": list(self.warnings),
        }


# --------------------------------------------------------------------------- #
# Routing
# --------------------------------------------------------------------------- #


def find_project(projects: Iterable[SaseProject], name: str) -> SaseProject | None:
    """The enabled project answering to ``name`` (key, name, or alias)."""
    for project in projects:
        if project.answers_to(name):
            return project
    return None


def route_request(
    request: AgentRequest,
    projects: Sequence[SaseProject],
    routes: Mapping[str, str],
) -> Route | Refusal:
    """Walk the parent chain; the first note naming an enabled project wins."""
    overrides = {stem.casefold(): target for stem, target in routes.items()}
    for entry in chain_of(request):
        target = overrides.get(entry.stem.casefold())
        if target is not None:
            project = find_project(projects, target)
            if project is None:
                return Refusal(
                    "route_unknown_project",
                    f"bob_sase.routes sends {entry.stem} to {target}, which is not "
                    "an enabled SASE project",
                )
            return Route(project, "override", entry.stem, target)
        if entry.sase_project:
            project = find_project(projects, entry.sase_project)
            if project is None:
                return Refusal(
                    "sase_project_unknown",
                    f"sase_project: {entry.sase_project} on {entry.stem} is not an "
                    "enabled SASE project",
                )
            return Route(project, "sase_project", entry.stem, entry.sase_project)
        project = find_project(projects, entry.stem)
        if project is not None:
            return Route(project, "stem", entry.stem, entry.stem)
        for alias in entry.project_name_aliases:
            project = find_project(projects, alias)
            if project is not None:
                return Route(project, "alias", entry.stem, alias)
    note = residence_stem(request)
    return Refusal(
        "no_route",
        f"no SASE project for {note} · add project_name_aliases or sase_project:",
    )


def chain_of(request: AgentRequest) -> tuple[ParentChainEntry, ...]:
    """The parent chain, or just the residence note when bob sent none."""
    if request.parent_chain:
        return request.parent_chain
    return (ParentChainEntry(residence_stem(request), None, (), None),)


def residence_stem(request: AgentRequest) -> str:
    if request.parent_chain:
        return request.parent_chain[0].stem
    return PurePosixPath(request.residence).stem or request.residence


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #


def task_refusals(request: AgentRequest) -> list[Refusal]:
    """Refusals that come from the task itself, before any routing."""
    refusals: list[Refusal] = []
    if not request.eligible or request.lane == "blocked":
        reason = request.blocked_reason or "unknown"
        refusals.append(Refusal("blocked", f"derived Blocked ({reason})"))
    if request.mode in LATER_MODES:
        refusals.append(
            Refusal(
                "later_epic",
                f"{LATER_MODES[request.mode]} is supported in a later epic",
            )
        )
    if request.flags.gmail:
        refusals.append(Refusal("gmail", "Gmail-derived task"))
    if request.flags.recurring:
        refusals.append(Refusal("recurring", "recurring task"))
    if request.flags.prj_line:
        refusals.append(Refusal("prj_line", "a ^prj project line"))
    return refusals


def store_refusal(
    route: Route, store: StoreVisibility, public_ok: Sequence[str]
) -> Refusal | None:
    """A public (or unknown) store refuses unless the project is allowed."""
    if not store.treated_public:
        return None
    if any(route.project.answers_to(name) for name in public_ok):
        return None
    allow = f"add {route.project.name} to bob_sase.public_ok"
    if store.visibility == "unknown":
        why = f": {store.detail}" if store.detail else ""
        return Refusal(
            "store_unknown",
            f"bead store visibility unknown{why} (treated as public) · {allow}",
        )
    return Refusal("public_store", f"public bead store {store.repo} · {allow}")


def classify(
    request: AgentRequest,
    *,
    projects: Sequence[SaseProject],
    config: BobSaseConfig,
    visibility: Callable[[SaseProject], StoreVisibility],
) -> ScanItem:
    refusals = task_refusals(request)
    routed = route_request(request, projects, config.routes)
    route: Route | None = None
    store: StoreVisibility | None = None
    if isinstance(routed, Refusal):
        refusals.append(routed)
    else:
        route = routed
        store = visibility(route.project)
        refused = store_refusal(route, store, config.public_ok)
        if refused is not None:
            refusals.append(refused)
    return ScanItem(request, route, store, tuple(refusals))


def scan(
    requests: Iterable[AgentRequest],
    *,
    projects: Sequence[SaseProject],
    config: BobSaseConfig,
    visibility: Callable[[SaseProject], StoreVisibility],
    warnings: Iterable[str] = (),
) -> ScanReport:
    """Classify every request; pure apart from ``visibility`` lookups."""
    items = tuple(
        classify(request, projects=projects, config=config, visibility=visibility)
        for request in requests
    )
    return ScanReport(items=items, warnings=tuple(warnings))


__all__ = [
    "DEFAULT_SIZE",
    "SCAN_SCHEMA_VERSION",
    "Refusal",
    "Route",
    "ScanItem",
    "ScanReport",
    "chain_of",
    "classify",
    "find_project",
    "residence_stem",
    "route_request",
    "scan",
    "store_refusal",
    "task_refusals",
]
