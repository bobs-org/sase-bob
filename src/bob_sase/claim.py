"""Guarded host-side claim engine: attach a running SASE agent to a Bob task.

One entry point, :func:`claim_for_running_agent`, shared by ``sase bob claim``,
the ``/bob_claim`` skill, and the upgraded ``#bob(<locator>)`` macro:

1. **Caller verification:** verify a live, root SASE agent on this host with
   no existing launch-time or incompatible turn bead association. In a
   ``#research_swarm``, resolve the member that owns the bead: the planner when
   the swarm has one, else the ``.final`` lead. Any other member from ``skill``
   skips cleanly without mutating anything.
2. **Task read & eligibility:** read the task via ``bob agents requests --task``
   and refuse closed lanes, ``^prj``, recurring, and ineligible/blocked tasks
   (permitting ``[?]`` tasks blocked only by ``date`` or ``priority``), and a
   Gmail Task when this bob cannot read its email.
3. **Mode, routing & privacy:** resolve ``auto`` to ``research`` (in a
   fan-out swarm) or ``direct``, validate ``plan``/``research`` against config,
   verify the route matches ``LaunchFacts.project_key`` (never display label),
   and enforce ``store_unknown``, ``private_source``,
   ``gmail_private_required``, and ``public_store`` without requiring
   ``dispatch.enabled``.
4. **Machine check & atomic attach:** under the ledger lock (or read-only on
   ``--dry-run``), reject trips, let the runs of an archived or moved task that had
   this block ID follow it, reject a logged run of the task that may still have
   agents at work, foreign ``agent_links``, and active generations; verify via
   ``bob agents anchor`` that this host owns the task before any ledger or bead
   mutation; reserve without counting it for the day, draft and assign the
   ``bob`` bead ``in_progress``, run
   ``bob agents bind`` in claim mode without digest-refresh retries, stamp
   ``agent_meta.json["bead_id"]`` for the owning worker, and flip the Agent
   Note to ``running``.

Nothing here ever puts raw vault task text in ``ClaimResult`` or error text.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

from bob_sase import fanout, preclaim, run_home
from bob_sase.block_reservation import bead_recipe_matches, live_block_matches
from bob_sase.bob_client import WAIT_LABELS_INVALID, BobClient
from bob_sase.config import BobSaseConfig, load_config
from bob_sase.draft import (
    FENCED_INSTRUCTIONS_LEAD_IN,
    GONE_CODES,
    _no_plan_delivery_instructions,
    _plan_delivery_instructions,
    _research_delivery_instructions,
    answer_runner,
    bead_draft,
    prepare_task_mirror,
    record_linked_targets,
    repair_lineage,
)
from bob_sase.errors import (
    BobCommandError,
    BobContractError,
    BobImageUnavailableError,
    BobSaseError,
)
from bob_sase.for_bead import ForBead, check_bead, lost_attachment, work_instructions
from bob_sase.intake import DIRECT_MODE, Directory
from bob_sase.launch import AGENT_META, LaunchFacts, host_slug, resolve_launch
from bob_sase.launch_gate import CLOSED_LANES
from bob_sase.ledger import (
    Clock,
    Ledger,
    LedgerState,
    Request,
    ledger_path,
    open_ledger,
    readonly_ledger,
)
from bob_sase.ledger.rows import iso, merged_facts
from bob_sase.linked_tasks import LinkedTaskFinder, LinkedTasks
from bob_sase.mirror import instruction_sources, unreadable_instructions
from bob_sase.models import (
    AgentList,
    AgentNote,
    AgentRequest,
    AnchorResult,
    BindResult,
    RequestAttachment,
    UpdateResult,
    normalize_locator,
    owner_of,
)
from bob_sase.previous_run import find_previous_run
from bob_sase.prompt import (
    answer_instructions,
    email_instructions,
    email_reading_instructions,
    return_instructions,
    todo_instructions,
)
from bob_sase.sase_api import (
    Agents,
    BeadDraft,
    BeadRecord,
    Beads,
    PlanResolver,
    RunningBeadClaimer,
    SaseAgents,
    SaseApiError,
    SaseBeads,
    TurnBeadConflictError,
    WorksOn,
    bind_turn_bead,
)
from bob_sase.scan import (
    Route,
    qualify_exposure,
    retired_tag_refusal,
    unreadable_mail_refusal,
)
from bob_sase.swarm_owner import swarm_has_planner
from bob_sase.task_types import (
    AGENT_INSTRUCTIONS_FIELD,
    BOB_MODES,
    BOB_TASK_TYPE,
    mode_size,
)
from bob_sase.tick import default_directory
from bob_sase.visibility import (
    MODE_STORES,
    StoreVisibility,
    resolve_store_visibility,
)
from bob_sase.waits import stopping_line, unfinished

if TYPE_CHECKING:
    from bob_sase.draft import TaskProjection
    from bob_sase.store import PreparedMirror, Uploader

S = LedgerState

ClaimSource = Literal["macro", "skill", "cli"]
CLAIM_SOURCES: Final[frozenset[str]] = frozenset({"macro", "skill", "cli"})
CLAIM_MODES: Final[tuple[str, ...]] = ("auto", *BOB_MODES)

ClaimStatus = Literal[
    "attached",
    "already_attached",
    "dry_run",
    "skipped",
    "conflict",
    "refused",
]

#: Claim refusal while a logged run of the task may still have agents at work.
RUN_STOPPING: Final = "run_stopping"
#: Claim conflict while the run of a task that had this block ID before cannot make way.
BLOCK_ID_REUSED: Final = "block_id_reused"
DEFAULT_LOCK_WAIT_SECONDS: Final = 15.0
#: Under ``allow_scheduled_blocked = date_and_priority``, only these ``[?]``
#: blocked reasons may be pulled forward manually.
ALLOWED_BLOCKED_REASONS: Final[frozenset[str]] = frozenset({"date", "priority"})
_NATIVE_HELPER_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_DISALLOWED_ENV_BEAD_KEYS: Final = (
    "SASE_BEAD_ID",
    "SASE_PHASE_BEAD_ID",
    "SASE_EPIC_BEAD_ID",
)
_DISALLOWED_META_BEAD_KEYS: Final = ("phase_bead_id", "epic_bead_id")
_TASK_REFUSAL_CODES: Final[frozenset[str]] = frozenset(
    {
        *GONE_CODES,
        "ambiguous_locator",
        "ambiguous_task",
        "multiple_matches",
        "digest_mismatch",
        "not_writer",
        "request_conflict",
    }
)
_SAFE_BOB_MESSAGES: Final[Mapping[str, str]] = {
    "task_not_found": "task was not found in the Bob vault",
    "task_closed": "task is already closed in Bob",
    "not_a_task": "locator does not refer to a Bob task line",
    "invalid_locator": "task locator is invalid",
    "ambiguous_locator": "task locator matched multiple Bob tasks",
    "ambiguous_task": "task locator matched multiple Bob tasks",
    "multiple_matches": "task locator matched multiple Bob tasks",
    "digest_mismatch": "task changed concurrently while claiming",
    "not_writer": "this host is not a configured Bob dispatch machine",
    "wrong_machine": "this host does not own the task",
    "request_conflict": "task or bead has a conflicting claim",
    WAIT_LABELS_INVALID: "bob cannot use relations.agent_wait_labels in its config; "
    "`sase bob doctor` names the entry",
}
_PROJECT_KEY_RE: Final = re.compile(r"\bgh_[A-Za-z0-9_.-]+(?:__[A-Za-z0-9_.-]+)+\b")


class ClaimBob(Protocol):
    """The ``bob`` verbs :func:`claim_for_running_agent` calls."""

    def attachment_export_available(self) -> bool: ...

    def request_attachment(
        self, locator: str, *, expect: str, index: int
    ) -> RequestAttachment: ...

    def request_for_task(self, locator: str) -> AgentRequest: ...

    def list_agents(self) -> AgentList: ...

    def show_agent(self, stem: str) -> AgentNote: ...

    def anchor(
        self,
        *,
        task: str,
        intent_digest: str,
        note_revision: str,
        occurrence: int,
    ) -> AnchorResult: ...

    def claim(
        self,
        *,
        task: str,
        bead: str,
        request: str,
        expect: str | None = None,
        project: str | None = None,
        mode: str | None = None,
        size: str | None = None,
        visibility: str | None = None,
        supersedes: str | None = None,
    ) -> BindResult: ...

    def dispatch_update(
        self,
        *,
        agent: str,
        request: str,
        state: str,
        reason: str | None = None,
        observed_at: str | None = None,
        host: str | None = None,
        launched_at: str | None = None,
        ended_at: str | None = None,
        model: str | None = None,
        host_outcome: str | None = None,
        host_commits: str | None = None,
        host_artifacts: str | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        size: str | None = None,
        visibility: str | None = None,
        progress: str | None = None,
        report_artifact: str | None = None,
        gate_id: str | None = None,
        resume: str | None = None,
    ) -> UpdateResult: ...


class TurnBeadBinder(Protocol):
    """Callable matching :func:`bob_sase.sase_api.bind_turn_bead`."""

    def __call__(
        self,
        artifacts_dir: Path,
        bead_id: str,
        *,
        env: Mapping[str, str] | None = None,
    ) -> bool: ...


@dataclass(frozen=True)
class ClaimResult:
    """Structured result of :func:`claim_for_running_agent` (vault-text-free)."""

    status: ClaimStatus
    reason: str | None = None
    message: str | None = None
    hint: str | None = None
    bead_id: str | None = None
    request_id: str | None = None
    mode: str | None = None
    project: str | None = None
    visibility: str | None = None
    note_stem: str | None = None
    worker_agent: str | None = None
    lead_agent: str | None = None
    delivery_instructions: str | None = None
    #: Takeover notice naming the earlier agent and any saved work.
    notice: str | None = None
    #: How many other tasks this one still waits for. A claim starts it all the same.
    waits: int = 0
    locator: str | None = field(default=None, repr=False)

    def to_json(self) -> dict[str, Any]:
        """Serialize without echoing raw vault task text or project keys."""
        return {
            "status": self.status,
            "reason": self.reason,
            "message": self.message,
            "hint": self.hint,
            "bead_id": self.bead_id,
            "request_id": self.request_id,
            "mode": self.mode,
            "project": self.project,
            "visibility": self.visibility,
            "note_stem": self.note_stem,
            "worker_agent": self.worker_agent,
            "lead_agent": self.lead_agent,
            "delivery_instructions": self.delivery_instructions,
            "notice": self.notice,
            "waits": self.waits,
        }


@dataclass(frozen=True)
class _CallerContext:
    """The verified caller. ``lead_agent`` is its swarm's bead owner.

    ``planner_owns`` says that owner is the planner. ``launched_planner`` says
    the swarm has one at all; they differ only for a claim made before planners
    owned beads.
    """

    facts: LaunchFacts
    is_fanout: bool
    lead_agent: str | None
    linker_agent: str | None
    planner_owns: bool = False
    launched_planner: bool = False

    @property
    def owner_candidates(self) -> tuple[str, ...]:
        """Every name this swarm's bead could be claimed under."""
        clan = self.facts.clan
        if not self.is_fanout or clan is None:
            return ()
        return (fanout.lead_of(clan), fanout.planner_of(clan))


@dataclass(frozen=True)
class _ResolvedTarget:
    mode: str
    route: Route
    store: StoreVisibility
    worker_agent: str
    assignee: str
    caller_owns_bead: bool
    sase_block_digest: str | None = None
    requires_cmdsub_gate: bool = False
    bead_size: str | None = None
    research_linker: bool = False
    for_bead: ForBead | None = None

    @property
    def works_on(self) -> WorksOn | None:
        return self.for_bead.works_on if self.for_bead else None


@dataclass(frozen=True)
class _InspectedState:
    current: Request | None
    same_caller: bool
    supersedes: str | None
    supersedes_stem: str | None


@dataclass(frozen=True)
class _AnchorOutcome:
    anchor: str
    block_id: str
    claim_line: AgentRequest
    claim_digest: str


def claim_for_running_agent(
    locator: str,
    *,
    source: ClaimSource,
    mode: str = "auto",
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    config: BobSaseConfig | None = None,
    bob: ClaimBob | None = None,
    directory: Directory | None = None,
    beads: Beads | None = None,
    agents: Agents | None = None,
    bind_bead: TurnBeadBinder | None = None,
    image_uploader: object | None = None,
    clock: Clock | None = None,
    new_request_id: Callable[[], str] | None = None,
    wait_seconds: float = DEFAULT_LOCK_WAIT_SECONDS,
    analyzer: Any | None = None,
    plans: PlanResolver | None = None,
    bead_claim: RunningBeadClaimer | None = None,
) -> ClaimResult:
    """Validate and attach an already-running root SASE worker to a Bob task.

    Accepts a Bob task locator, a Bob bead ID, or a plan. A task that waits for
    another one starts at once, because whoever named the agent wants that.
    ``waits`` says so in the result.
    """
    if source not in CLAIM_SOURCES:
        raise ValueError(f"unknown claim source {source!r}")
    if mode not in CLAIM_MODES:
        return ClaimResult(
            status="refused",
            reason="invalid_mode",
            message=f"claim mode must be one of {', '.join(CLAIM_MODES)}",
        )

    source_env = os.environ if env is None else env
    cfg = load_config() if config is None else config
    caller = _verify_caller(
        source=source, env=source_env, agents=agents or SaseAgents()
    )
    if isinstance(caller, ClaimResult):
        return caller

    bob_client = bob or BobClient(cfg.bob_bin, env=source_env)
    normalized = normalize_locator(locator)
    if not normalized:
        return ClaimResult(
            status="refused",
            reason="invalid_locator",
            message="task locator, bead ID, or plan is empty or invalid",
        )

    from bob_sase.claim_bead import (
        claim_existing_for_running_agent,
        is_task_locator,
    )

    if not is_task_locator(normalized):
        return claim_existing_for_running_agent(
            normalized,
            requested_mode=mode,
            dry_run=dry_run,
            caller=caller,
            config=cfg,
            env=source_env,
            bob=bob_client,
            directory=directory or default_directory(source_env),
            beads=beads or SaseBeads(),
            binder=bind_bead or bind_turn_bead,
            plans=plans,
            bead_claim=bead_claim,
            clock=clock,
            new_request_id=new_request_id,
            wait_seconds=wait_seconds,
        )

    line = _read_and_check_task(normalized, bob_client)
    if isinstance(line, ClaimResult):
        return line

    kept = _keep_claimed_owner(caller, line=line, env=source_env, bob=bob_client)
    if isinstance(kept, ClaimResult):
        return kept
    caller = kept
    dir_client = directory or default_directory(source_env)
    target = _resolve_route_and_privacy(
        line=line,
        requested_mode=mode,
        caller=caller,
        config=cfg,
        directory=dir_client,
        analyzer=analyzer,
    )
    if isinstance(target, ClaimResult):
        return target

    beads_client = beads or SaseBeads()
    waits = len(unfinished(line.waits_for))
    if dry_run:
        planned = _run_dry_run(
            bob=bob_client,
            beads=beads_client,
            env=source_env,
            line=line,
            requested_mode=mode,
            target=target,
            caller=caller,
        )
        if planned.reason != "would_attach":
            return planned
        if planned.request_id is None and (
            refused := _unavailable(target, beads_client)
        ):
            return refused
        return replace(planned, waits=waits)

    pre_anchored: _AnchorOutcome | None = None
    pre_mirror: tuple[TaskProjection, PreparedMirror, Uploader] | None = None
    if not ledger_path(source_env).is_file():
        precheck = _inspect_ledger_state(
            bob=bob_client,
            beads=beads_client,
            ledger=None,
            line=line,
            requested_mode=mode,
            target=target,
            caller=caller,
        )
        if isinstance(precheck, ClaimResult):
            return precheck
        if refused := _unavailable(target, beads_client):
            return refused
        anchored_probe = _anchor_and_verify(
            bob=bob_client,
            ledger=None,
            line=line,
            current=None,
            same_caller=False,
            target=target,
        )
        if isinstance(anchored_probe, ClaimResult):
            return anchored_probe
        mirror_probe = _prepare_claim_mirror(
            bob=bob_client,
            beads=beads_client,
            line=replace(
                anchored_probe.claim_line,
                locator=anchored_probe.anchor,
                block_id=anchored_probe.block_id,
                digest=anchored_probe.claim_digest,
            ),
            target=target,
            directory=dir_client,
            config=cfg,
            image_uploader=image_uploader,
            worker_agent=target.worker_agent,
            lead_agent=caller.lead_agent,
            ledger=None,
        )
        if isinstance(mirror_probe, ClaimResult):
            return mirror_probe
        pre_anchored = anchored_probe
        pre_mirror = mirror_probe

    binder = bind_bead or bind_turn_bead
    with open_ledger(
        source_env,
        clock=clock,
        new_request_id=new_request_id,
        wait_seconds=wait_seconds,
    ) as ledger:
        attached = _attach_with_lock(
            ledger=ledger,
            line=line,
            requested_mode=mode,
            source=source,
            target=target,
            caller=caller,
            config=cfg,
            env=source_env,
            bob=bob_client,
            directory=dir_client,
            beads=beads_client,
            binder=binder,
            image_uploader=image_uploader,
            pre_anchored=pre_anchored,
            pre_mirror=pre_mirror,
        )
    if attached.status != "attached":
        return attached
    return replace(attached, waits=waits)


# --------------------------------------------------------------------------- #
# Step 1: caller verification
# --------------------------------------------------------------------------- #


def _verify_caller(
    *, source: ClaimSource, env: Mapping[str, str], agents: Agents
) -> _CallerContext | ClaimResult:
    native = (env.get("SASE_NATIVE_HELPER") or "").strip().lower()
    if native in _NATIVE_HELPER_TRUTHY:
        return ClaimResult(
            status="refused",
            reason="native_helper",
            message=(
                "native helper agents cannot claim Bob tasks; return to your "
                "parent instead"
            ),
        )

    facts = resolve_launch(env)
    if facts.agent is None:
        return ClaimResult(
            status="refused",
            reason="no_agent_name",
            message="no running SASE agent name ($SASE_AGENT_NAME or agent_meta.json)",
        )
    if facts.artifacts_dir is None or facts.run is None:
        return ClaimResult(
            status="refused",
            reason="missing_artifacts_dir",
            message="no SASE artifacts directory ($SASE_ARTIFACTS_DIR) for this run",
        )
    if not (facts.artifacts_dir / AGENT_META).is_file():
        return ClaimResult(
            status="refused",
            reason="missing_agent_meta",
            message="agent_meta.json does not exist in the agent artifacts directory",
        )

    for key in _DISALLOWED_ENV_BEAD_KEYS:
        if _clean_text(env.get(key)):
            return ClaimResult(
                status="refused",
                reason="already_bound",
                message=f"agent already has a launch-time {key} association",
            )
    for key in _DISALLOWED_META_BEAD_KEYS:
        if _clean_text(facts.meta.get(key)):
            return ClaimResult(
                status="refused",
                reason="already_bound",
                message=f"agent_meta.json already has a {key} association",
            )

    is_fanout_clan = fanout.is_fanout(facts.clan, facts.clan_tribe, facts.clan_members)
    lead_agent: str | None = None
    linker_agent: str | None = None
    planner = False
    if is_fanout_clan:
        assert facts.clan is not None
        launched = swarm_has_planner(facts, agents)
        if launched is None:
            return ClaimResult(
                status="refused",
                reason="agent_lookup_unavailable",
                message=(
                    "local SASE agent lookup is unavailable, so the member that "
                    f"owns research swarm {facts.clan}'s bead is unknown"
                ),
            )
        planner = launched
        lead_agent = fanout.owner_of(facts.clan, planner=planner)
        linker_agent = fanout.linker_of(facts.clan)
        if source == "skill" and facts.agent != lead_agent:
            role = "planner" if planner else "lead"
            return ClaimResult(
                status="skipped",
                reason="research_swarm_non_lead",
                message=(
                    f"{facts.agent} does not own the bead of research swarm "
                    f"{facts.clan}; its {role} {lead_agent} does"
                ),
            )

    lookup = agents.lookup(facts.agent)
    if lookup.unavailable:
        return ClaimResult(
            status="refused",
            reason="agent_lookup_unavailable",
            message="local SASE agent lookup is unavailable",
        )
    record = lookup.agent
    if record is None or record.is_done or not record.is_live or lookup.live_count != 1:
        return ClaimResult(
            status="refused",
            reason="agent_not_live",
            message=f"agent {facts.agent} is not a live local SASE agent",
        )
    if record.artifacts_dir is not None:
        recorded_dir = record.artifacts_dir.expanduser().resolve(strict=False)
        launch_dir = facts.artifacts_dir.expanduser().resolve(strict=False)
        if recorded_dir != launch_dir:
            return ClaimResult(
                status="refused",
                reason="agent_run_mismatch",
                message=f"live record for {facts.agent} belongs to another run",
            )

    return _CallerContext(
        facts=facts,
        is_fanout=is_fanout_clan,
        lead_agent=lead_agent,
        linker_agent=linker_agent,
        planner_owns=planner,
        launched_planner=planner,
    )


def _keep_claimed_owner(
    caller: _CallerContext, *, line: AgentRequest, env: Mapping[str, str], bob: ClaimBob
) -> _CallerContext | ClaimResult:
    """Replay an active claim under the swarm member it was made for.

    A swarm claimed before its planner was visible belongs to ``.final``, whose
    prompt already carries the delivery contract. A later member that does see
    the planner must not move that claim, so it replays as the claim stands. A claim
    of the task that had this address before does not count.
    """
    if not caller.is_fanout or not line.block_id:
        return caller
    with readonly_ledger(ledger_path(env)) as ledger:
        current = None if ledger is None else ledger.current_request(line.locator)
        if (
            ledger is None
            or current is None
            or current.is_terminal
            or current.claim_source == "intake"
            or current.mode != "research"
            or current.lead_agent == caller.lead_agent
            or current.lead_agent not in caller.owner_candidates
        ):
            return caller
        try:
            if run_home.displaced(ledger, bob, line) is not None:
                return caller
        except BobCommandError as exc:
            refusal = _bob_refusal_result(exc)
            if refusal is not None:
                return refusal
            raise
    assert caller.facts.clan is not None
    return replace(
        caller,
        lead_agent=current.lead_agent,
        planner_owns=current.lead_agent == fanout.planner_of(caller.facts.clan),
    )


# --------------------------------------------------------------------------- #
# Step 2: task read & eligibility
# --------------------------------------------------------------------------- #


def _read_and_check_task(locator: str, bob: ClaimBob) -> AgentRequest | ClaimResult:
    normalized = normalize_locator(locator)
    if not normalized:
        return ClaimResult(
            status="refused",
            reason="invalid_locator",
            message="task locator is empty or invalid",
        )
    try:
        line = bob.request_for_task(normalized)
    except BobCommandError as exc:
        refusal = _bob_refusal_result(exc)
        if refusal is not None:
            return refusal
        raise

    if not owner_of(line).owned:
        return ClaimResult(
            status="skipped",
            reason="wrong_machine",
            message=_SAFE_BOB_MESSAGES["wrong_machine"],
        )
    if not line.dispatch_ready:
        raise BobContractError(
            "`bob agents requests --task` lacks occurrence, note_revision, or "
            "intent_digest, which claim needs",
            hint="update bob-cli to a build with `bob agents anchor`",
        )
    if line.lane in CLOSED_LANES:
        return ClaimResult(
            status="refused",
            reason="task_closed",
            message=f"task is already in closed lane {line.lane}",
        )
    if line.flags.prj_line:
        return ClaimResult(
            status="refused",
            reason="prj_line",
            message="project (^prj) lines cannot be claimed",
        )
    unreadable = unreadable_mail_refusal(line)
    if unreadable is not None:
        return ClaimResult(
            status="refused", reason=unreadable.code, message=unreadable.message
        )
    if line.flags.recurring:
        return ClaimResult(
            status="refused",
            reason="recurring",
            message="recurring tasks cannot be claimed",
        )
    if (line.lane == "blocked" or not line.eligible) and not (
        line.lane == "blocked" and line.blocked_reason in ALLOWED_BLOCKED_REASONS
    ):
        why = line.blocked_reason or "unknown"
        return ClaimResult(
            status="refused",
            reason="blocked",
            message=f"task is blocked or ineligible ({why})",
        )
    if line.sase_block.is_invalid:
        code: str | None = None
        for item in line.sase_block.diagnostics:
            if isinstance(item.code, str) and item.code.strip():
                code = item.code.strip()
                break
        return ClaimResult(
            status="refused",
            reason=code or "invalid_sase_block",
            message="task carries a sase block bob could not read "
            "(fix the block, or remove the sase block)",
        )
    return line


# --------------------------------------------------------------------------- #
# Step 3: mode resolution, routing & privacy
# --------------------------------------------------------------------------- #


def _resolve_route_and_privacy(
    *,
    line: AgentRequest,
    requested_mode: str,
    caller: _CallerContext,
    config: BobSaseConfig,
    directory: Directory,
    analyzer: Any | None = None,
) -> _ResolvedTarget | ClaimResult:
    retired = retired_tag_refusal(line)
    if retired is not None:
        return ClaimResult(
            status="refused",
            reason=retired.code,
            message=_sanitize_project_keys(retired.message),
        )
    resolved_mode = (
        ("research" if caller.is_fanout else "direct")
        if requested_mode == "auto"
        else requested_mode
    )
    if resolved_mode == "plan":
        if not config.modes.plan:
            return ClaimResult(
                status="refused",
                reason="mode_disabled",
                message="plan mode is disabled in bob_sase.modes.plan",
                mode=resolved_mode,
            )
        if not config.enforcement.enabled:
            return ClaimResult(
                status="refused",
                reason="plan_enforcement_required",
                message="plan mode requires bob_sase.enforcement.enabled",
                mode=resolved_mode,
            )
    elif resolved_mode == "research":
        if not config.modes.research:
            return ClaimResult(
                status="refused",
                reason="mode_disabled",
                message="research mode is disabled in bob_sase.modes.research",
                mode=resolved_mode,
            )
        if not config.enforcement.enabled:
            return ClaimResult(
                status="refused",
                reason="enforcement_required",
                message="research mode requires bob_sase.enforcement.enabled",
                mode=resolved_mode,
            )
        if not caller.is_fanout or caller.lead_agent is None:
            return ClaimResult(
                status="refused",
                reason="research_requires_swarm",
                message="research mode requires a research fan-out swarm",
                mode=resolved_mode,
            )

    from bob_sase.sase_block import (
        analyze_request_sase_block,
        mode_prerequisite_refusals,
    )

    block_route, resolved, block_refusals = analyze_request_sase_block(
        line,
        projects=directory.projects(),
        config=config,
        analyzer=analyzer,
        capabilities=None,
    )
    if block_refusals:
        first_block = block_refusals[0]
        return ClaimResult(
            status="refused",
            reason=first_block.code,
            message=_sanitize_project_keys(first_block.message),
            mode=resolved_mode,
        )
    assert block_route is not None
    assert resolved is not None
    if resolved.swarm is not None:
        # SASE makes the owner and its helpers at a launch. One running agent is none.
        return ClaimResult(
            status="refused",
            reason="swarm_requires_launch",
            message=(
                "the task's sase block starts several agents, so a running agent "
                "cannot claim it"
            ),
            hint="tag the task #agent, or simplify the block to one agent",
            mode=resolved.mode,
        )
    routed = block_route
    effective_mode = resolved.mode if resolved.present else resolved_mode
    effective_stores: Sequence[str] | None = (
        resolved.output_stores if resolved.present else None
    )
    if (
        resolved.present
        and effective_mode != resolved_mode
        and effective_mode == "research"
        and (not caller.is_fanout or caller.lead_agent is None)
    ):
        return ClaimResult(
            status="refused",
            reason="research_requires_swarm",
            message="research mode requires a research fan-out swarm",
            mode=effective_mode,
        )
    if effective_mode == "research" and resolved.present:
        # The stored recipe decides a redo's owner and the stores it exposes, so
        # it must agree with the swarm that is actually running.
        if resolved.plan_requested != caller.launched_planner:
            asks = "asks for" if resolved.plan_requested else "does not ask for"
            has = "has one" if caller.launched_planner else "has none"
            return ClaimResult(
                status="refused",
                reason="swarm_recipe_conflict",
                message=(
                    f"the task's sase block {asks} a planner, but swarm "
                    f"{caller.facts.clan} {has}"
                ),
                mode=effective_mode,
            )
    elif effective_mode == "research" and caller.planner_owns:
        missing = mode_prerequisite_refusals(
            effective_mode=effective_mode,
            is_research_swarm=True,
            plan_requested=True,
            # The swarm is already running, so its macro exists.
            dispatch_resolved=True,
            config=config,
            capabilities=None,
        )
        if missing:
            return ClaimResult(
                status="refused",
                reason=missing[0].code,
                message=missing[0].message,
                mode=effective_mode,
            )
        effective_stores = tuple(
            dict.fromkeys((*MODE_STORES["research"], *MODE_STORES["plan"]))
        )

    if caller.facts.project_key is None:
        return ClaimResult(
            status="refused",
            reason="project_mismatch",
            message=(
                f"running agent has no SASE project context; task routes to "
                f"{routed.project.name}"
            ),
            mode=effective_mode,
            project=routed.project.name,
        )
    if routed.project.key != caller.facts.project_key:
        running = caller.facts.project or "unknown"
        return ClaimResult(
            status="refused",
            reason="project_mismatch",
            message=(
                f"task routes to {routed.project.name}, which does not match "
                f"running agent project {running}"
            ),
            mode=effective_mode,
            project=routed.project.name,
        )

    store = resolve_store_visibility(
        directory.visibility, routed.project, effective_mode, stores=effective_stores
    )
    exposure = list(
        qualify_exposure(
            line, routed, store, config, mode=effective_mode, stores=effective_stores
        )
    )
    if exposure:
        first = exposure[0]
        return ClaimResult(
            status="refused",
            reason=first.code,
            message=_sanitize_project_keys(first.message),
            mode=effective_mode,
            project=routed.project.name,
            visibility=store.visibility,
        )

    assert caller.facts.agent is not None
    if effective_mode == "research":
        assert caller.lead_agent is not None
        worker_agent = caller.lead_agent
        assignee = caller.lead_agent
        # The linker shares the lead's bead: it publishes and closes. A planner
        # shares its bead with no one.
        caller_owns_bead = caller.facts.agent == caller.lead_agent or (
            not caller.planner_owns and caller.facts.agent == caller.linker_agent
        )
    else:
        worker_agent = caller.facts.agent
        assignee = caller.facts.agent
        caller_owns_bead = True

    return _ResolvedTarget(
        mode=effective_mode,
        route=routed,
        store=store,
        worker_agent=worker_agent,
        assignee=assignee,
        caller_owns_bead=caller_owns_bead,
        sase_block_digest=resolved.digest,
        requires_cmdsub_gate=resolved.has_command_substitution,
        bead_size=resolved.size if resolved.present else None,
        research_linker=resolved.linker_requested,
        for_bead=resolved.for_bead,
    )


# --------------------------------------------------------------------------- #
# Step 4: dry-run & writer-locked attach
# --------------------------------------------------------------------------- #


def _run_dry_run(
    *,
    bob: ClaimBob,
    beads: Beads,
    env: Mapping[str, str],
    line: AgentRequest,
    requested_mode: str,
    target: _ResolvedTarget,
    caller: _CallerContext,
) -> ClaimResult:
    with readonly_ledger(ledger_path(env)) as ledger:
        inspected = _inspect_ledger_state(
            bob=bob,
            beads=beads,
            ledger=ledger,
            line=line,
            requested_mode=requested_mode,
            target=target,
            caller=caller,
            dry_run=True,
        )
    if isinstance(inspected, ClaimResult):
        return inspected

    existing = (
        inspected.current
        if (
            inspected.current is not None
            and not inspected.current.is_terminal
            and inspected.same_caller
        )
        else None
    )
    already = existing is not None and existing.state is S.LAUNCHED
    return ClaimResult(
        status="dry_run",
        reason="already_attached" if already else "would_attach",
        message=(
            f"would replay existing attachment on {existing.bead_id}"
            if already and existing is not None
            else f"would attach {target.worker_agent} in {target.mode} mode"
        ),
        bead_id=existing.bead_id if existing is not None else None,
        request_id=existing.request_id if existing is not None else None,
        mode=existing.mode if existing is not None else target.mode,
        project=target.route.project.name,
        visibility=target.store.visibility,
        note_stem=existing.bead_id if existing is not None else None,
        worker_agent=target.worker_agent,
        lead_agent=caller.lead_agent,
        locator=line.locator,
    )


def _inspect_ledger_state(
    *,
    bob: ClaimBob,
    beads: Beads,
    ledger: Ledger | None,
    line: AgentRequest,
    requested_mode: str,
    target: _ResolvedTarget,
    caller: _CallerContext,
    defer_identity_conflicts: bool = False,
    dry_run: bool = False,
) -> _InspectedState | ClaimResult:
    if ledger is not None:
        trip = ledger.active_trip()
        if trip is not None:
            return ClaimResult(
                status="refused",
                reason="dispatch_tripped",
                message=f"dispatch is tripped ({trip.reason})",
                mode=target.mode,
                project=target.route.project.name,
                visibility=target.store.visibility,
            )

    current: Request | None = None
    if ledger is not None and line.block_id:
        refused = _make_way(ledger, bob, line, target=target, dry_run=dry_run)
        if refused is not None:
            return refused
        # A dry run moves nothing, so it has to look past what a claim would move.
        current = (
            run_home.own_request(ledger, bob, line)
            if dry_run
            else ledger.current_request(line.locator)
        )
    same_caller = False
    if current is not None and not current.is_terminal:
        claimed_or_taken = (
            current.claim_source != "intake" or current.first_worker is not None
        )
        if target.mode == "research":
            same_caller = (
                claimed_or_taken
                and current.mode == "research"
                and current.lead_agent == caller.lead_agent
            )
        else:
            same_caller = (
                claimed_or_taken
                and current.worker_agent == target.worker_agent
                and current.worker_run == caller.facts.run
            )

    if (
        ledger is not None
        and current is not None
        and same_caller
        and current.claim_source != "intake"
        and current.state in (S.RESERVED, S.DRAFTED)
        and not run_home.shows(line, current)
    ):
        # An attachment that never reached the task hides the run before it.
        refused = _make_way_for_retry(
            ledger, bob, beads, line, current, target=target, dry_run=dry_run
        )
        if refused is not None:
            return refused

    # A run that is attached already goes on, unless it is the one that was logged.
    own = current.bead_id if current is not None and same_caller else None
    if line.stopping_runs and (
        own is None or any(own in (run.bead, run.stem) for run in line.stopping_runs)
    ):
        return ClaimResult(
            status="refused",
            reason=RUN_STOPPING,
            message=stopping_line(line.stopping_runs),
            hint="claim the task again once its logged run has stopped",
            mode=target.mode,
            project=target.route.project.name,
            visibility=target.store.visibility,
        )

    if current is not None and not current.is_terminal:
        if not same_caller:
            return ClaimResult(
                status="conflict",
                reason="active_generation",
                message="task already has an active generation in the dispatch ledger",
                mode=target.mode,
                project=target.route.project.name,
                visibility=target.store.visibility,
            )
        if requested_mode != "auto" and current.mode != target.mode:
            return ClaimResult(
                status="conflict",
                reason="mode_conflict",
                message=(
                    f"task is already attached in {current.mode} mode, "
                    f"not {target.mode}"
                ),
                bead_id=current.bead_id,
                request_id=current.request_id,
                mode=current.mode,
                project=target.route.project.name,
                visibility=target.store.visibility,
            )

    active: Request | None = None
    if ledger is not None:
        current_id = current.request_id if current is not None else None
        if target.mode == "research" and caller.lead_agent is not None:
            # A swarm has one task, whichever member it was claimed under.
            held = [
                found
                for name in caller.owner_candidates
                if (found := ledger.active_request_for_lead(name)) is not None
            ]
            active = next(
                (item for item in held if item.request_id != current_id),
                held[0] if held else None,
            )
        else:
            active = ledger.active_request_for_worker(target.worker_agent)
        if (
            not defer_identity_conflicts
            and active is not None
            and active.request_id != current_id
            and (target.mode == "research" or active.worker_run == caller.facts.run)
        ):
            return ClaimResult(
                status="conflict",
                reason="worker_already_attached",
                message=(
                    f"{target.worker_agent} is already attached to another active task"
                ),
                mode=target.mode,
                project=target.route.project.name,
                visibility=target.store.visibility,
                worker_agent=target.worker_agent,
                lead_agent=caller.lead_agent,
            )

    # Defer disk_bead_id check alongside worker_already_attached only when
    # the caller has an active ledger row whose unanchored locator has not been
    # resolved to its canonical block_id yet.
    disk_bead_id = _clean_text(caller.facts.meta.get("bead_id"))
    if (
        not (defer_identity_conflicts and active is not None)
        and disk_bead_id is not None
        and (
            current is None
            or current.is_terminal
            or not same_caller
            or current.bead_id != disk_bead_id
        )
    ):
        return ClaimResult(
            status="refused",
            reason="already_bound",
            message="agent_meta.json already has an unrelated bead_id binding",
            mode=target.mode,
            project=target.route.project.name,
            visibility=target.store.visibility,
        )

    link_conflict = _check_foreign_links(
        ledger=ledger,
        link_stems=line.link_stems,
        current=current,
        same_caller=same_caller,
        target=target,
    )
    if link_conflict is not None:
        return link_conflict

    supersedes: str | None = None
    supersedes_stem: str | None = None
    if current is not None and current.is_terminal:
        supersedes = current.request_id
        assert ledger is not None
        try:
            prior = preclaim.prior_claim(ledger, bob, beads, current)
        except BobSaseError:
            return ClaimResult(
                status="refused",
                reason="withdrawal_pending",
                message="the previous draft has not finished closing",
            )
        supersedes_stem = prior.bead_id if prior else None

    return _InspectedState(
        current=current,
        same_caller=same_caller,
        supersedes=supersedes,
        supersedes_stem=supersedes_stem,
    )


def _make_way(
    ledger: Ledger,
    bob: ClaimBob,
    line: AgentRequest,
    *,
    target: _ResolvedTarget,
    dry_run: bool,
    run: Request | None = None,
) -> ClaimResult | None:
    """Let the run of a task that left this address follow it, or say why it cannot.

    A dry run only says so.
    """
    try:
        if dry_run:
            found = run_home.displaced(ledger, bob, line, run=run)
            free = found is None or run_home.can_move(ledger, line, found)
        else:
            free = run_home.make_way(ledger, bob, line, run=run)
    except BobCommandError as exc:
        refusal = _bob_refusal_result(exc, mode=target.mode, target=target)
        if refusal is not None:
            return refusal
        raise
    if free:
        return None
    return ClaimResult(
        status="conflict",
        reason=BLOCK_ID_REUSED,
        message="a task that is elsewhere now already ran with this block ID",
        hint="give the task another block ID, then claim it again",
        mode=target.mode,
        project=target.route.project.name,
        visibility=target.store.visibility,
    )


def _make_way_for_retry(
    ledger: Ledger,
    bob: ClaimBob,
    beads: Beads,
    line: AgentRequest,
    current: Request,
    *,
    target: _ResolvedTarget,
    dry_run: bool,
) -> ClaimResult | None:
    """:func:`_make_way` for the run that an unbound attachment would supersede."""
    try:
        prior = preclaim.prior_claim(ledger, bob, beads, ledger.previous(current))
    except BobCommandError as exc:
        refusal = _bob_refusal_result(exc, mode=target.mode, target=target)
        if refusal is not None:
            return refusal
        raise
    except BobSaseError:
        return ClaimResult(
            status="refused",
            reason="withdrawal_pending",
            message="the previous draft has not finished closing",
        )
    if prior is None:
        return None
    return _make_way(ledger, bob, line, target=target, dry_run=dry_run, run=prior)


def _check_foreign_links(
    *,
    ledger: Ledger | None,
    link_stems: Sequence[str],
    current: Request | None,
    same_caller: bool,
    target: _ResolvedTarget,
) -> ClaimResult | None:
    for stem in link_stems:
        if (
            current is not None
            and not current.is_terminal
            and same_caller
            and stem == current.bead_id
        ):
            continue
        if current is not None and current.is_terminal and stem == current.bead_id:
            continue
        if ledger is not None:
            linked = ledger.request_for_bead(stem)
            if linked is not None and linked.is_terminal:
                continue
        return ClaimResult(
            status="conflict",
            reason="foreign_agent_link",
            message="task line already carries an active or foreign agent link",
            mode=target.mode,
            project=target.route.project.name,
            visibility=target.store.visibility,
        )
    return None


def _unavailable(target: _ResolvedTarget, beads: Beads) -> ClaimResult | None:
    """Qualify a new claim before it reserves anything. Resumes own their edge."""
    if target.for_bead is None:
        return None
    refusal = check_bead(beads, target.route.project, target.for_bead).refusal
    if refusal is None:
        return None
    return ClaimResult(status="refused", reason=refusal.code, message=refusal.message)


def _attach_with_lock(
    *,
    ledger: Ledger,
    line: AgentRequest,
    requested_mode: str,
    source: ClaimSource,
    target: _ResolvedTarget,
    caller: _CallerContext,
    config: BobSaseConfig,
    env: Mapping[str, str],
    bob: ClaimBob,
    directory: Directory,
    beads: Beads,
    binder: TurnBeadBinder,
    image_uploader: object | None = None,
    pre_anchored: _AnchorOutcome | None = None,
    pre_mirror: tuple[TaskProjection, PreparedMirror, Uploader] | None = None,
) -> ClaimResult:
    defer_pre_anchor = not line.block_id
    inspected = _inspect_ledger_state(
        bob=bob,
        beads=beads,
        ledger=ledger,
        line=line,
        requested_mode=requested_mode,
        target=target,
        caller=caller,
        defer_identity_conflicts=defer_pre_anchor,
    )
    if isinstance(inspected, ClaimResult):
        return inspected

    if (
        inspected.current is not None
        and not inspected.current.is_terminal
        and inspected.same_caller
    ):
        req = inspected.current
        if req.state is S.LAUNCHED:
            return _replay_launched(
                req=req,
                claim_line=line,
                target=target,
                caller=caller,
                config=config,
                env=env,
                binder=binder,
                directory=directory,
                beads=beads,
            )
        anchored = pre_anchored or _anchor_and_verify(
            bob=bob,
            ledger=ledger,
            line=line,
            current=req,
            same_caller=True,
            target=target,
        )
        if isinstance(anchored, ClaimResult):
            return anchored
        drift = _reservation_conflict(
            req=req, line=anchored.claim_line, target=target, caller=caller
        )
        if drift is not None:
            return drift
        supersedes_stem = _prior_bead_for_generation(ledger, req, bob, beads)
        return _drive_attach_pipeline(
            ledger=ledger,
            req=req,
            claim_line=anchored.claim_line,
            claim_digest=anchored.claim_digest,
            supersedes_stem=supersedes_stem,
            target=target,
            caller=caller,
            config=config,
            env=env,
            bob=bob,
            directory=directory,
            beads=beads,
            binder=binder,
            image_uploader=image_uploader,
            prepared_mirror=pre_mirror if anchored is pre_anchored else None,
        )

    if pre_anchored is None and (refused := _unavailable(target, beads)):
        return refused
    anchored = pre_anchored or _anchor_and_verify(
        bob=bob,
        ledger=ledger,
        line=line,
        current=inspected.current,
        same_caller=False,
        target=target,
    )
    if isinstance(anchored, ClaimResult):
        return anchored

    supersedes = inspected.supersedes
    supersedes_stem = inspected.supersedes_stem
    if defer_pre_anchor or anchored.anchor != line.locator:
        reinspected = _inspect_ledger_state(
            bob=bob,
            beads=beads,
            ledger=ledger,
            line=replace(
                anchored.claim_line,
                locator=anchored.anchor,
                block_id=anchored.block_id,
            ),
            requested_mode=requested_mode,
            target=target,
            caller=caller,
        )
        if isinstance(reinspected, ClaimResult):
            return reinspected
        if (
            reinspected.current is not None
            and not reinspected.current.is_terminal
            and reinspected.same_caller
        ):
            req = reinspected.current
            if req.state is S.LAUNCHED:
                return _replay_launched(
                    req=req,
                    claim_line=anchored.claim_line,
                    target=target,
                    caller=caller,
                    config=config,
                    env=env,
                    binder=binder,
                    directory=directory,
                    beads=beads,
                )
            drift = _reservation_conflict(
                req=req, line=anchored.claim_line, target=target, caller=caller
            )
            if drift is not None:
                return drift
            return _drive_attach_pipeline(
                ledger=ledger,
                req=req,
                claim_line=anchored.claim_line,
                claim_digest=anchored.claim_digest,
                supersedes_stem=_prior_bead_for_generation(ledger, req, bob, beads),
                target=target,
                caller=caller,
                config=config,
                env=env,
                bob=bob,
                directory=directory,
                beads=beads,
                binder=binder,
                image_uploader=image_uploader,
                prepared_mirror=pre_mirror if anchored is pre_anchored else None,
            )
        supersedes = reinspected.supersedes
        supersedes_stem = reinspected.supersedes_stem

    mirror = pre_mirror if anchored is pre_anchored else None
    if mirror is None:
        checked_mirror = _prepare_claim_mirror(
            bob=bob,
            beads=beads,
            line=replace(
                anchored.claim_line,
                locator=anchored.anchor,
                block_id=anchored.block_id,
                digest=anchored.claim_digest,
            ),
            target=target,
            directory=directory,
            config=config,
            image_uploader=image_uploader,
            worker_agent=target.worker_agent,
            lead_agent=caller.lead_agent,
            ledger=ledger,
        )
        if isinstance(checked_mirror, ClaimResult):
            return checked_mirror
        mirror = checked_mirror

    assert caller.facts.run is not None
    req = ledger.reserve_attached(
        anchor=anchored.anchor,
        block_id=anchored.block_id,
        residence=anchored.claim_line.residence,
        intent_digest=anchored.claim_line.intent_digest or "",
        destination=target.route.destination,
        visibility=target.store.visibility,
        claim_source=source,
        worker_agent=target.worker_agent,
        worker_run=caller.facts.run,
        lead_agent=caller.lead_agent,
        mode=target.mode,
        supersedes=supersedes,
        sase_block_digest=target.sase_block_digest,
        requires_cmdsub_gate=target.requires_cmdsub_gate,
        bead_size=target.bead_size,
        research_linker=target.research_linker,
    ).request
    return _drive_attach_pipeline(
        ledger=ledger,
        req=req,
        claim_line=anchored.claim_line,
        claim_digest=anchored.claim_digest,
        supersedes_stem=supersedes_stem,
        target=target,
        caller=caller,
        config=config,
        env=env,
        bob=bob,
        directory=directory,
        beads=beads,
        binder=binder,
        image_uploader=image_uploader,
        prepared_mirror=mirror,
    )


def _anchor_and_verify(
    *,
    bob: ClaimBob,
    ledger: Ledger | None,
    line: AgentRequest,
    current: Request | None,
    same_caller: bool,
    target: _ResolvedTarget,
) -> _AnchorOutcome | ClaimResult:
    assert line.intent_digest is not None
    assert line.note_revision is not None
    assert line.occurrence is not None
    try:
        anchor_res = bob.anchor(
            task=line.locator,
            intent_digest=line.intent_digest,
            note_revision=line.note_revision,
            occurrence=line.occurrence,
        )
    except BobCommandError as exc:
        refusal = _bob_refusal_result(exc, mode=target.mode, target=target)
        if refusal is not None:
            return refusal
        raise

    claim_line = line
    claim_digest = anchor_res.digest or line.digest
    if anchor_res.changed:
        if (
            anchor_res.intent_digest is not None
            and anchor_res.intent_digest != line.intent_digest
        ):
            return ClaimResult(
                status="conflict",
                reason="digest_mismatch",
                message="task intent changed concurrently while anchoring",
                mode=target.mode,
                project=target.route.project.name,
                visibility=target.store.visibility,
            )
        if anchor_res.digest is None or anchor_res.intent_digest is None:
            try:
                fresh = bob.request_for_task(anchor_res.locator)
            except BobCommandError as exc:
                refusal = _bob_refusal_result(exc, mode=target.mode, target=target)
                if refusal is not None:
                    return refusal
                raise
            if fresh.intent_digest != line.intent_digest:
                return ClaimResult(
                    status="conflict",
                    reason="digest_mismatch",
                    message="task intent changed concurrently while anchoring",
                    mode=target.mode,
                    project=target.route.project.name,
                    visibility=target.store.visibility,
                )
            link_conflict = _check_foreign_links(
                ledger=ledger,
                link_stems=fresh.link_stems,
                current=current,
                same_caller=same_caller,
                target=target,
            )
            if link_conflict is not None:
                return link_conflict
            claim_line = fresh
            claim_digest = fresh.digest

    return _AnchorOutcome(
        anchor=anchor_res.locator,
        block_id=anchor_res.block_id,
        claim_line=claim_line,
        claim_digest=claim_digest,
    )


def _prepare_claim_mirror(
    *,
    bob: ClaimBob,
    beads: Beads,
    line: AgentRequest,
    target: _ResolvedTarget,
    directory: Directory,
    config: BobSaseConfig,
    image_uploader: object | None = None,
    bead_id: str | None = None,
    request_id: str | None = None,
    worker_agent: str | None = None,
    lead_agent: str | None = None,
    ledger: Ledger | None = None,
) -> tuple[TaskProjection, PreparedMirror, Uploader] | ClaimResult:
    from bob_sase.store import PERMANENT_REASONS, TRANSIENT_REASONS, StoreError

    try:
        return prepare_task_mirror(
            bob=bob,
            destination_key=target.route.destination.key,
            line=line,
            directory=directory,
            config=config,
            finder=LinkedTaskFinder(
                bob=bob, directory=directory, config=config, ledger=ledger, beads=beads
            ),
            image_uploader=image_uploader,
            caller="agent",
            authorized_visibility=target.store.visibility,
        )
    except BobImageUnavailableError:
        return ClaimResult(
            status="refused",
            reason="attachment_capability",
            message="this bob cannot export task attachments",
            hint=(
                "update bob-cli so `bob agents requests --help` lists "
                "--attachment-index"
            ),
            bead_id=bead_id,
            request_id=request_id,
            mode=target.mode,
            project=target.route.project.name,
            visibility=target.store.visibility,
            worker_agent=worker_agent,
            lead_agent=lead_agent,
        )
    except BobCommandError as exc:
        refusal = _bob_refusal_result(
            exc,
            mode=target.mode,
            target=target,
            bead_id=bead_id,
            request_id=request_id,
            worker_agent=worker_agent,
            lead_agent=lead_agent,
        )
        if refusal is not None:
            return refusal
        raise
    except StoreError as exc:
        allowed = PERMANENT_REASONS | TRANSIENT_REASONS
        reason = exc.reason if exc.reason in allowed else "image_refused"
        return ClaimResult(
            status="refused",
            reason=reason,
            message=str(exc),
            hint="update sase so agent task-attachment import is available"
            if reason == "attachment_capability"
            else None,
            bead_id=bead_id,
            request_id=request_id,
            mode=target.mode,
            project=target.route.project.name,
            visibility=target.store.visibility,
            worker_agent=worker_agent,
            lead_agent=lead_agent,
        )


def _draft_or_recover_claim_bead(
    *,
    ledger: Ledger,
    req: Request,
    draft: BeadDraft,
    linked: LinkedTasks,
    prepared: PreparedMirror,
    uploader: Uploader,
    directory: Directory,
    config: BobSaseConfig,
    target: _ResolvedTarget,
    caller: _CallerContext,
    beads: Beads,
) -> str | ClaimResult:
    from bob_sase.store import (
        PERMANENT_REASONS,
        TRANSIENT_REASONS,
        StoreError,
        beads_store_fresh,
        preflight_lookup,
        recovered_draft_matches,
        upload_all,
        verify_recovered,
        with_linked_copies,
    )

    def _refuse(reason: str, message: str) -> ClaimResult:
        return ClaimResult(
            status="refused",
            reason=reason,
            message=message,
            request_id=req.request_id,
            mode=req.mode,
            project=target.route.project.name,
            visibility=req.visibility,
            worker_agent=target.worker_agent,
            lead_agent=caller.lead_agent,
        )

    def _recipe_conflict() -> ClaimResult:
        return _reservation_changed(req=req, target=target, caller=caller)

    def _matches_generation(record: BeadRecord) -> bool:
        if (
            record.task_type != BOB_TASK_TYPE
            or record.fields.get("request_digest") != req.digest12
            or record.fields.get("mode", DIRECT_MODE) != req.mode
            or record.fields.get("generation") != str(req.generation)
        ):
            return False
        owner = ledger.request_for_bead(record.id)
        return owner is None or owner.request_id == req.request_id

    try:
        matches = preflight_lookup(beads, req.destination.key, req.external_ref)
        fresh_project = next(
            (item for item in directory.projects() if item.key == req.destination.key),
            target.route.project,
        )
        actual = beads_store_fresh(directory, fresh_project)
        actual_vis = getattr(actual, "visibility", "unknown")
        if actual_vis not in ("public", "private"):
            raise StoreError("store_unknown", "destination visibility is unknown")
        if actual_vis != prepared.store_visibility:
            raise StoreError(
                "destination_changed",
                "destination visibility changed",
                transient=True,
            )
        # A private reservation must never adopt or advance onto public
        # beads, even when the new invocation resolves public with
        # allow_public. The fresh beads store is authoritative; a private
        # saved scope with public beads refuses. The inverse (public mode
        # with private beads from another output) stays valid. This runs
        # for text-only drafts too: no wires is not a private probe.
        if req.visibility == "private" and actual_vis == "public":
            raise StoreError(
                "destination_changed",
                "destination visibility changed",
                transient=True,
            )
        if target.store.visibility == "private" and actual_vis == "public":
            raise StoreError(
                "destination_changed",
                "destination visibility changed",
                transient=True,
            )
        if matches:
            if len(matches) != 1 or not _matches_generation(matches[0]):
                return ClaimResult(
                    status="conflict",
                    reason="request_conflict",
                    message="existing bead collides with this claim generation",
                    request_id=req.request_id,
                    mode=req.mode,
                    project=target.route.project.name,
                    visibility=req.visibility,
                    worker_agent=target.worker_agent,
                    lead_agent=caller.lead_agent,
                )
            adopted = matches[0]
            if not bead_recipe_matches(req, adopted):
                return _recipe_conflict()
            if not recovered_draft_matches(draft, adopted):
                return _refuse(
                    "manifest_mismatch",
                    "existing bead attachment manifest does not match this task",
                )
            if not verify_recovered(adopted, uploader=uploader):
                return _refuse(
                    "unpublished_bytes",
                    "existing bead attachment bytes are missing from destination store",
                )
            adopted_id = repair_lineage(beads, req, draft, str(adopted.id))[0]
            if adopted.works_on is not None:
                return beads.confirm_run(
                    req.destination.key, replace(adopted, id=adopted_id)
                )
            return adopted_id

        if prepared.wires:
            upload_all(prepared, uploader=uploader)
        draft = with_linked_copies(draft, prepared)

        found = beads.draft(req.destination.key, req.external_ref, draft)
        record_linked_targets(
            ledger,
            req,
            linked=linked,
            draft=draft,
            prepared=prepared,
            found=found,
            config=config,
        )
        if draft.works_on and not found.published:
            return _refuse(
                "unpublished", "the run has not been published yet · retry the claim"
            )
        bead_id = _drafted_bead_id(req, found)
        if found.matches:
            match = next((item for item in found.matches if item.id == bead_id), None)
            if match is not None and not bead_recipe_matches(req, match):
                return _recipe_conflict()
            if match is None or not recovered_draft_matches(draft, match):
                return _refuse(
                    "manifest_mismatch",
                    "recovered bead attachment manifest does not match this task",
                )
            if not verify_recovered(match, uploader=uploader):
                return _refuse(
                    "unpublished_bytes",
                    "recovered bead attachment bytes are missing from the store",
                )
            if match.works_on is not None:
                return beads.confirm_run(req.destination.key, match)
        return bead_id
    except StoreError as exc:
        allowed = PERMANENT_REASONS | TRANSIENT_REASONS
        reason = exc.reason if exc.reason in allowed else "image_refused"
        return _refuse(reason, str(exc))


def _drive_attach_pipeline(
    *,
    ledger: Ledger,
    req: Request,
    claim_line: AgentRequest,
    claim_digest: str,
    supersedes_stem: str | None,
    target: _ResolvedTarget,
    caller: _CallerContext,
    config: BobSaseConfig,
    env: Mapping[str, str],
    bob: ClaimBob,
    directory: Directory,
    beads: Beads,
    binder: TurnBeadBinder,
    image_uploader: object | None = None,
    prepared_mirror: tuple[TaskProjection, PreparedMirror, Uploader] | None = None,
) -> ClaimResult:
    enforced = config.enforcement.enabled
    use_linker = req.mode == "research" and _reserved_linker(req, config)
    resumed_drafted = req.state is S.DRAFTED

    if req.state is S.RESERVED:
        mirror = prepared_mirror
        if mirror is None:
            checked_mirror = _prepare_claim_mirror(
                bob=bob,
                beads=beads,
                line=replace(claim_line, locator=req.anchor, digest=claim_digest),
                target=target,
                directory=directory,
                config=config,
                image_uploader=image_uploader,
                request_id=req.request_id,
                worker_agent=target.worker_agent,
                lead_agent=caller.lead_agent,
                ledger=ledger,
            )
            if isinstance(checked_mirror, ClaimResult):
                return checked_mirror
            mirror = checked_mirror
        projection, prepared, uploader = mirror
        previous = find_previous_run(
            claim_line, bob=bob, ledger=ledger, claimed=supersedes_stem
        )
        try:
            base_draft = bead_draft(
                req,
                claim_line,
                works_on=target.works_on,
                enforced=enforced,
                research_linker=use_linker,
                research_planner=caller.planner_owns,
                previous=previous,
                projection=projection,
            )
        except ValueError:
            # The live recipe left the reservation: a safe conflict, no draft.
            return _reservation_changed(req=req, target=target, caller=caller)
        draft = replace(
            base_draft,
            initial_note=prepared.draft.initial_note,
            attachments=prepared.draft.attachments,
        )
        drafted = _draft_or_recover_claim_bead(
            ledger=ledger,
            req=req,
            draft=draft,
            linked=projection.linked,
            prepared=prepared,
            uploader=uploader,
            directory=directory,
            config=config,
            target=target,
            caller=caller,
            beads=beads,
        )
        if isinstance(drafted, ClaimResult):
            return drafted
        bead_id = drafted
        req = ledger.transition(
            req.request_id,
            expect=S.RESERVED,
            to=S.DRAFTED,
            bead_id=bead_id,
            enforced=enforced,
        )
        from bob_sase.draft import persist_mirror_digest

        persist_mirror_digest(ledger, req.request_id, projection)

    if req.state is S.DRAFTED:
        assert req.bead_id is not None
        bead_id = req.bead_id
        if resumed_drafted:
            # An interrupted claim binds only a bead that still carries
            # exactly the reserved recipe.
            stored = beads.bead(req.destination.key, bead_id)
            if (
                stored is None
                or stored.works_on != target.works_on
                or not bead_recipe_matches(req, stored)
            ):
                return _reservation_changed(req=req, target=target, caller=caller)
        if target.works_on:
            blocked = beads.attach(
                req.destination.key, bead_id, target.works_on, req.external_ref
            )
            if blocked:
                # There is no dispatch tick to retry a manual claim that lost
                # the race after qualification. Retire its unbound draft.
                if bead_id not in claim_line.link_stems:
                    reason = blocked.message.partition(" · ")[0]
                    beads.close(
                        req.destination.key, bead_id, reason=reason, withdrawal=req
                    )
                    ledger.retire_attachment(req.request_id, reason=reason)
                return ClaimResult(
                    status="refused",
                    reason=blocked.code,
                    message=blocked.message,
                    request_id=req.request_id,
                    bead_id=bead_id,
                )
        beads.assign_in_progress(req.destination.key, bead_id, assignee=target.assignee)
        try:
            bob.claim(
                task=req.anchor,
                bead=bead_id,
                request=req.request_id,
                expect=claim_digest,
                project=req.destination.name,
                mode=req.mode,
                size=req.effective_size,
                visibility=req.visibility,
                # A logged run has no link on the line that bob could replace.
                supersedes=None
                if claim_line.has_logged(supersedes_stem)
                else supersedes_stem,
            )
        except BobCommandError as exc:
            refusal = _bob_refusal_result(
                exc,
                mode=req.mode,
                target=target,
                bead_id=bead_id,
                request_id=req.request_id,
                worker_agent=target.worker_agent,
                lead_agent=caller.lead_agent,
            )
            if refusal is not None:
                return refusal
            raise
        req = ledger.transition(req.request_id, expect=S.DRAFTED, to=S.CLAIMED)

    if req.state is S.CLAIMED:
        assert req.bead_id is not None
        bead_id = req.bead_id
        if target.works_on:
            lost = lost_attachment(beads, req.destination.key, bead_id, target.works_on)
            if lost:
                return ClaimResult(
                    status="conflict", reason="for_detached", message=lost
                )
        bind_conflict = _bind_turn_or_conflict(
            req=req,
            target=target,
            caller=caller,
            env=env,
            binder=binder,
        )
        if bind_conflict is not None:
            return bind_conflict
        stamp = iso(ledger.now())
        try:
            bob.dispatch_update(
                agent=bead_id,
                request=req.request_id,
                state="running",
                host=host_slug(env),
                model=caller.facts.model,
                launched_at=stamp,
                observed_at=stamp,
            )
        except BobCommandError as exc:
            refusal = _bob_refusal_result(
                exc,
                mode=req.mode,
                target=target,
                bead_id=bead_id,
                request_id=req.request_id,
                worker_agent=target.worker_agent,
                lead_agent=caller.lead_agent,
            )
            if refusal is not None:
                return refusal
            raise
        req = ledger.annotate(
            req.request_id,
            expect=S.CLAIMED,
            note_state="running",
            note_reason=None,
            note_observed_at=stamp,
            note_facts=merged_facts(
                None,
                {
                    "host": host_slug(env),
                    "model": caller.facts.model,
                    "launched_at": stamp,
                },
            ),
        )
        req = ledger.transition(req.request_id, expect=S.CLAIMED, to=S.LAUNCHED)

    assert req.bead_id is not None
    return ClaimResult(
        status="attached",
        reason="attached",
        message=f"attached {target.worker_agent} to {req.bead_id}",
        bead_id=req.bead_id,
        request_id=req.request_id,
        mode=req.mode,
        project=target.route.project.name,
        visibility=req.visibility,
        note_stem=req.bead_id,
        worker_agent=target.worker_agent,
        lead_agent=caller.lead_agent,
        delivery_instructions=_delivery_instructions(
            req.bead_id,
            works_on=target.works_on,
            mode=req.mode,
            enforced=req.enforced,
            research_linker=_reserved_linker(req, config),
            planner_owns=caller.planner_owns,
            is_owner=target.caller_owns_bead,
            is_linker=caller.facts.agent == caller.linker_agent,
            question=claim_line.question is not None,
            email=claim_line.flags.gmail,
            todo_count=claim_line.todo_count,
            instructions=target.caller_owns_bead
            and _bead_has_instructions(beads, req, claim_line),
            unreadable=len(unreadable_instructions(claim_line)),
        ),
        locator=req.anchor,
    )


def _bind_turn_or_conflict(
    *,
    req: Request,
    target: _ResolvedTarget,
    caller: _CallerContext,
    env: Mapping[str, str],
    binder: TurnBeadBinder,
) -> ClaimResult | None:
    if not target.caller_owns_bead:
        return None
    assert req.bead_id is not None
    assert caller.facts.artifacts_dir is not None
    try:
        binder(caller.facts.artifacts_dir, req.bead_id, env=env)
    except TurnBeadConflictError:
        return ClaimResult(
            status="conflict",
            reason="turn_bead_conflict",
            message="turn already has a conflicting bead association",
            bead_id=req.bead_id,
            request_id=req.request_id,
            mode=req.mode,
            project=target.route.project.name,
            visibility=target.store.visibility,
            note_stem=req.bead_id,
            worker_agent=target.worker_agent,
            lead_agent=caller.lead_agent,
        )
    return None


def _replay_launched(
    *,
    req: Request,
    claim_line: AgentRequest,
    target: _ResolvedTarget,
    caller: _CallerContext,
    config: BobSaseConfig,
    env: Mapping[str, str],
    binder: TurnBeadBinder,
    directory: Directory,
    beads: Beads,
) -> ClaimResult:
    assert req.bead_id is not None
    # A task edit after launch cannot retarget an existing run.
    works_on = None
    if req.sase_block_digest:
        stored = beads.bead(req.destination.key, req.bead_id)
        if stored is None:
            return _reservation_changed(req=req, target=target, caller=caller)
        works_on = stored.works_on
    bind_conflict = _bind_turn_or_conflict(
        req=req,
        target=target,
        caller=caller,
        env=env,
        binder=binder,
    )
    if bind_conflict is not None:
        return bind_conflict
    return ClaimResult(
        status="already_attached",
        reason="already_attached",
        message=f"already attached to {req.bead_id}",
        bead_id=req.bead_id,
        request_id=req.request_id,
        mode=req.mode,
        project=target.route.project.name,
        visibility=req.visibility,
        note_stem=req.bead_id,
        worker_agent=target.worker_agent,
        lead_agent=caller.lead_agent,
        delivery_instructions=_delivery_instructions(
            req.bead_id,
            works_on=works_on,
            mode=req.mode,
            enforced=req.enforced,
            research_linker=_reserved_linker(req, config),
            planner_owns=caller.planner_owns,
            is_owner=target.caller_owns_bead,
            is_linker=caller.facts.agent == caller.linker_agent,
            question=claim_line.question is not None,
            email=claim_line.flags.gmail,
            todo_count=claim_line.todo_count,
            instructions=target.caller_owns_bead
            and _bead_has_instructions(beads, req, claim_line),
            unreadable=len(unreadable_instructions(claim_line)),
        ),
        locator=req.anchor,
    )


#: Claim conflict when an interrupted generation's recipe drifted.
RESERVATION_CHANGED: Final = "reservation_changed"


def _reserved_linker(req: Request, config: BobSaseConfig) -> bool:
    """The research linker this generation runs with.

    A reserved recipe keeps the linker it requested; a legacy claim keeps the
    configured default.
    """
    if req.sase_block_digest is not None:
        return req.research_linker
    return config.research.linker


def _reservation_changed(
    *, req: Request, target: _ResolvedTarget, caller: _CallerContext
) -> ClaimResult:
    return ClaimResult(
        status="conflict",
        reason=RESERVATION_CHANGED,
        message=(
            "the task's sase block or its derived launch facts changed after "
            "this claim was reserved; restore the reserved block, or finish "
            "this generation first"
        ),
        bead_id=req.bead_id,
        request_id=req.request_id,
        mode=req.mode,
        project=target.route.project.name,
        visibility=req.visibility,
        worker_agent=target.worker_agent,
        lead_agent=caller.lead_agent,
    )


def _reservation_conflict(
    *,
    req: Request,
    line: AgentRequest,
    target: _ResolvedTarget,
    caller: _CallerContext,
) -> ClaimResult | None:
    """A safe conflict when resuming ``req`` would ship a different recipe.

    The live block must be exactly the reserved one (or absent on both
    sides) at the reserved destination. A reserved block also pins its
    derived mode, size, research linker, and ``$(...)`` gate flag. A legacy
    claim keeps its existing mode handling.
    """
    if (
        not live_block_matches(req, line)
        or target.sase_block_digest != req.sase_block_digest
        or target.route.destination.key != req.destination.key
    ):
        return _reservation_changed(req=req, target=target, caller=caller)
    if req.sase_block_digest is None:
        return None
    size = target.bead_size if target.bead_size is not None else mode_size(target.mode)
    if (
        target.mode != req.mode
        or size != req.effective_size
        or target.research_linker != req.research_linker
        or target.requires_cmdsub_gate != req.requires_cmdsub_gate
    ):
        return _reservation_changed(req=req, target=target, caller=caller)
    return None


def _drafted_bead_id(req: Request, found: Any) -> str:
    if found.created is not None:
        return str(found.created.id)
    if len(found.matches) == 1:
        match = found.matches[0]
        if (
            match.task_type == BOB_TASK_TYPE
            and match.fields.get("request_digest") == req.digest12
        ):
            return str(match.id)
    raise SaseApiError("bead_draft", ValueError("ambiguous or mismatched draft"))


def _prior_bead_for_generation(
    ledger: Ledger, req: Request, bob: ClaimBob, beads: Beads
) -> str | None:
    prior = preclaim.prior_claim(ledger, bob, beads, ledger.previous(req))
    return prior.bead_id if prior else None


def _bead_has_instructions(beads: Beads, req: Request, line: AgentRequest) -> bool:
    """Whether the bead carries standing instructions for its owner to follow.

    A bead keeps the copy it was drafted with, so this asks the bead, not the notes,
    which may have changed since. The notes answer only when the store cannot: a claim
    that has already attached must not fail over this.
    """
    assert req.bead_id is not None
    try:
        bead = beads.bead(req.destination.key, req.bead_id)
    except SaseApiError:
        bead = None
    if bead is None:
        return bool(instruction_sources(line))
    return (
        AGENT_INSTRUCTIONS_FIELD in bead.fields
        or FENCED_INSTRUCTIONS_LEAD_IN in bead.description
    )


def _instruction_pointers(
    bead_id: str, *, instructions: bool, unreadable: int
) -> list[str]:
    """Where the owner finds the bead's instructions. It never holds note text."""
    lines = []
    if instructions:
        lines.append(
            f"Follow the Instructions section of {bead_id} too: run "
            f'`sase bead read {bead_id} -r "<why>"`.'
        )
    if unreadable:
        notes = "1 note" if unreadable == 1 else f"{unreadable} notes"
        lines.append(
            f"bob cannot read the instructions on {notes} above this task, so "
            f"{bead_id} may lack them. `sase bob mirror <locator>` says why. Mention "
            "it in your return."
        )
    return lines


def _delivery_instructions(
    bead_id: str,
    *,
    mode: str,
    enforced: bool,
    research_linker: bool,
    planner_owns: bool,
    is_owner: bool,
    is_linker: bool,
    question: bool,
    email: bool,
    todo_count: int,
    instructions: bool,
    unreadable: int,
    works_on: WorksOn | None = None,
) -> str | None:
    """What the bead's owner does to deliver it; nothing for any other agent.

    A pointer to the bead's inherited instructions comes first, then a Gmail Task's
    rules, because the email is the task. The number of TODOs left in the task comes
    right before the return contract.
    """
    if not is_owner:
        if works_on is None:
            return None
        shared = [work_instructions(works_on)]
        if email:
            shared += ["", *email_reading_instructions(bead_id)]
        return "\n".join(shared)
    pointers = _instruction_pointers(
        bead_id, instructions=instructions, unreadable=unreadable
    )
    if works_on:
        pointers = ["", work_instructions(works_on), "", *pointers]
    # A paragraph of its own, below the line that names the bead.
    email_rules = ["", *email_instructions(bead_id)] if email else []
    planning_swarm = mode == "research" and planner_owns
    # A question's bead finishes with its answer, which records the return too.
    finish = "run `sase bob answer" if question else "record `sase bead return"

    def contract(who: str) -> list[str]:
        todos = todo_instructions(todo_count, question=question)
        # A paragraph of its own, below the lines about the bead.
        lines = ["", *todos] if todos else []
        if question:
            return lines + answer_instructions(who, enforced=enforced, bead=bead_id)
        return lines + return_instructions(enforced=enforced, bead=bead_id)

    if mode == "plan" or planning_swarm:
        lines = [
            f"Attached bead: {bead_id} (mode: {mode}).",
            *pointers,
            *email_rules,
            (
                'Keep this bead open (`bead_action: "keep"` in /sase_final) '
                "while proposing your plan."
            ),
            *_plan_delivery_instructions(question=question),
            *(
                _no_plan_delivery_instructions(question=question)
                if planning_swarm
                else ()
            ),
            *contract(answer_runner(mode, research_planner=planning_swarm)),
        ]
        return "\n".join(lines)
    if mode == "research":
        lines = [
            f"Attached bead: {bead_id} (mode: research).",
            *pointers,
            *email_rules,
        ]
        who = "You run it, after registering the report."
        if research_linker and not is_linker:
            lines.append(
                "Write and register `<YYYYMM>/<name>/<name>__final.md` for .linker, "
                f"{finish} {bead_id}`, and keep {bead_id} open "
                '(`bead_action: "keep"`).'
            )
        elif research_linker and is_linker:
            lines.append(
                "Publish canonical `<YYYYMM>/<name>/<name>.md`, register it with "
                '`sase artifact create -p "<absolute-report-path>" '
                '-l "research:<YYYYMM>/<name>/<name>.md"`, '
                f"{finish} {bead_id}` citing both "
                "`file:explicit:<id>` and `research:<YYYYMM>/<name>/<name>.md`, "
                f"and close {bead_id}."
            )
        else:
            lines.extend(
                _research_delivery_instructions(
                    research_linker=False, question=question
                )
            )
        lines.extend(contract(who))
        return "\n".join(lines)
    lines = [
        f"Attached bead: {bead_id} (mode: direct).",
        *pointers,
        *email_rules,
        *contract(answer_runner(mode)),
        "",
        "If you made repo edits, finish via `/sase_final` with "
        '`bead_action: "close"`. '
        f"If no repo edits were made, close {bead_id} with "
        f'`sase bead close {bead_id} --note "<summary>"`. '
        f"If escalating to `/sase_plan`, keep {bead_id} open "
        '(`bead_action: "keep"`) while proposing. Make the plan\'s '
        "final step "
        f"{finish} {bead_id} {'…' if question else '-o … -s … -v … -e …'}` "
        f"and close {bead_id} through the coder's "
        "`/sase_final` with "
        '`bead_action: "close"` (the approved coder inherits the bead).',
    ]
    return "\n".join(lines)


def _bob_refusal_result(
    exc: BobCommandError,
    *,
    mode: str | None = None,
    target: _ResolvedTarget | None = None,
    bead_id: str | None = None,
    request_id: str | None = None,
    worker_agent: str | None = None,
    lead_agent: str | None = None,
) -> ClaimResult | None:
    code = exc.error_code
    if code is None:
        return None
    if code in {"not_writer", "wrong_machine"}:
        return ClaimResult(
            status="skipped",
            reason=code,
            message=_SAFE_BOB_MESSAGES[code],
            mode=mode,
            project=target.route.project.name if target else None,
            visibility=target.store.visibility if target else None,
        )
    if code in {"digest_mismatch", "request_conflict"}:
        return ClaimResult(
            status="conflict",
            reason=code,
            message=_SAFE_BOB_MESSAGES[code],
            bead_id=bead_id,
            request_id=request_id,
            mode=mode,
            project=target.route.project.name if target else None,
            visibility=target.store.visibility if target else None,
            note_stem=bead_id,
            worker_agent=worker_agent,
            lead_agent=lead_agent,
        )
    if exc.returncode in (2, 3) or code in _TASK_REFUSAL_CODES:
        return ClaimResult(
            status="refused",
            reason=code,
            message=_SAFE_BOB_MESSAGES.get(code, f"bob refused the claim ({code})"),
            bead_id=bead_id,
            request_id=request_id,
            mode=mode,
            project=target.route.project.name if target else None,
            visibility=target.store.visibility if target else None,
        )
    return None


def _sanitize_project_keys(message: str) -> str:
    return _PROJECT_KEY_RE.sub("project", message)


def _clean_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


__all__ = [
    "ALLOWED_BLOCKED_REASONS",
    "CLAIM_MODES",
    "CLAIM_SOURCES",
    "DEFAULT_LOCK_WAIT_SECONDS",
    "ClaimBob",
    "ClaimResult",
    "ClaimSource",
    "ClaimStatus",
    "TurnBeadBinder",
    "claim_for_running_agent",
]
