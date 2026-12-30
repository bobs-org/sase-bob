"""Claim an existing Bob bead for a running agent by bead ID or plan.

Used by :func:`bob_sase.claim.claim_for_running_agent` whenever the caller passes a
Bob bead ID (``bob-cli-1``) or a plan (``plan:202612/…``, path, or name) instead of
a Bob task locator.

The takeover rule itself lives in SASE (:func:`sase.agent.running_bead_claim` and
:func:`sase.agent.bead_takeover.refuse_held_bead`), and plan resolution shares
:func:`sase.plan_target.resolve_plan_target` with ``sase plan approve`` and
``#coder:<plan>``. After a takeover, this binds the running turn to the bead,
resumes a Failed card through ``bob agents update --resume`` (skipped when bob
lacks ``--resume``) and points the ledger at the new run through
:meth:`bob_sase.ledger.Ledger.take_over`, and prints the same return instructions
that a fresh claim prints.

SASE's refusals and its takeover notice are printed word for word. They name commands
to run and places to look at, and a bead ID, an agent name or a path may hold a
project key.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from bob_sase.config import BobSaseConfig
from bob_sase.draft import FENCED_INSTRUCTIONS_LEAD_IN
from bob_sase.enforcement import is_research_planner
from bob_sase.errors import BobCommandError
from bob_sase.gateway import bob_supports_resume
from bob_sase.intake import DIRECT_MODE, Directory
from bob_sase.launch import host_slug, project_label
from bob_sase.ledger import (
    Clock,
    IllegalTransitionError,
    Ledger,
    LedgerState,
    Request,
    StaleStateError,
    ledger_path,
    open_ledger,
    readonly_ledger,
)
from bob_sase.ledger.rows import iso, merged_facts
from bob_sase.mirror import unreadable_instructions
from bob_sase.models import AgentNote, AgentRequest
from bob_sase.sase_api import (
    BeadRecord,
    Beads,
    BeadTakeoverRefused,
    PlanResolver,
    RunningBeadClaimer,
    SaseApiError,
    SasePlanResolver,
    SaseRunningBeadClaimer,
    TurnBeadConflictError,
    same_agent_owner,
)
from bob_sase.task_types import (
    AGENT_INSTRUCTIONS_FIELD,
    BOB_MODES,
    BOB_TASK_TYPE,
    is_question_bead,
)

if TYPE_CHECKING:
    from bob_sase.claim import (
        ClaimBob,
        ClaimResult,
        TurnBeadBinder,
        _CallerContext,
    )

S = LedgerState

_BEAD_ID_RE: Final = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*-[0-9a-z]+(?:\.\d+)*$")
_PLAN_PREFIXES: Final = ("plan:", "plans:", "@plan:", "@plans:")
_CARD_RESUME_SKIP_CODES: Final = frozenset(
    {
        "wrong_machine",
        "not_writer",
        "run_logged",
        "state_conflict",
        "state_regression",
        "agent_note_missing",
    }
)


@dataclass(frozen=True)
class _ResolvedBead:
    bead_id: str
    project_key: str
    bead: BeadRecord
    from_plan: bool


def is_task_locator(value: str) -> bool:
    """Whether *value* is a Bob task locator rather than a bead ID or plan."""
    if value.startswith("[[") or "#^" in value:
        return True
    if "@" in value and not value.startswith("@"):
        return True
    return ":" in value and not value.lower().startswith(_PLAN_PREFIXES)


def is_explicit_plan(value: str) -> bool:
    """Whether *value* explicitly names a plan file or plan reference."""
    lower = value.lower()
    return (
        lower.startswith(_PLAN_PREFIXES)
        or lower.endswith(".md")
        or "/" in value
        or value.startswith("~")
    )


def looks_like_bead_id(value: str) -> bool:
    """Whether *value* has the shape of a full SASE bead ID."""
    return _BEAD_ID_RE.fullmatch(value) is not None


def claim_existing_for_running_agent(
    target_text: str,
    *,
    requested_mode: str,
    dry_run: bool,
    caller: _CallerContext,
    config: BobSaseConfig,
    env: Mapping[str, str],
    bob: ClaimBob,
    directory: Directory,
    beads: Beads,
    binder: TurnBeadBinder,
    plans: PlanResolver | None = None,
    bead_claim: RunningBeadClaimer | None = None,
    clock: Clock | None = None,
    new_request_id: Callable[[], str] | None = None,
    wait_seconds: float = 15.0,
) -> ClaimResult:
    """Validate and attach a running root agent to an existing Bob bead or plan."""
    from bob_sase.claim import (
        ClaimResult,
        _clean_text,
        _delivery_instructions,
        _reserved_linker,
    )

    plan_resolver = plans or SasePlanResolver()
    claimer = bead_claim or SaseRunningBeadClaimer()

    resolved = _resolve_target(
        target_text,
        caller=caller,
        directory=directory,
        beads=beads,
        plans=plan_resolver,
        bead_claim=claimer,
    )
    if isinstance(resolved, ClaimResult):
        return resolved

    bead_id = resolved.bead_id
    project_key = resolved.project_key
    bead = resolved.bead
    project_name = _project_display_name(directory, project_key)

    disk_bead_id = _clean_text(caller.facts.meta.get("bead_id"))
    if disk_bead_id is not None and disk_bead_id != bead_id:
        return ClaimResult(
            status="refused",
            reason="already_bound",
            message="agent_meta.json already has an unrelated bead_id binding",
            bead_id=bead_id,
            project=project_name,
        )

    if bead.task_type != BOB_TASK_TYPE:
        return _not_a_bob_bead_refusal(bead, project_name=project_name)

    if caller.facts.project_key is None:
        return ClaimResult(
            status="refused",
            reason="project_mismatch",
            message=(
                f"running agent has no SASE project context; bead {bead_id} "
                f"belongs to {project_name}"
            ),
            bead_id=bead_id,
            project=project_name,
        )
    if project_key != caller.facts.project_key:
        running = caller.facts.project or "unknown"
        return ClaimResult(
            status="refused",
            reason="project_mismatch",
            message=(
                f"bead {bead_id} belongs to {project_name}, which does not match "
                f"running agent project {running}"
            ),
            bead_id=bead_id,
            project=project_name,
        )

    note = _read_agent_note(bob, bead_id)
    req: Request | None = None
    active_conflict: Request | None = None
    can_resume = False

    assert caller.facts.agent is not None
    session = _clean_text(caller.facts.meta.get("agent_session")) or _clean_text(
        caller.facts.meta.get("agent_family")
    )

    with readonly_ledger(ledger_path(env)) as ledger:
        if ledger is not None:
            req = ledger.request_for_bead(bead_id)
            can_resume = req is not None and _may_resume_card(ledger, req, note)
            active_conflict = _other_active_request(
                ledger,
                bead_id=bead_id,
                req_mode=_effective_req_mode(req, bead),
                caller=caller,
            )

    req_mode = _effective_req_mode(req, bead)
    visibility = (
        req.visibility
        if req is not None
        else (note.visibility if note is not None else None)
    )
    if req_mode == "research" and caller.is_fanout and caller.lead_agent is not None:
        worker_agent = caller.lead_agent
        caller_owns_bead = caller.facts.agent == caller.lead_agent or (
            not caller.planner_owns and caller.facts.agent == caller.linker_agent
        )
    else:
        worker_agent = caller.facts.agent
        caller_owns_bead = True

    note_stem = (
        bead_id if (note is not None or (req is not None and req.has_note)) else None
    )
    task_locator = (note.task if note is not None else None) or (
        req.anchor if req is not None else None
    )

    if _is_declined(bead, req, note):
        return ClaimResult(
            status="refused",
            reason="declined",
            message=f"bead {bead_id}'s run was declined",
            hint="use Request changes on the Agent Card in Bob to start a new run",
            bead_id=bead_id,
            request_id=req.request_id if req is not None else None,
            mode=req_mode,
            project=project_name,
            visibility=visibility,
            note_stem=note_stem,
            worker_agent=worker_agent,
            lead_agent=caller.lead_agent,
            locator=task_locator,
        )

    if bead.is_closed:
        return ClaimResult(
            status="refused",
            reason="bead_closed",
            message=_closed_bead_message(bead),
            hint=(
                "if there is more to do, reopen it first with: "
                f"sase bead open {bead_id}"
            ),
            bead_id=bead_id,
            request_id=req.request_id if req is not None else None,
            mode=req_mode,
            project=project_name,
            visibility=visibility,
            note_stem=note_stem,
            worker_agent=worker_agent,
            lead_agent=caller.lead_agent,
            locator=task_locator,
        )

    if active_conflict is not None:
        return ClaimResult(
            status="conflict",
            reason="worker_already_attached",
            message=f"{worker_agent} is already attached to another active task",
            bead_id=bead_id,
            request_id=req.request_id if req is not None else None,
            mode=req_mode,
            project=project_name,
            visibility=visibility,
            note_stem=note_stem,
            worker_agent=worker_agent,
            lead_agent=caller.lead_agent,
            locator=task_locator,
        )

    delivery_mode = _delivery_mode(
        requested_mode=requested_mode,
        req_mode=req_mode,
        from_plan=resolved.from_plan,
        solo_planning_swarm=(
            not caller.is_fanout and _is_planning_swarm_request(req, bead)
        ),
    )
    use_linker = (
        False
        if (delivery_mode == "research" and not caller.is_fanout)
        else (
            _reserved_linker(req, config) if req is not None else config.research.linker
        )
    )

    owner_names = {item for item in (worker_agent, session) if item}
    owner_matches = (
        bead.in_progress
        and bead.assignee is not None
        and any(same_agent_owner(bead.assignee, item) for item in owner_names)
    )
    turn_bound = not caller_owns_bead or disk_bead_id == bead_id
    needs_resume = can_resume and bob_supports_resume(bob)

    if owner_matches and turn_bound and not needs_resume:
        if dry_run:
            return ClaimResult(
                status="dry_run",
                reason="already_attached",
                message=f"would replay existing attachment on {bead_id}",
                bead_id=bead_id,
                request_id=req.request_id if req is not None else None,
                mode=req_mode,
                project=project_name,
                visibility=visibility,
                note_stem=note_stem,
                worker_agent=worker_agent,
                lead_agent=caller.lead_agent,
                locator=task_locator,
            )
        claim_line = _read_task_for_instructions(bob, task_locator)
        return ClaimResult(
            status="already_attached",
            reason="already_attached",
            message=f"already attached to {bead_id}",
            bead_id=bead_id,
            request_id=req.request_id if req is not None else None,
            mode=req_mode,
            project=project_name,
            visibility=visibility,
            note_stem=note_stem,
            worker_agent=worker_agent,
            lead_agent=caller.lead_agent,
            delivery_instructions=_delivery_instructions(
                bead_id,
                works_on=bead.works_on,
                mode=delivery_mode,
                enforced=(
                    req.enforced if req is not None else config.enforcement.enabled
                ),
                research_linker=use_linker,
                planner_owns=caller.planner_owns,
                is_owner=caller_owns_bead,
                is_linker=caller.facts.agent == caller.linker_agent,
                question=_is_question(bead, claim_line),
                email=_is_email(bead, claim_line),
                todo_count=claim_line.todo_count if claim_line is not None else 0,
                instructions=caller_owns_bead and _has_instructions(bead),
                unreadable=(
                    len(unreadable_instructions(claim_line))
                    if claim_line is not None
                    else 0
                ),
            ),
            locator=task_locator,
        )

    if dry_run:
        try:
            claimer.check_takeover(
                project_key,
                bead_id,
                agent_name=worker_agent,
                session=session,
            )
        except BeadTakeoverRefused as exc:
            return ClaimResult(
                status="refused",
                reason="takeover_refused",
                message=exc.message,
                hint=exc.hint,
                bead_id=bead_id,
                request_id=req.request_id if req is not None else None,
                mode=req_mode,
                project=project_name,
                visibility=visibility,
                note_stem=note_stem,
                worker_agent=worker_agent,
                lead_agent=caller.lead_agent,
                locator=task_locator,
            )
        except SaseApiError as exc:
            if _is_import_unavailable(exc):
                return ClaimResult(
                    status="refused",
                    reason="takeover_unavailable",
                    message="this sase cannot check bead takeover for a running agent",
                    hint="update sase",
                    bead_id=bead_id,
                    project=project_name,
                )
            raise
        return ClaimResult(
            status="dry_run",
            reason="would_attach",
            message=f"would attach {worker_agent} to {bead_id}",
            bead_id=bead_id,
            request_id=req.request_id if req is not None else None,
            mode=req_mode,
            project=project_name,
            visibility=visibility,
            note_stem=note_stem,
            worker_agent=worker_agent,
            lead_agent=caller.lead_agent,
            locator=task_locator,
        )

    assert caller.facts.artifacts_dir is not None
    assert caller.facts.run is not None
    try:
        outcome = claimer.claim(
            project_key,
            bead_id,
            agent_name=worker_agent,
            artifacts_dir=caller.facts.artifacts_dir,
            session=session,
            run_id=caller.facts.run,
        )
    except BeadTakeoverRefused as exc:
        return ClaimResult(
            status="refused",
            reason="takeover_refused",
            message=exc.message,
            hint=exc.hint,
            bead_id=bead_id,
            request_id=req.request_id if req is not None else None,
            mode=req_mode,
            project=project_name,
            visibility=visibility,
            note_stem=note_stem,
            worker_agent=worker_agent,
            lead_agent=caller.lead_agent,
            locator=task_locator,
        )
    except SaseApiError as exc:
        if _is_import_unavailable(exc):
            return ClaimResult(
                status="refused",
                reason="takeover_unavailable",
                message="this sase cannot claim a bead for a running agent",
                hint="update sase",
                bead_id=bead_id,
                project=project_name,
            )
        raise

    bead = outcome.bead
    notice = outcome.notice or None

    if caller_owns_bead:
        try:
            binder(caller.facts.artifacts_dir, bead_id, env=env)
        except TurnBeadConflictError:
            return ClaimResult(
                status="conflict",
                reason="turn_bead_conflict",
                message="turn already has a conflicting bead association",
                bead_id=bead_id,
                request_id=req.request_id if req is not None else None,
                mode=req_mode,
                project=project_name,
                visibility=visibility,
                note_stem=note_stem,
                worker_agent=worker_agent,
                lead_agent=caller.lead_agent,
                locator=task_locator,
            )

    if ledger_path(env).is_file():
        with open_ledger(
            env,
            clock=clock,
            new_request_id=new_request_id,
            wait_seconds=wait_seconds,
        ) as ledger:
            req = _resume_card_and_ledger(
                ledger=ledger,
                bob=bob,
                bead_id=bead_id,
                note=note,
                worker_agent=worker_agent,
                worker_run=caller.facts.run,
                model=caller.facts.model,
                env=env,
            )

    claim_line = _read_task_for_instructions(bob, task_locator)
    instructions = _delivery_instructions(
        bead_id,
        works_on=bead.works_on,
        mode=delivery_mode,
        enforced=req.enforced if req is not None else config.enforcement.enabled,
        research_linker=(
            False
            if (delivery_mode == "research" and not caller.is_fanout)
            else (
                _reserved_linker(req, config)
                if req is not None
                else config.research.linker
            )
        ),
        planner_owns=caller.planner_owns,
        is_owner=caller_owns_bead,
        is_linker=caller.facts.agent == caller.linker_agent,
        question=_is_question(bead, claim_line),
        email=_is_email(bead, claim_line),
        todo_count=claim_line.todo_count if claim_line is not None else 0,
        instructions=caller_owns_bead and _has_instructions(bead),
        unreadable=(
            len(unreadable_instructions(claim_line)) if claim_line is not None else 0
        ),
    )
    return ClaimResult(
        status="attached",
        reason="attached",
        message=f"attached {worker_agent} to {bead_id}",
        bead_id=bead_id,
        request_id=req.request_id if req is not None else None,
        mode=req_mode,
        project=project_name,
        visibility=visibility,
        note_stem=note_stem,
        worker_agent=worker_agent,
        lead_agent=caller.lead_agent,
        delivery_instructions=instructions,
        notice=notice,
        locator=task_locator,
    )


# --------------------------------------------------------------------------- #
# Target resolution
# --------------------------------------------------------------------------- #


def _resolve_target(
    target: str,
    *,
    caller: _CallerContext,
    directory: Directory,
    beads: Beads,
    plans: PlanResolver,
    bead_claim: RunningBeadClaimer,
) -> _ResolvedBead | ClaimResult:
    from bob_sase.claim import ClaimResult

    if is_explicit_plan(target):
        selector = (
            target[1:] if target.lower().startswith(("@plan:", "@plans:")) else target
        )
        return _resolve_from_plan(
            selector, directory=directory, beads=beads, plans=plans
        )

    if looks_like_bead_id(target):
        found = _find_bead(
            target,
            caller_project=caller.facts.project_key,
            beads=beads,
            bead_claim=bead_claim,
        )
        if found is not None:
            return found
        # A bare hyphenated plan name (e.g. `bob-cli-fix`) also matches the bead
        # regex; fall back to plan lookup when no bead exists under that ID.
        plan_candidates = _locate_plans_optional(plans, target)
        if len(plan_candidates) == 1:
            return _resolve_plan_file(
                plan_candidates[0], directory=directory, beads=beads, plans=plans
            )
        if len(plan_candidates) > 1:
            return _ambiguous_plan_refusal(target, plan_candidates)
        return ClaimResult(
            status="refused",
            reason="bead_not_found",
            message=f"bead {target} was not found",
            hint="pass a full Bob bead ID, a plan, or a Bob task locator",
            bead_id=target,
        )

    try:
        candidates = plans.locate(target)
    except SaseApiError as exc:
        if _is_import_unavailable(exc):
            return ClaimResult(
                status="refused",
                reason="plan_lookup_unavailable",
                message="this sase cannot resolve plans for a running agent",
                hint="update sase",
            )
        raise
    if len(candidates) == 1:
        return _resolve_plan_file(
            candidates[0], directory=directory, beads=beads, plans=plans
        )
    if len(candidates) > 1:
        return _ambiguous_plan_refusal(target, candidates)
    return ClaimResult(
        status="refused",
        reason="invalid_locator",
        message=f"{target!r} is not a Bob task locator, bead ID, or plan",
        hint="pass a task locator (note:id or [[note#^id]]), a Bob bead ID, or a plan",
    )


def _locate_plans_optional(plans: PlanResolver, selector: str) -> tuple[Path, ...]:
    try:
        return plans.locate(selector)
    except SaseApiError as exc:
        if _is_import_unavailable(exc):
            return ()
        raise


def _find_bead(
    bead_id: str,
    *,
    caller_project: str | None,
    beads: Beads,
    bead_claim: RunningBeadClaimer,
) -> _ResolvedBead | None:
    keys = bead_claim.project_keys(bead_id)
    ordered = sorted(keys)
    if caller_project is not None and caller_project in keys:
        ordered = [caller_project, *(key for key in ordered if key != caller_project)]
    for fresh in (False, True):
        for project_key in ordered:
            found = beads.bead(project_key, bead_id, fresh=fresh)
            if found is not None:
                return _ResolvedBead(
                    bead_id=found.id,
                    project_key=project_key,
                    bead=found,
                    from_plan=False,
                )
    return None


def _resolve_from_plan(
    selector: str,
    *,
    directory: Directory,
    beads: Beads,
    plans: PlanResolver,
) -> _ResolvedBead | ClaimResult:
    from bob_sase.claim import ClaimResult

    try:
        candidates = plans.locate(selector)
    except SaseApiError as exc:
        if _is_import_unavailable(exc):
            return ClaimResult(
                status="refused",
                reason="plan_lookup_unavailable",
                message="this sase cannot resolve plans for a running agent",
                hint="update sase",
            )
        raise
    if not candidates:
        return ClaimResult(
            status="refused",
            reason="plan_not_found",
            message=f"plan {selector!r} was not found",
            hint=(
                "pass a plan path, plan:<shard>/<name>, a Bob bead ID, "
                "or a Bob task locator"
            ),
        )
    if len(candidates) > 1:
        return _ambiguous_plan_refusal(selector, candidates)
    return _resolve_plan_file(
        candidates[0], directory=directory, beads=beads, plans=plans
    )


def _resolve_plan_file(
    plan_path: Path,
    *,
    directory: Directory,
    beads: Beads,
    plans: PlanResolver,
) -> _ResolvedBead | ClaimResult:
    from bob_sase.claim import ClaimResult

    try:
        target = plans.resolve(plan_path)
    except SaseApiError as exc:
        if _is_import_unavailable(exc):
            return ClaimResult(
                status="refused",
                reason="plan_lookup_unavailable",
                message="this sase cannot resolve plans for a running agent",
                hint="update sase",
            )
        raise

    name = target.path.stem
    if target.awaiting_approval is not None:
        return ClaimResult(
            status="refused",
            reason="plan_awaiting_approval",
            message=f"plan {name} still waits for approval",
            hint=f"approve it with: sase plan approve {target.awaiting_approval}",
        )
    if target.tier in ("epic", "legend"):
        return ClaimResult(
            status="refused",
            reason="epic_plan",
            message=f"plan {name} is a {target.tier} plan; one agent cannot claim it",
            hint=f"start its work with: sase bead work {target.path}",
        )
    if target.project is None:
        return ClaimResult(
            status="refused",
            reason="plan_no_project",
            message=f"plan {name} names no enabled SASE project or bead",
            hint="pass the Bob task locator or Bob bead ID directly",
        )
    project_name = _project_display_name(directory, target.project)
    if target.bead is None:
        return ClaimResult(
            status="refused",
            reason="plan_no_bead",
            message=f"plan {name} does not name a bead",
            hint="pass the Bob task locator or Bob bead ID directly",
            project=project_name,
        )
    if target.bead.state == "missing":
        return ClaimResult(
            status="refused",
            reason="bead_not_found",
            message=f"plan {name} names bead {target.bead.id}, which was not found",
            bead_id=target.bead.id,
            project=project_name,
        )
    if target.bead.state == "unreadable":
        return ClaimResult(
            status="refused",
            reason="bead_unreadable",
            message=f"could not read bead {target.bead.id} named by plan {name}",
            bead_id=target.bead.id,
            project=project_name,
        )
    bead = (
        beads.bead(target.project, target.bead.id)
        or target.bead.bead
        or beads.bead(target.project, target.bead.id, fresh=True)
    )
    if bead is None:
        return ClaimResult(
            status="refused",
            reason="bead_not_found",
            message=f"plan {name} names bead {target.bead.id}, which was not found",
            bead_id=target.bead.id,
            project=project_name,
        )
    return _ResolvedBead(
        bead_id=bead.id,
        project_key=target.project,
        bead=bead,
        from_plan=True,
    )


def _ambiguous_plan_refusal(selector: str, candidates: tuple[Path, ...]) -> ClaimResult:
    from bob_sase.claim import ClaimResult

    return ClaimResult(
        status="refused",
        reason="ambiguous_plan",
        message=f"plan {selector!r} matched {len(candidates)} plan files",
        hint="pass the full path or plan:<shard>/<name>",
    )


# --------------------------------------------------------------------------- #
# Card & ledger resume, refusals, and instruction helpers
# --------------------------------------------------------------------------- #


def _resume_card_and_ledger(
    *,
    ledger: Ledger,
    bob: ClaimBob,
    bead_id: str,
    note: AgentNote | None,
    worker_agent: str,
    worker_run: str,
    model: str | None,
    env: Mapping[str, str],
) -> Request | None:
    req = ledger.request_for_bead(bead_id)
    if req is None or not _may_resume_card(ledger, req, note):
        return req
    if not bob_supports_resume(bob):
        return req
    stamp = iso(ledger.now())
    resumed_already = note is not None and note.is_active
    try:
        updated = bob.dispatch_update(
            agent=bead_id,
            request=req.request_id,
            state="running",
            host=host_slug(env),
            model=model,
            launched_at=stamp,
            observed_at=stamp,
            progress="" if req.note_progress else None,
            resume=None if resumed_already else worker_agent,
        )
    except BobCommandError as exc:
        if exc.error_code in _CARD_RESUME_SKIP_CODES:
            return req
        raise
    if updated.raw.get("stale_run") is True:
        return req
    annotations: dict[str, object] = {
        "note_state": "running",
        "note_reason": None,
        "note_observed_at": stamp,
        "note_facts": merged_facts(
            None,
            {
                "host": host_slug(env),
                "model": model,
                "launched_at": stamp,
            },
        ),
    }
    if req.note_progress:
        annotations["note_progress"] = ""
    try:
        ledger.annotate(req.request_id, expect=S.FAILED, **annotations)
        return ledger.take_over(
            req.request_id,
            worker_agent=worker_agent,
            worker_run=worker_run,
        )
    except (StaleStateError, IllegalTransitionError):
        return ledger.request(req.request_id)


def _may_resume_card(ledger: Ledger, request: Request, note: AgentNote | None) -> bool:
    if (
        request.state is not S.FAILED
        or request.bead_id is None
        or not request.has_note
        or request.note_state == "dropped"
        or request.cancel_seen_at is not None
    ):
        return False
    if note is not None and (
        note.state == "dropped" or note.is_logged or note.next is not None
    ):
        return False
    current = ledger.current_request(request.anchor)
    return current is not None and current.request_id == request.request_id


def _other_active_request(
    ledger: Ledger,
    *,
    bead_id: str,
    req_mode: str,
    caller: _CallerContext,
) -> Request | None:
    assert caller.facts.agent is not None
    if req_mode == "research" and caller.is_fanout and caller.lead_agent is not None:
        for name in caller.owner_candidates:
            found = ledger.active_request_for_lead(name)
            if found is not None and found.bead_id != bead_id:
                return found
        return None
    active = ledger.active_request_for_worker(caller.facts.agent)
    if (
        active is not None
        and active.bead_id != bead_id
        and active.worker_run == caller.facts.run
    ):
        return active
    return None


def _not_a_bob_bead_refusal(bead: BeadRecord, *, project_name: str) -> ClaimResult:
    from bob_sase.claim import ClaimResult

    if bead.issue_type == "plan" and bead.tier in ("epic", "legend"):
        return ClaimResult(
            status="refused",
            reason="not_a_bob_bead",
            message=f"{bead.id} is a {bead.tier} plan bead, not a Bob task",
            hint=f"start its work with: sase bead work {bead.id}",
            bead_id=bead.id,
            project=project_name,
        )
    if bead.issue_type == "phase":
        return ClaimResult(
            status="refused",
            reason="not_a_bob_bead",
            message=f"{bead.id} is an epic phase bead, not a Bob task",
            hint=f"work it through its epic with: sase bead work {bead.id}",
            bead_id=bead.id,
            project=project_name,
        )
    kind = f"task({bead.task_type})" if bead.task_type else (bead.issue_type or "bead")
    return ClaimResult(
        status="refused",
        reason="not_a_bob_bead",
        message=(
            f"{bead.id} is not a Bob task ({kind}); `sase bob claim` is only "
            "for Bob tasks"
        ),
        hint=(
            f"work it with: sase bead work {bead.id} "
            f"(or launch with %id(bead={bead.id}))"
        ),
        bead_id=bead.id,
        project=project_name,
    )


def _is_declined(bead: BeadRecord, req: Request | None, note: AgentNote | None) -> bool:
    return (
        (bead.return_record is not None and bead.return_record.declined)
        or (req is not None and req.state is S.DECLINED)
        or (note is not None and note.state == "declined")
    )


def _closed_bead_message(bead: BeadRecord) -> str:
    from bob_sase.claim import _sanitize_project_keys

    record = bead.return_record
    if record is not None:
        summary = _sanitize_project_keys(record.summary.strip())
        if summary:
            return (
                f"bead {bead.id} is closed; its agent returned "
                f"({record.outcome}): {summary}"
            )
        return f"bead {bead.id} is closed; its agent returned ({record.outcome})"
    if reason := _sanitize_project_keys(bead.close_reason.strip()):
        return f"bead {bead.id} is closed: {reason}"
    if bead.resolution:
        return f"bead {bead.id} is closed ({bead.resolution})"
    return f"bead {bead.id} is already closed"


def _effective_req_mode(req: Request | None, bead: BeadRecord) -> str:
    if req is not None:
        return req.mode
    mode = bead.fields.get("mode", "").strip()
    return mode if mode in BOB_MODES else DIRECT_MODE


def _is_planning_swarm_request(req: Request | None, bead: BeadRecord) -> bool:
    if is_research_planner(bead.assignee or ""):
        return True
    if req is None:
        return False
    return bool(
        req.planner_owned
        or is_research_planner(req.first_worker or "")
        or is_research_planner(req.lead_agent or "")
    )


def _delivery_mode(
    *,
    requested_mode: str,
    req_mode: str,
    from_plan: bool,
    solo_planning_swarm: bool = False,
) -> str:
    if requested_mode != "auto":
        return requested_mode
    if from_plan and req_mode in ("plan", "research"):
        return DIRECT_MODE
    if solo_planning_swarm and req_mode == "research":
        return "plan"
    return req_mode


def _read_agent_note(bob: ClaimBob, bead_id: str) -> AgentNote | None:
    try:
        return bob.show_agent(bead_id)
    except BobCommandError as exc:
        if exc.error_code == "agent_note_missing":
            return None
        raise


def _read_task_for_instructions(
    bob: ClaimBob, locator: str | None
) -> AgentRequest | None:
    if not locator:
        return None
    try:
        return bob.request_for_task(locator)
    except BobCommandError:
        return None


def _is_question(bead: BeadRecord, claim_line: AgentRequest | None) -> bool:
    return (
        bead.requires_answer
        or is_question_bead(bead.fields)
        or (claim_line is not None and claim_line.question is not None)
    )


def _is_email(bead: BeadRecord, claim_line: AgentRequest | None) -> bool:
    return (claim_line is not None and claim_line.flags.gmail) or (
        "sase bob mail " in bead.description
    )


def _has_instructions(bead: BeadRecord) -> bool:
    return (
        AGENT_INSTRUCTIONS_FIELD in bead.fields
        or FENCED_INSTRUCTIONS_LEAD_IN in bead.description
    )


def _project_display_name(directory: Directory, project_key: str) -> str:
    for project in directory.projects():
        if project.key == project_key:
            return project.name
    return project_label(project_key)


def _is_import_unavailable(exc: SaseApiError) -> bool:
    return exc.code.endswith(":ImportError") or exc.code.endswith(
        ":ModuleNotFoundError"
    )


__all__ = [
    "claim_existing_for_running_agent",
    "is_explicit_plan",
    "is_task_locator",
    "looks_like_bead_id",
]
