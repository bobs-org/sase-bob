"""``sase bob scan --dry-run``: classify every tagged Bob task, launch nothing.

Each task from ``bob agents requests`` gets a **route** (which enabled SASE
project it would run in), its project's **bead store visibility**
(:mod:`bob_sase.visibility`), and every **refusal** that would stop a
dispatch. The scan only previews: nothing is written to the vault or to a
bead store, and nothing launches. The dispatch loop reuses the same routing
and exposure checks, so the preview and the loop never disagree.

**Routing.** Walk the task's ``parent_chain`` from its residence note up to
the root; the first note that names an enabled SASE project wins. On each
note, in order:

1. a ``bob_sase.routes`` override for the note's stem (it beats every Bob-side
   signal on that note);
2. the note's ``sase_project:`` frontmatter;
3. the note's stem;
4. each of its ``project_name_aliases``.

Names match a project's key, display name, or SASE aliases, ignoring case. A
name that matches more than one enabled project refuses (``ambiguous_route``)
instead of taking the first. An override or ``sase_project:`` that names no
enabled project refuses instead of falling through: an explicit route is never
second-guessed. No match at all refuses with a hint. sase-bob never guesses.

A route resolves to a :class:`Destination` (the project key plus its display
name). The dispatch loop persists it, then re-checks it with
:func:`recheck_destination` before every write and launch.

**Refusals**, in the order they are reported: retired tag, derived Blocked, a
Gmail Task on a bob that cannot read its email, recurring, a ``^prj`` line, parent
notes whose ``agent_instructions`` bob cannot read, the route's own refusals, then
the exposure checks of :func:`qualify_exposure`, then the bead that a ``#for`` names
(:mod:`bob_sase.for_bead`), and last a link that the task can never be done waiting for
(:func:`wait_refusal`). A task that only waits is not refused: it is listed with what it
waits for.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from bob_sase.config import BobSaseConfig
from bob_sase.mirror import unreadable_instructions
from bob_sase.models import AgentRequest, ParentChainEntry, machine_suffix, owner_of
from bob_sase.sase_client import SaseProject
from bob_sase.task_types import mode_size
from bob_sase.visibility import (
    StoreVisibility,
    VisibilityLookup,
    VisibilityResolver,
    dispatch_mode,
    resolve_store_visibility,
)
from bob_sase.waits import refused_row, unfinished

if TYPE_CHECKING:
    from bob_sase.for_bead import ForBead, NamedBeads
    from bob_sase.sase_api import TaskSwarmPlanFacts, WorksOn

SCAN_SCHEMA_VERSION: Final = 1
#: Every dispatch in the coming #agent loop defaults to this bead size.
DEFAULT_SIZE: Final = "medium"
#: Bob tag spellings retired from new dispatch. They remain decoded only so
#: each task gets a stable refusal and repair instruction.
RETIRED_TAGS: Final = {
    "agent_plan": ("#agent_plan", "#plan"),
    "agent_research": ("#agent_research", "#research_swarm"),
}

#: A note above the task has ``agent_instructions`` that bob cannot read.
INVALID_INSTRUCTIONS: Final = "invalid_agent_instructions"

RouteVia = Literal["override", "sase_project", "stem", "alias", "sase_block"]


@dataclass(frozen=True)
class Refusal:
    """Why one task would not be dispatched."""

    code: str
    message: str

    def to_json(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class Destination:
    """The persisted identity of a route's project: its key and display name.

    The key is the identity; the display name is the only name Bob ever shows.
    """

    key: str
    name: str

    @classmethod
    def of(cls, project: SaseProject) -> Destination:
        return cls(project.key, project.name)

    def to_json(self) -> dict[str, str]:
        return {"key": self.key, "name": self.name}


@dataclass(frozen=True)
class Route:
    """The SASE project a task would run in, and which signal chose it."""

    project: SaseProject
    via: RouteVia
    note: str
    value: str

    @property
    def destination(self) -> Destination:
        return Destination.of(self.project)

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
    effective_mode: str | None = None
    sase_block_digest: str | None = None
    output_stores: tuple[str, ...] = ()
    requires_cmdsub_gate: bool = False
    research_linker: bool = False
    #: The bead its ``sase`` block names. What that bead is now is checked apart.
    for_bead: ForBead | None = None
    #: The agents the block starts, when SASE plans several of them.
    swarm: TaskSwarmPlanFacts | None = None
    #: There are more of them than ``swarms.ask_over``, so a person decides.
    swarm_asks: bool = False

    @property
    def works_on(self) -> WorksOn | None:
        return self.for_bead.works_on if self.for_bead else None

    @property
    def swarm_agent_count(self) -> int | None:
        return None if self.swarm is None else len(self.swarm.agents)

    @property
    def waiting(self) -> bool:
        """Nothing is wrong with the task, but another one has to land first.

        Or a run that was logged on this one has to stop first.
        """
        request = self.request
        return not self.refusals and bool(
            request.stopping_runs or unfinished(request.waits_for)
        )

    @property
    def launchable(self) -> bool:
        return not self.refusals and not self.waiting

    def to_json(self) -> dict[str, Any]:
        request = self.request
        payload: dict[str, Any] = {
            "locator": request.locator,
            "block_id": request.block_id,
            "digest": request.digest,
            "lane": request.lane,
            "mode": request.mode,
            "effective_mode": self.effective_mode,
            "size": self.size,
            "title": request.snapshot.title,
            "residence": request.residence,
            "route": self.route.to_json() if self.route else None,
            "store": self.store.to_json() if self.store else None,
            "sase_block_digest": self.sase_block_digest,
            "output_stores": list(self.output_stores),
            "requires_cmdsub_gate": self.requires_cmdsub_gate,
            "launchable": self.launchable,
            "waiting": self.waiting,
            "waits_for": [wait.to_json() for wait in request.waits_for],
            "stopping": stopping_json(request),
            "machine": request.machine.to_json(),
            "refusal": self.refusals[0].to_json() if self.refusals else None,
            "refusals": [refusal.to_json() for refusal in self.refusals],
        }
        if self.swarm_agent_count is not None:
            payload["agent_count"] = self.swarm_agent_count
            payload["asks_first"] = self.swarm_asks
        return payload


@dataclass(frozen=True)
class ScanReport:
    """``sase bob scan --dry-run``."""

    items: tuple[ScanItem, ...]
    warnings: tuple[str, ...] = ()

    @property
    def launchable(self) -> int:
        return sum(1 for item in self.items if item.launchable)

    @property
    def waiting(self) -> int:
        return sum(1 for item in self.items if item.waiting)

    @property
    def refused(self) -> int:
        return sum(1 for item in self.items if item.refusals)

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": SCAN_SCHEMA_VERSION,
            "command": "scan",
            "ok": True,
            "dry_run": True,
            "counts": {
                "tagged": len(self.items),
                "launchable": self.launchable,
                "waiting": self.waiting,
                "refused": self.refused,
            },
            "tasks": [item.to_json() for item in self.items],
            "warnings": list(self.warnings),
        }


def stopping_json(request: AgentRequest) -> list[dict[str, str | None]]:
    """The logged runs that hold the task's next one, for a report."""
    return [{"agent": run.agent, "machine": run.owner} for run in request.stopping_runs]


# --------------------------------------------------------------------------- #
# Routing
# --------------------------------------------------------------------------- #


def find_projects(
    projects: Iterable[SaseProject], name: str
) -> tuple[SaseProject, ...]:
    """Every enabled project answering to ``name`` (key, name, or alias)."""
    return tuple(project for project in projects if project.answers_to(name))


def ambiguous_route(name: str, note: str, candidates: Sequence[SaseProject]) -> Refusal:
    """``name`` answers to several projects: name them, never by key."""
    names = ", ".join(
        sorted({project.name for project in candidates}, key=str.casefold)
    )
    return Refusal(
        "ambiguous_route",
        f"{name} on {note} matches {len(candidates)} projects ({names}) · "
        "pick one with sase_project: or bob_sase.routes",
    )


def route_request(
    request: AgentRequest,
    projects: Sequence[SaseProject],
    routes: Mapping[str, str],
) -> Route | Refusal:
    """Walk the parent chain; the first note naming one enabled project wins."""
    overrides = {stem.casefold(): target for stem, target in routes.items()}
    for entry in chain_of(request):
        target = overrides.get(entry.stem.casefold())
        if target is not None:
            found = find_projects(projects, target)
            if not found:
                return Refusal(
                    "route_unknown_project",
                    f"bob_sase.routes sends {entry.stem} to {target}, which is not "
                    f"an enabled SASE project{machine_suffix(request)}",
                )
            if len(found) > 1:
                return ambiguous_route(target, entry.stem, found)
            return Route(found[0], "override", entry.stem, target)
        if entry.sase_project:
            found = find_projects(projects, entry.sase_project)
            if not found:
                return Refusal(
                    "sase_project_unknown",
                    f"sase_project: {entry.sase_project} on {entry.stem} is not an "
                    f"enabled SASE project{machine_suffix(request)}",
                )
            if len(found) > 1:
                return ambiguous_route(entry.sase_project, entry.stem, found)
            return Route(found[0], "sase_project", entry.stem, entry.sase_project)
        for via, name in (
            ("stem", entry.stem),
            *(("alias", alias) for alias in entry.project_name_aliases),
        ):
            found = find_projects(projects, name)
            if len(found) > 1:
                return ambiguous_route(name, entry.stem, found)
            if found:
                return Route(found[0], cast(RouteVia, via), entry.stem, name)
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


def task_refusals(
    request: AgentRequest,
    config: BobSaseConfig | None = None,
    *,
    mode: str | None = None,
    capabilities: Any | None = None,
) -> list[Refusal]:
    """Refusals that come from the task itself, before any routing."""
    refusals: list[Refusal] = []
    ownership = owner_of(request)
    if not ownership.owned:
        name = ownership.owner or ownership.name or "another machine"
        # A tagged task already runs there; only an untagged one needs the hint.
        hint = "" if request.mode is not None else " · add #agent to run there"
        refusals.append(Refusal("wrong_machine", f"belongs to {name}{hint}"))
    elif (
        not ownership.known
        and not ownership.auto  # Intake has bob pick one (bob_sase.intake).
        and request.configured_machines
        and (ownership.name or ownership.owner)
    ):
        names = ", ".join(request.configured_machines)
        label = ownership.name or ownership.owner
        refusals.append(
            Refusal(
                "unknown_sase_machine",
                f"unknown machine {label} · use one of: {names}",
            )
        )
    retired = retired_tag_refusal(request)
    if retired is not None:
        refusals.append(retired)
    if not request.eligible or request.lane == "blocked":
        reason = request.blocked_reason or "unknown"
        refusals.append(Refusal("blocked", f"derived Blocked ({reason})"))
    effective_mode = request.mode if mode is None else mode
    canonical_mode = (
        dispatch_mode(effective_mode) if effective_mode is not None else None
    )
    mode_enabled = False
    if retired is None and canonical_mode == "plan":
        if config is None or not config.modes.plan:
            refusals.append(
                Refusal(
                    "mode_disabled",
                    "plan recipes are disabled in bob_sase.modes.plan",
                )
            )
        elif not config.enforcement.enabled:
            refusals.append(
                Refusal(
                    "plan_enforcement_required",
                    "plan mode needs enforcement enabled",
                )
            )
        else:
            mode_enabled = True
    elif retired is None and canonical_mode == "research":
        if config is None or not config.modes.research:
            refusals.append(
                Refusal(
                    "mode_disabled",
                    "research recipes are disabled in bob_sase.modes.research",
                )
            )
        elif not config.enforcement.enabled:
            refusals.append(
                Refusal(
                    "enforcement_required",
                    "research mode needs enforcement enabled",
                )
            )
        else:
            mode_enabled = True
    if mode_enabled:
        if capabilities is None:
            # enforcement imports draft, and draft imports this module. Keep
            # the feature probe lazy to avoid a module import cycle.
            from bob_sase.enforcement import detect_mode_capabilities

            capabilities = detect_mode_capabilities(
                plan_enabled=canonical_mode == "plan",
                research_enabled=canonical_mode == "research",
            )
        enforcement = getattr(capabilities, "enforcement", None)
        if enforcement is None or not enforcement.ready:
            refusals.append(
                Refusal(
                    "enforcement_support_unavailable",
                    "installed sase lacks the return and host-completion support "
                    "required for this mode",
                )
            )
        if canonical_mode == "plan":
            plan = getattr(capabilities, "plan", None)
            if plan is None or not plan.ready:
                refusals.append(
                    Refusal(
                        "delegated_close_unavailable",
                        "installed sase lacks delegated parent close support required "
                        "for plan mode",
                    )
                )
        elif canonical_mode == "research":
            research = getattr(capabilities, "research", None)
            if research is None or not research.ready:
                refusals.append(
                    Refusal(
                        "research_lookup_unavailable",
                        "installed sase lacks research lookup support required for "
                        "research mode",
                    )
                )
            if getattr(capabilities, "research_swarm_macro", None) is not True:
                refusals.append(
                    Refusal(
                        "research_swarm_unavailable",
                        "installed sase lacks the #research_swarm macro required for "
                        "research mode",
                    )
                )
    unreadable = unreadable_mail_refusal(request)
    if unreadable is not None:
        refusals.append(unreadable)
    if request.flags.recurring:
        refusals.append(Refusal("recurring", "recurring task"))
    if request.flags.prj_line:
        refusals.append(Refusal("prj_line", "a ^prj project line"))
    refusals.extend(unreadable_instruction_refusals(request))
    return refusals


def unreadable_instruction_refusals(request: AgentRequest) -> tuple[Refusal, ...]:
    """One refusal per note whose instructions would reach the worker incomplete.

    Bob's messages never quote the note and never hold a `` · ``, which splits the
    reason from the fix in the task's warning row.
    """
    return tuple(
        Refusal(
            INVALID_INSTRUCTIONS,
            f"agent_instructions on {stem} cannot be read: {why} · "
            f"put quotes around each item in {stem}.md",
        )
        for stem, why in unreadable_instructions(request)
    )


def unreadable_mail_refusal(request: AgentRequest) -> Refusal | None:
    """Refuse a Gmail Task whose worker could not read the email."""
    if not request.flags.gmail or request.mail_readable:
        return None
    return Refusal("gmail", "this bob cannot read the task's email · update bob-cli")


def wait_refusal(request: AgentRequest) -> Refusal | None:
    """Refuse a task that can never start, because of a link it waits on.

    Only for a tag that has not become a request yet. A link added later does not touch
    an agent, so :func:`classify`, which also rechecks requests, leaves this out.
    """
    first = next(iter(unfinished(request.waits_for)), None)
    if first is None or first.state != "refused":
        return None
    return Refusal(f"wait_{first.reason}", refused_row(first))


def retired_tag_refusal(request: AgentRequest) -> Refusal | None:
    """Refuse a retired request before any recipe or mode override is applied."""
    retired = RETIRED_TAGS.get(request.mode or "")
    if retired is None:
        return None
    tag, replacement = retired
    if request.sase_block.is_absent:
        message = (
            f"{tag} is retired · replace it with #agent and add a bare sase "
            f"block containing {replacement}"
        )
    else:
        message = (
            f"{tag} is retired · remove it and review the existing sase block; "
            "the block was left unchanged"
        )
    return Refusal("retired_agent_tag", message)


def private_source(request: AgentRequest, config: BobSaseConfig) -> str | None:
    """The first note of the task's whole chain listed in ``private_sources``."""
    private = {
        stem.casefold() for stem in (getattr(config, "private_sources", ()) or ())
    }
    for entry in chain_of(request):
        if entry.stem.casefold() in private:
            return entry.stem
    return None


def _allow_public(config: BobSaseConfig) -> bool:
    """Effective ``bob_sase.allow_public``: explicit ``True`` only, fail closed."""
    if getattr(config, "allow_public", False) is not True:
        return False
    # A malformed private_sources falls back to an empty list; never let that
    # empty list permit public writes.
    for issue in getattr(config, "issues", ()):
        if "private_sources" in str(issue):
            return False
    return True


def qualify_exposure(
    request: AgentRequest,
    route: Route,
    store: StoreVisibility | VisibilityResolver,
    config: BobSaseConfig,
    *,
    mode: str | None = None,
    stores: Sequence[str] | None = None,
) -> tuple[Refusal, ...]:
    """Every exposure refusal for ``request`` routed to ``route`` (fail closed).

    1. Its output store(s) must be readable: unknown visibility, including an
       expired cache whose refresh failed, holds (``store_unknown``).
    2. A 🌐 store (public or unknown) never takes a task from the subtree of
       a note listed in ``bob_sase.private_sources``, even when the route came
       from a nearer note or a ``+project`` override (``private_source``).
       No public switch lifts this.
    3. A 🌐 store never takes a Gmail Task, wherever the task lives
       (``gmail_private_required``). Its worker reads a stranger's email, and
       anything it writes may quote it. No public switch lifts this.
    4. A 🌐 store must also have explicit owner opt-in via
       ``bob_sase.allow_public: true`` (``public_store``).

    When ``stores`` is given, a ``VisibilityResolver`` aggregates exactly those
    output stores instead of the mode-wide set.
    """
    if isinstance(store, VisibilityResolver):
        if stores is not None:
            resolved = store.for_stores(route.project, stores)
        else:
            resolved = store.for_project_mode(
                route.project,
                dispatch_mode(request.mode if mode is None else mode),
            )
    else:
        resolved = store
    refusals: list[Refusal] = []
    if resolved.visibility == "unknown":
        why = f": {resolved.detail}" if resolved.detail else ""
        refusals.append(
            Refusal(
                "store_unknown",
                f"bead store visibility unknown{why} · retry once its visibility "
                "can be read",
            )
        )
    note = private_source(request, config) if resolved.treated_public else None
    if note is not None:
        refusals.append(
            Refusal(
                "private_source",
                f"{note} is a private source · route it to a 🔒 project, or "
                "remove the tag",
            )
        )
    if request.flags.gmail and resolved.treated_public:
        where = f" ({resolved.detail})" if resolved.detail else ""
        refusals.append(
            Refusal(
                "gmail_private_required",
                f"an email task needs a project whose stores are all private{where} · "
                "route it to a 🔒 project, or write a normal task in your own words",
            )
        )
    if resolved.visibility == "public" and not _allow_public(config):
        if resolved.detail:
            msg = (
                f"public store {resolved.repo} ({resolved.detail}) · "
                "set bob_sase.allow_public: true to authorize public output, "
                "or route it to a 🔒 project"
            )
        else:
            msg = (
                f"public bead store {resolved.repo} · "
                "set bob_sase.allow_public: true to authorize public output, "
                "or route it to a 🔒 project"
            )
        refusals.append(Refusal("public_store", msg))
    return tuple(refusals)


def classify(
    request: AgentRequest,
    *,
    projects: Sequence[SaseProject],
    config: BobSaseConfig,
    visibility: VisibilityLookup,
    mode: str | None = None,
    capabilities: Any | None = None,
    analyzer: Any | None = None,
    swarm_planner: Any | None = None,
) -> ScanItem:
    """What the task and its block say. A bead they name is not read (:func:`scan`)."""
    effective_mode = request.mode if mode is None else mode
    refusals = task_refusals(
        request, config, mode=effective_mode, capabilities=capabilities
    )
    from bob_sase.for_bead import in_order
    from bob_sase.sase_block import decide_sase_block

    decision = decide_sase_block(
        request,
        projects=projects,
        config=config,
        analyzer=analyzer,
        capabilities=capabilities,
        mode=mode,
        swarm_planner=swarm_planner,
    )
    route = decision.route
    # A block refused only on its derived mode's prerequisites still reports
    # that mode, size, and stores (and their exposure), never the bare tag's.
    resolved = decision.facts
    seen = {refusal.code for refusal in refusals}
    refusals.extend(
        refusal for refusal in decision.refusals if refusal.code not in seen
    )
    swarm = decision.swarm
    if swarm is not None and swarm.refusal is not None:
        swarm = None
    swarm_asks = swarm is not None and len(swarm.agents) > config.swarms.ask_over
    store: StoreVisibility | None = None
    if resolved is not None and route is not None:
        derived = resolved.mode
        derived_stores = resolved.output_stores
        store = resolve_store_visibility(
            visibility, route.project, derived, stores=derived_stores
        )
        refusals.extend(
            qualify_exposure(
                request, route, store, config, mode=derived, stores=derived_stores
            )
        )
        return ScanItem(
            request,
            route,
            store,
            in_order(refusals),
            size=resolved.size,
            effective_mode=derived,
            sase_block_digest=resolved.digest,
            output_stores=derived_stores,
            requires_cmdsub_gate=resolved.has_command_substitution,
            research_linker=resolved.linker_requested,
            for_bead=resolved.for_bead,
            swarm=swarm,
            swarm_asks=swarm_asks,
        )
    if route is not None:
        store = resolve_store_visibility(visibility, route.project, effective_mode)
    return ScanItem(
        request,
        route,
        store,
        tuple(refusals),
        size=mode_size(dispatch_mode(effective_mode)),
        effective_mode=dispatch_mode(effective_mode),
        sase_block_digest=None,
        output_stores=(),
        requires_cmdsub_gate=False,
        research_linker=False,
        swarm=swarm,
        swarm_asks=swarm_asks,
    )


def _scan_capabilities(
    requests: Sequence[AgentRequest],
    config: BobSaseConfig,
) -> Any:
    """Mode capabilities for legacy tags plus ``sase``-block-derived modes."""
    from bob_sase.enforcement import detect_mode_capabilities

    modes = {dispatch_mode(request.mode) for request in requests}
    has_block = any(request.sase_block.is_present for request in requests)
    return detect_mode_capabilities(
        plan_enabled=(
            config.enforcement.enabled
            and config.modes.plan
            and ("plan" in modes or has_block)
        ),
        research_enabled=(
            config.enforcement.enabled
            and config.modes.research
            and ("research" in modes or has_block)
        ),
    )


def recheck_destination(
    request: AgentRequest,
    destination: Destination,
    *,
    projects: Sequence[SaseProject],
    config: BobSaseConfig,
    visibility: VisibilityLookup,
    mode: str | None = None,
    capabilities: Any | None = None,
    analyzer: Any | None = None,
    swarm_planner: Any | None = None,
) -> tuple[Refusal, ...]:
    """Re-route ``request`` and re-qualify it against a persisted destination.

    The dispatch loop calls this before every write and launch. It returns no
    refusals only when the task still routes to the same project key and that
    destination still passes every exposure check; a different route refuses
    with ``destination_changed``.
    """
    item = classify(
        request,
        projects=projects,
        config=config,
        visibility=visibility,
        mode=mode,
        capabilities=capabilities,
        analyzer=analyzer,
        swarm_planner=swarm_planner,
    )
    if item.route is not None and item.route.project.key != destination.key:
        moved = Refusal(
            "destination_changed",
            f"now routes to {item.route.project.name}, not {destination.name} · "
            "re-tag it to dispatch there",
        )
        return (moved, *item.refusals)
    return item.refusals


def scan(
    requests: Iterable[AgentRequest],
    *,
    projects: Sequence[SaseProject],
    config: BobSaseConfig,
    visibility: VisibilityLookup,
    warnings: Iterable[str] = (),
    analyzer: Any | None = None,
    beads: NamedBeads | None = None,
    swarm_planner: Any | None = None,
) -> ScanReport:
    """Classify every request; pure apart from ``visibility`` and ``beads`` lookups.

    ``beads`` reads the bead that a task names with ``#for``, as intake would.
    """
    from bob_sase.for_bead import check_bead, in_order

    requests = tuple(requests)
    capabilities = _scan_capabilities(requests, config)
    items = []
    for request in requests:
        item = classify(
            request,
            projects=projects,
            config=config,
            visibility=visibility,
            capabilities=capabilities,
            analyzer=analyzer,
            swarm_planner=swarm_planner,
        )
        if beads is not None and item.for_bead is not None and item.route is not None:
            named = check_bead(beads, item.route.project, item.for_bead)
            item = replace(item, refusals=in_order(item.refusals, named.refusal))
        endless = wait_refusal(request)
        if endless is not None:
            item = replace(item, refusals=(*item.refusals, endless))
        items.append(item)
    return ScanReport(items=tuple(items), warnings=tuple(warnings))


__all__ = [
    "DEFAULT_SIZE",
    "INVALID_INSTRUCTIONS",
    "SCAN_SCHEMA_VERSION",
    "Destination",
    "Refusal",
    "Route",
    "ScanItem",
    "ScanReport",
    "ambiguous_route",
    "chain_of",
    "classify",
    "find_projects",
    "private_source",
    "qualify_exposure",
    "recheck_destination",
    "residence_stem",
    "route_request",
    "scan",
    "task_refusals",
    "unreadable_instruction_refusals",
    "unreadable_mail_refusal",
    "wait_refusal",
]
