"""Two-pass static analysis of a task-owned ``sase`` block.

One shared code path for ``scan``, ``intake``, ``commands`` (scan/preview),
and ``claim``: retired-tag refusal, fail-closed invalid blocks, Pass 1
``+project`` override resolution, Pass 2 semantic checks, and derived
execution metadata (mode, size, output stores, ``$(...)`` gate flag).

Pass 1 (``include_macros=False``) resolves strictly against the enabled
project catalog so unit tests never read ``~/.sase/projects/``. It also reads
``#for`` (:mod:`bob_sase.for_bead`), because the bead it names picks the project. Pass 2
(``project=route.project.key``, ``include_macros=True``) resolves macros,
diagnostics, and derived stores. Everything goes through
``sase.macro.sase_block.analyze_sase_block`` (never Python regex re-parsing),
and nothing here ever logs or returns raw vault text or SASE directory keys.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final, Literal

from bob_sase import sase_api
from bob_sase.config import BobSaseConfig
from bob_sase.for_bead import (
    FOR_MACRO,
    ForBead,
    cannot_attach,
    read_for,
    route_for,
    unreadable_for,
)
from bob_sase.models import AgentRequest, machine_suffix, sase_block_digest
from bob_sase.sase_client import SaseProject
from bob_sase.scan import (
    Refusal,
    Route,
    ambiguous_route,
    find_projects,
    residence_stem,
    retired_tag_refusal,
    route_request,
)
from bob_sase.task_types import BOB_DEFAULT_SIZE, BOB_PLAN_SIZE, mode_size
from bob_sase.visibility import MODE_STORES, dispatch_mode

if TYPE_CHECKING:
    from bob_sase.sase_api import SaseBlockAnalysisFacts, TaskSwarmPlanFacts

SaseBlockMode = Literal["direct", "plan", "research"]
#: Placeholder bead ID used when planning a swarm block for preview or scan.
PREVIEW_SWARM_BEAD_ID: Final = "bob-preview"
#: Refusal code while ``bob_sase.swarms.enabled`` is false.
SWARMS_NOT_ENABLED_CODE: Final = "swarms_not_enabled"
SWARMS_NOT_ENABLED_MESSAGE: Final = "swarm blocks are disabled in bob_sase.swarms"
#: Refusal code when swarm blocks are on, but nothing would check their return.
SWARM_ENFORCEMENT_REQUIRED_CODE: Final = "swarm_enforcement_required"
#: Refusals that come from this machine's settings, not from the block.
SWARM_SETTING_CODES: Final[frozenset[str]] = frozenset(
    {SWARMS_NOT_ENABLED_CODE, SWARM_ENFORCEMENT_REQUIRED_CODE}
)
#: Refusal code when the installed sase lacks ``plan_task_swarm``.
SWARM_SUPPORT_UNAVAILABLE_CODE: Final = "swarm_support_unavailable"
SWARM_SUPPORT_UNAVAILABLE_MESSAGE: Final = "swarm_support_unavailable · upgrade sase"
#: Older-sase diagnostic codes that mark a block with swarm syntax.
_SWARM_SYNTAX_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "raw_segment_separator",
        "raw_fan_out",
        "missing_task_dispatch",
    }
)
#: Diagnostic codes that ``plan_task_swarm`` replaces with "what to write instead".
_SWARM_PLANNER_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "unsupported_repeat_directive",
        "unsupported_dispatch_directive",
        "unsupported_if_directive",
        "unsupported_proc_directive",
        "user_identity_directive",
    }
)
#: A recipe that still names the retired ``%dispatch`` directive.
#: The retired directive, with the machine it names when it names one.
_DISPATCH_TOKEN: Final = re.compile(r"(?m)(?:^|\s)%dispatch\b(?::([\w-]+))?")
#: First remaining character after a machine name that still looks like a recipe.
_RECIPE_SIGILS: Final = frozenset("#%+{")

#: Analyzer diagnostic codes that name a Pass 1 ``+project`` override problem.
PROJECT_OVERRIDE_CODES: Final[frozenset[str]] = frozenset(
    {
        "multiple_projects_in_sase_block",
        "multiple_leading_overrides",
        "misplaced_project_override",
        "ambiguous_project_override",
        "disabled_project_override",
        "unresolved_project_override",
    }
)


@dataclass(frozen=True)
class ResolvedSaseBlock:
    """Derived execution metadata for one request's ``sase`` block."""

    present: bool
    digest: str | None
    mode: str
    size: str
    output_stores: tuple[str, ...]
    plan_requested: bool
    linker_requested: bool
    has_command_substitution: bool
    explicit_project: SaseProject | None
    explicit_project_raw: str | None
    #: The recipe sets a model itself (a directive, or a macro sase knows does).
    sets_model: bool = False
    #: The bead the recipe names with ``#for``.
    for_bead: ForBead | None = None
    #: The planned task swarm when the block starts several agents.
    swarm: TaskSwarmPlanFacts | None = None


@dataclass(frozen=True)
class SaseBlockDecision:
    """One request's full ``sase``-block decision.

    ``resolved`` is set only when every check passed. ``derived`` carries the
    metadata Pass 2 derived for a present block even when a later mode
    prerequisite refused it, so previews and scans can show the decision
    for the authored recipe instead of falling back to the bare tag.
    """

    route: Route | None
    resolved: ResolvedSaseBlock | None
    refusals: tuple[Refusal, ...]
    derived: ResolvedSaseBlock | None = None
    swarm: TaskSwarmPlanFacts | None = None

    @property
    def facts(self) -> ResolvedSaseBlock | None:
        """The resolved metadata, else what Pass 2 derived before refusing."""
        return self.resolved if self.resolved is not None else self.derived


def block_size(*, plan_requested: bool) -> str:
    """The bead size for a present block: ``large`` exactly when it plans."""
    return BOB_PLAN_SIZE if plan_requested else BOB_DEFAULT_SIZE


def project_target_wires(
    projects: Sequence[SaseProject],
) -> list[dict[str, Any]]:
    """Core ``ProjectTagTargetWire`` dicts for the enabled project catalog."""
    wires: list[dict[str, Any]] = []
    for project in projects:
        raw = project.raw if isinstance(project.raw, Mapping) else {}
        workflow_type = raw.get("workflow_type")
        wires.append(
            {
                "key": project.key,
                "name": project.name,
                "aliases": list(project.aliases),
                "workflow_type": workflow_type,
                "state": "enabled",
                "workspace_dir": None,
            }
        )
    return wires


def _analyzer_unavailable_refusal() -> Refusal:
    return Refusal(
        "sase_block_analyzer_unavailable",
        "installed sase cannot analyze sase blocks · upgrade sase, or remove "
        "the sase block",
    )


def _swarm_unavailable_refusal() -> Refusal:
    return Refusal(
        SWARM_SUPPORT_UNAVAILABLE_CODE,
        SWARM_SUPPORT_UNAVAILABLE_MESSAGE,
    )


def _swarms_not_enabled_refusal() -> Refusal:
    return Refusal(
        SWARMS_NOT_ENABLED_CODE,
        SWARMS_NOT_ENABLED_MESSAGE,
    )


def _swarm_setting_refusals(
    config: BobSaseConfig, capabilities: Any | None, *, plans: bool
) -> list[Refusal]:
    """Why this machine does not launch swarm blocks, whatever the block says.

    One agent answers for the work of several, so its return has to be checked. A
    swarm that ``plans`` gets the check of the installed sase with its mode.
    """
    if not config.swarms.enabled:
        return [_swarms_not_enabled_refusal()]
    if not config.enforcement.enabled:
        if plans:
            return []  # Plan mode names the same setting.
        return [
            Refusal(
                SWARM_ENFORCEMENT_REQUIRED_CODE,
                "swarm blocks need enforcement enabled",
            )
        ]
    if plans:
        return []
    support = getattr(capabilities, "enforcement", None)
    if support is None:
        from bob_sase.enforcement import detect_enforcement_support

        support = detect_enforcement_support()
    if support.ready:
        return []
    return [
        Refusal(
            "enforcement_support_unavailable",
            "installed sase lacks the return and host-completion support "
            "required for swarm blocks",
        )
    ]


def _diagnostic_refusal(code: str | None) -> Refusal:
    name = code.strip() if isinstance(code, str) and code.strip() else ""
    if not name:
        name = "sase_block_diagnostic"
    if name == "multiple_models_in_sase_block":
        return Refusal(name, "the sase block sets the model twice · keep one")
    if name == "multiple_projects_in_sase_block":
        return Refusal(
            name,
            "a sase block runs in one project · write one task per project, and "
            "name no other project or Patch in a step",
        )
    if name in ("multiple_leading_overrides", "misplaced_project_override"):
        return Refusal(name, "name the project once, at the start of the block")
    return Refusal(
        name,
        f"{name} in sase block · fix the block, or remove the sase block",
    )


def mode_prerequisite_refusals(
    *,
    effective_mode: str,
    is_research_swarm: bool,
    plan_requested: bool,
    dispatch_resolved: bool,
    config: BobSaseConfig,
    capabilities: Any | None,
) -> list[Refusal]:
    """Capability refusals for a derived mode (vault-text-free).

    Planning and research are checked independently: a planning swarm
    (``#research_swarm(plan=true)``) keeps research delivery but needs both
    modes, enforcement, research support, and delegated parent close.
    """
    refusals: list[Refusal] = []
    need_plan = plan_requested or effective_mode == "plan"
    need_research = is_research_swarm or effective_mode == "research"
    if not need_plan and not need_research:
        return refusals
    if need_research:
        if not config.modes.research:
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
    if need_plan:
        if not config.modes.plan:
            refusals.append(
                Refusal(
                    "mode_disabled",
                    "plan recipes are disabled in bob_sase.modes.plan",
                )
            )
        elif not config.enforcement.enabled and not any(
            refusal.code == "enforcement_required" for refusal in refusals
        ):
            # A planning swarm already carries research's enforcement refusal.
            refusals.append(
                Refusal(
                    "plan_enforcement_required",
                    "plan mode needs enforcement enabled",
                )
            )
    if refusals:
        return refusals
    if capabilities is None:
        from bob_sase.enforcement import detect_mode_capabilities

        capabilities = detect_mode_capabilities(
            plan_enabled=need_plan,
            research_enabled=need_research,
        )
    else:
        enforcement_probe = getattr(capabilities, "enforcement", None)
        plan_probe = getattr(capabilities, "plan", None)
        research_probe = getattr(capabilities, "research", None)
        swarm_probe = getattr(capabilities, "research_swarm_macro", None)
        missing = (need_plan or need_research) and enforcement_probe is None
        missing = missing or (need_plan and plan_probe is None)
        missing = missing or (
            need_research and (research_probe is None or swarm_probe is None)
        )
        if missing:
            from bob_sase.enforcement import (
                ModeCapabilities,
                detect_mode_capabilities,
            )

            fresh = detect_mode_capabilities(
                plan_enabled=need_plan,
                research_enabled=need_research,
            )
            capabilities = ModeCapabilities(
                enforcement=(
                    enforcement_probe
                    if enforcement_probe is not None
                    else fresh.enforcement
                ),
                plan=plan_probe if plan_probe is not None else fresh.plan,
                research=(
                    research_probe if research_probe is not None else fresh.research
                ),
                research_swarm_macro=(
                    swarm_probe
                    if swarm_probe is not None
                    else fresh.research_swarm_macro
                ),
            )
    if need_research or need_plan:
        enforcement = getattr(capabilities, "enforcement", None)
        if enforcement is None or not enforcement.ready:
            refusals.append(
                Refusal(
                    "enforcement_support_unavailable",
                    "installed sase lacks the return and host-completion support "
                    "required for this mode",
                )
            )
    if need_plan:
        plan = getattr(capabilities, "plan", None)
        if plan is None or not plan.ready:
            refusals.append(
                Refusal(
                    "delegated_close_unavailable",
                    "installed sase lacks delegated parent close support required "
                    "for plan mode",
                )
            )
    if need_research:
        research = getattr(capabilities, "research", None)
        if research is None or not research.ready:
            refusals.append(
                Refusal(
                    "research_lookup_unavailable",
                    "installed sase lacks research lookup support required for "
                    "research mode",
                )
            )
        swarm_ok = getattr(capabilities, "research_swarm_macro", None) is True
        if not swarm_ok and not dispatch_resolved:
            refusals.append(
                Refusal(
                    "research_swarm_unavailable",
                    "installed sase lacks the #research_swarm macro required for "
                    "research mode",
                )
            )
    return refusals


def analyze_request_sase_block(
    request: AgentRequest,
    *,
    projects: Sequence[SaseProject],
    config: BobSaseConfig,
    analyzer: Any | None = None,
    capabilities: Any | None = None,
    mode: str | None = None,
    swarm_planner: Any | None = None,
) -> tuple[Route | None, ResolvedSaseBlock | None, list[Refusal]]:
    """Route ``request`` through its ``sase`` block (fail closed).

    Returns ``(route, resolved, refusals)``: on success ``refusals`` is empty
    and ``resolved`` carries the derived mode/size/stores/cmdsub flags; on
    failure ``resolved`` is ``None`` and ``refusals`` holds at least one
    vault-text-free refusal. ``route`` is set whenever routing succeeded,
    even when a later Pass 2 check refused. :func:`decide_sase_block` also
    reports what Pass 2 derived for a refused block.
    """
    decision = decide_sase_block(
        request,
        projects=projects,
        config=config,
        analyzer=analyzer,
        capabilities=capabilities,
        mode=mode,
        swarm_planner=swarm_planner,
    )
    return (decision.route, decision.resolved, list(decision.refusals))


@dataclass(frozen=True, repr=False)
class RoutedBlock:
    """A present block after discovery, ready for project-specific analysis."""

    route: Route
    text: str
    analyzer: Any
    wires: list[dict[str, Any]]
    named: ForBead | None
    explicit_project: SaseProject | None
    explicit_raw: str | None
    discovery: SaseBlockAnalysisFacts | None = None


def route_sase_block(
    request: AgentRequest,
    *,
    projects: Sequence[SaseProject],
    config: BobSaseConfig,
    analyzer: Any | None = None,
    mode: str | None = None,
) -> RoutedBlock | SaseBlockDecision:
    """Settle the route without macros. Refusals and absent blocks end here."""
    from bob_sase.sase_api import SaseApiError, SaseBlockAnalyzerUnavailableError

    # Retired spellings refuse before block analysis or mode overrides. Keep
    # the authored block intact so a person can resolve any conflict.
    retired = retired_tag_refusal(request)
    if retired is not None:
        return _refused(None, retired)
    # Invalid block guard: never fall back to bare ``#agent``.
    if request.sase_block.is_invalid:
        code: str | None = None
        for item in request.sase_block.diagnostics:
            if isinstance(item.code, str) and item.code.strip():
                code = item.code.strip()
                break
        if code is None:
            code = "invalid_sase_block"
        return _refused(None, _diagnostic_refusal(code))

    if request.sase_block.is_present:
        authored = request.sase_block.text or ""
        dispatch_refusal = _dispatch_directive_refusal(request, authored)
        if dispatch_refusal is not None:
            return _refused(None, dispatch_refusal)
        old_client = _old_client_machine_payload(authored, request.configured_machines)
        if old_client is not None:
            return _refused(
                None,
                Refusal(
                    "old_client_machine_payload",
                    f"write %sase:{old_client} instead of a bare machine name",
                ),
            )

    # Absent block: legacy routing and mode-derived stores.
    if request.sase_block.is_absent:
        absent_mode = dispatch_mode(request.mode if mode is None else mode)
        routed = route_request(request, projects, config.routes)
        if isinstance(routed, Refusal):
            return _refused(None, routed)
        stores = MODE_STORES.get(absent_mode, ("beads", "agents", "primary"))
        resolved = ResolvedSaseBlock(
            present=False,
            digest=None,
            mode=absent_mode,
            size=mode_size(absent_mode),
            output_stores=tuple(stores),
            plan_requested=False,
            linker_requested=False,
            has_command_substitution=False,
            explicit_project=None,
            explicit_project_raw=None,
        )
        return SaseBlockDecision(routed, resolved, ())

    # Present block: two-pass static analysis.
    text = request.sase_block.text
    assert isinstance(text, str) and text
    if analyzer is None:
        from bob_sase.sase_api import SaseBlockAnalyzerImpl

        analyzer = SaseBlockAnalyzerImpl()
    wires = project_target_wires(projects)
    try:
        discovery = analyzer.analyze(
            text, include_macros=False, project_targets=wires, allow_swarms=True
        )
    except SaseBlockAnalyzerUnavailableError:
        return _refused(None, _analyzer_unavailable_refusal())
    except SaseApiError:
        return _refused(None, _diagnostic_refusal("sase_block_diagnostic"))
    # Before sase's own errors: most bad forms of ``#for`` are one of those, too.
    named = read_for(discovery, text)
    if isinstance(named, Refusal):
        return _refused(None, named)
    blocking_errors = [
        err
        for err in discovery.errors
        if err.code not in _SWARM_SYNTAX_ERROR_CODES
        and err.code not in _SWARM_PLANNER_ERROR_CODES
    ]
    if blocking_errors:
        return _refused(None, _diagnostic_refusal(blocking_errors[0].code))
    top = discovery.top_level_project_refs
    explicit_project: SaseProject | None = None
    explicit_raw: str | None = None
    route: Route | None = None
    if top:
        targets = {ref.target for ref in top}
        if len(targets) != 1:
            return _refused(
                None, _diagnostic_refusal("multiple_projects_in_sase_block")
            )
        token = next(iter(targets))
        identity: str | None = None
        identities = {ref.identity for ref in top if ref.identity}
        if len(identities) == 1:
            only = next(iter(identities))
            if isinstance(only, str) and only.strip():
                identity = only.strip()
        key = identity or token
        found = find_projects(projects, key)
        if not found and key != token:
            found = find_projects(projects, token)
        if not found:
            return _refused(
                None,
                Refusal(
                    "sase_block_unknown_project",
                    f"unknown +project {token} in sase block"
                    f"{machine_suffix(request)} · fix the "
                    "+project override, or remove the sase block",
                ),
            )
        if len(found) > 1:
            return _refused(
                None, ambiguous_route(token, residence_stem(request), found)
            )
        explicit_project = found[0]
        explicit_raw = token
        route = Route(explicit_project, "sase_block", residence_stem(request), token)
    if named is not None:
        owner = route_for(named, projects, explicit=explicit_project, refs=top)
        if isinstance(owner, Refusal):
            return _refused(None, owner)
        route = Route(owner, "sase_block", residence_stem(request), named.bead_id)
    elif route is None:
        routed = route_request(request, projects, config.routes)
        if isinstance(routed, Refusal):
            return _refused(None, routed)
        route = routed
    assert route is not None
    return RoutedBlock(
        route,
        text,
        analyzer,
        wires,
        named,
        explicit_project,
        explicit_raw,
        discovery=discovery,
    )


def decide_sase_block(
    request: AgentRequest,
    *,
    projects: Sequence[SaseProject],
    config: BobSaseConfig,
    analyzer: Any | None = None,
    capabilities: Any | None = None,
    mode: str | None = None,
    swarm_planner: Any | None = None,
) -> SaseBlockDecision:
    """The full :class:`SaseBlockDecision` for ``request`` (fail closed)."""
    from bob_sase.sase_api import (
        SaseApiError,
        SaseBlockAnalyzerUnavailableError,
        TaskSwarmPlanFacts,
        TaskSwarmPlannerUnavailableError,
        TaskSwarmRefusalFacts,
    )

    first_pass = route_sase_block(
        request, projects=projects, config=config, analyzer=analyzer, mode=mode
    )
    if isinstance(first_pass, SaseBlockDecision):
        return first_pass
    route, text, named = first_pass.route, first_pass.text, first_pass.named
    try:
        analysis = first_pass.analyzer.analyze(
            text,
            project=route.project.key,
            include_macros=True,
            project_targets=first_pass.wires,
            allow_swarms=True,
        )
    except SaseBlockAnalyzerUnavailableError:
        return _refused(route, _analyzer_unavailable_refusal())
    except SaseApiError:
        return _refused(route, _diagnostic_refusal("sase_block_diagnostic"))

    discovery_errors = (
        first_pass.discovery.errors if first_pass.discovery is not None else ()
    )
    error_codes = {
        *(err.code for err in discovery_errors),
        *(err.code for err in analysis.errors),
    }
    has_swarm_syntax_error = bool(error_codes & _SWARM_SYNTAX_ERROR_CODES)
    has_planner_error = bool(error_codes & _SWARM_PLANNER_ERROR_CODES) or (
        bool(analysis.dispatch_macros) and "competing_workers" in error_codes
    )
    is_multi_agent = bool(getattr(analysis, "is_multi_agent", False))
    needs_swarm_check = (
        is_multi_agent
        or has_swarm_syntax_error
        or has_planner_error
        or any(d.canonical_name == "if" for d in analysis.directives)
        or "#!" in text
        or "{%" in text
        or "{{" in text
    )
    planner = swarm_planner
    if planner is None:
        # The one that comes with the analyzer reads the same sase.
        planner = getattr(first_pass.analyzer, "swarm_planner", None)

    swarm: TaskSwarmPlanFacts | None = None
    if planner is not None and (needs_swarm_check or swarm_planner is not None):
        try:
            swarm = planner.plan(
                text,
                bead_id=PREVIEW_SWARM_BEAD_ID,
                project=route.project.key,
            )
            if swarm is not None and swarm.plans:
                # A bead that plans is large, and its size decides who drafts.
                swarm = planner.plan(
                    text,
                    bead_id=PREVIEW_SWARM_BEAD_ID,
                    project=route.project.key,
                    size=block_size(plan_requested=True),
                )
        except TaskSwarmPlannerUnavailableError:
            if is_multi_agent or has_swarm_syntax_error:
                unavailable = _swarm_unavailable_refusal()
                return SaseBlockDecision(
                    route,
                    None,
                    (unavailable,),
                    swarm=TaskSwarmPlanFacts(
                        bead_id=PREVIEW_SWARM_BEAD_ID,
                        refusal=TaskSwarmRefusalFacts(
                            unavailable.code, unavailable.message
                        ),
                    ),
                )
        except SaseApiError:
            return _refused(route, _diagnostic_refusal("sase_block_diagnostic"))

    if swarm is not None:
        if swarm.refusal is not None:
            return SaseBlockDecision(
                route,
                None,
                (Refusal(swarm.refusal.code, swarm.refusal.message),),
                swarm=swarm,
            )
        if named is None and any(
            macro.resolved_name == FOR_MACRO for macro in analysis.macros
        ):
            return SaseBlockDecision(route, None, (unreadable_for(),), swarm=swarm)
        if analysis.has_unresolved_controls:
            return SaseBlockDecision(
                route,
                None,
                (_diagnostic_refusal("sase_block_unresolved_controls"),),
                swarm=swarm,
            )
        # Only the owner can plan, so this is the mode of the whole swarm.
        plan_requested = swarm.plans
        effective_mode = "plan" if plan_requested else "direct"
        # Everything that any member could write to decides who may see the task.
        stores = tuple(dict.fromkeys((*swarm.output_stores, *analysis.output_stores)))
        if not stores:
            return SaseBlockDecision(
                route,
                None,
                (_diagnostic_refusal("sase_block_diagnostic"),),
                swarm=swarm,
            )
        if not swarm.fingerprint or swarm.owner_name is None:
            # Nothing could say later that the same agents start, or who returns.
            return SaseBlockDecision(
                route, None, (_swarm_unavailable_refusal(),), swarm=swarm
            )
        derived = ResolvedSaseBlock(
            present=True,
            digest=sase_block_digest(text),
            mode=effective_mode,
            size=block_size(plan_requested=plan_requested),
            output_stores=stores,
            plan_requested=plan_requested,
            linker_requested=False,
            has_command_substitution=bool(analysis.has_command_substitution),
            explicit_project=first_pass.explicit_project,
            explicit_project_raw=first_pass.explicit_raw,
            sets_model=analysis.sets_model,
            for_bead=(None if named is None else replace(named, research_only=False)),
            swarm=swarm,
        )
        refusals = _swarm_setting_refusals(config, capabilities, plans=plan_requested)
        refusals.extend(
            mode_prerequisite_refusals(
                effective_mode=effective_mode,
                is_research_swarm=False,
                plan_requested=plan_requested,
                dispatch_resolved=False,
                config=config,
                capabilities=capabilities,
            )
        )
        if named is not None and not sase_api.bead_attach_available():
            refusals.append(cannot_attach())
        return SaseBlockDecision(
            route,
            None if refusals else derived,
            tuple(refusals),
            derived,
            swarm=swarm,
        )

    if is_multi_agent and not analysis.dispatch_macros:
        # Reduced to a single agent (for example by ``%if(should_run=false)``):
        # verify against the strict single-worker analyzer that launch uses.
        try:
            analysis = first_pass.analyzer.analyze(
                text,
                project=route.project.key,
                include_macros=True,
                project_targets=first_pass.wires,
                allow_swarms=False,
            )
        except SaseBlockAnalyzerUnavailableError:
            return _refused(route, _analyzer_unavailable_refusal())
        except SaseApiError:
            return _refused(route, _diagnostic_refusal("sase_block_diagnostic"))

    if analysis.has_errors:
        first = analysis.errors[0]
        return _refused(route, _diagnostic_refusal(first.code))
    if discovery_errors:
        return _refused(route, _diagnostic_refusal(discovery_errors[0].code))
    if named is None and any(
        macro.resolved_name == FOR_MACRO for macro in analysis.macros
    ):
        # An alias of ``#for``, which only this pass can tell.
        return _refused(route, unreadable_for())
    if analysis.has_unresolved_controls:
        return _refused(route, _diagnostic_refusal("sase_block_unresolved_controls"))
    dispatch_macros = analysis.dispatch_macros
    worker_macros = analysis.worker_macros
    planning_markers = analysis.planning_markers
    if len(dispatch_macros) > 1:
        return _refused(route, _diagnostic_refusal("sase_block_multiple_swarms"))
    if dispatch_macros and (worker_macros or planning_markers):
        return _refused(route, _diagnostic_refusal("sase_block_invalid_composition"))
    if len(worker_macros) > 1:
        return _refused(route, _diagnostic_refusal("sase_block_competing_workers"))
    forbidden = any(item.is_identity for item in analysis.directives) or any(
        item.canonical_name == "repeat" for item in analysis.directives
    )
    if forbidden:
        return _refused(route, _diagnostic_refusal("sase_block_forbidden_directive"))
    is_research_swarm = bool(dispatch_macros) and all(
        macro.task_dispatch is not None
        and macro.task_dispatch.delivery_kind == "research"
        for macro in dispatch_macros
    )
    plan_requested = analysis.plan_requested is True
    linker_requested = analysis.linker_requested is True
    if is_research_swarm:
        effective_mode = "research"
    elif plan_requested:
        effective_mode = "plan"
    else:
        effective_mode = "direct"
    stores = tuple(analysis.output_stores)
    if not stores:
        return _refused(route, _diagnostic_refusal("sase_block_diagnostic"))
    derived = ResolvedSaseBlock(
        present=True,
        digest=sase_block_digest(text),
        mode=effective_mode,
        size=block_size(plan_requested=plan_requested),
        output_stores=stores,
        plan_requested=plan_requested,
        linker_requested=linker_requested,
        has_command_substitution=bool(analysis.has_command_substitution),
        explicit_project=first_pass.explicit_project,
        explicit_project_raw=first_pass.explicit_raw,
        sets_model=analysis.sets_model,
        for_bead=(
            None
            if named is None
            else replace(named, research_only=is_research_swarm and not plan_requested)
        ),
    )
    dispatch_resolved = bool(dispatch_macros) and all(
        macro.resolved_name is not None for macro in dispatch_macros
    )
    mode_refusals = mode_prerequisite_refusals(
        effective_mode=effective_mode,
        is_research_swarm=is_research_swarm,
        plan_requested=plan_requested,
        dispatch_resolved=dispatch_resolved,
        config=config,
        capabilities=capabilities,
    )
    if named is not None and not sase_api.bead_attach_available():
        mode_refusals.append(cannot_attach())
    if mode_refusals:
        return SaseBlockDecision(route, None, tuple(mode_refusals), derived)
    return SaseBlockDecision(route, derived, (), derived)


def _dispatch_directive_refusal(request: AgentRequest, text: str) -> Refusal | None:
    found = _DISPATCH_TOKEN.search(text)
    if found is None:
        return None
    configured = {name.casefold(): name for name in request.configured_machines}
    target = (
        configured.get((found.group(1) or "").casefold())
        or request.machine.name
        or request.machine.owner
        or "machine"
    )
    return Refusal(
        "dispatch_directive",
        f"%dispatch is retired · write %sase:{target} instead",
    )


def _old_client_machine_payload(text: str, configured: tuple[str, ...]) -> str | None:
    """A bare machine name, or a machine name plus a recipe sigil.

    Ordinary prose such as ``apollo disk is full`` is not an old-client payload.
    """
    if not configured:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    first, _, rest = stripped.partition("\n")
    token = first.strip().split(None, 1)[0] if first.strip() else ""
    names = {name.casefold(): name for name in configured}
    match = names.get(token.casefold())
    if match is None:
        return None
    remainder = (first.strip()[len(token) :] + "\n" + rest).strip()
    if remainder and remainder[0] not in _RECIPE_SIGILS:
        return None
    return match


def _refused(route: Route | None, refusal: Refusal) -> SaseBlockDecision:
    return SaseBlockDecision(route, None, (refusal,))


__all__ = [
    "PREVIEW_SWARM_BEAD_ID",
    "PROJECT_OVERRIDE_CODES",
    "SWARMS_NOT_ENABLED_CODE",
    "SWARMS_NOT_ENABLED_MESSAGE",
    "SWARM_ENFORCEMENT_REQUIRED_CODE",
    "SWARM_SETTING_CODES",
    "SWARM_SUPPORT_UNAVAILABLE_CODE",
    "SWARM_SUPPORT_UNAVAILABLE_MESSAGE",
    "ResolvedSaseBlock",
    "RoutedBlock",
    "SaseBlockDecision",
    "analyze_request_sase_block",
    "block_size",
    "decide_sase_block",
    "mode_prerequisite_refusals",
    "project_target_wires",
    "route_sase_block",
]
