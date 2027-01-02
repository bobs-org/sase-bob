"""Dispatch intake: a settled ``#agent`` tag becomes a reserved request or one row.

Intake is the dispatch tick's first stage (:mod:`bob_sase.tick`). It runs only
while ``bob_sase.dispatch.enabled`` is true and no trip is set, and it walks
every tagged task bob reports through:

1. **observe**: ``bob agents requests`` once; each tagged line is recorded in
   the ledger by its locator, occurrence, and ``intent_digest``.
2. **settle**: a line settles after two sightings at least ``settle_seconds``
   apart with one ``intent_digest``, once a whole vault sync ran between them.
   So a tag that a sync brought back by mistake is gone before it counts. When
   bob cannot say when it last synced, the sightings have to be 60 seconds
   apart. The first intake run ever only records a **baseline** of every tag
   present and fires none of them; a baselined tag fires only after it
   disappears for one tick and returns.
3. **hold**: while a run that was logged on the task may still have agents at work
   (:mod:`bob_sase.logged_runs`), the tag stays where it is, whatever else is true.
4. **qualify**: epic 1's task refusals, then routing and exposure
   (:mod:`bob_sase.scan`), then the bead that a ``#for`` names
   (:mod:`bob_sase.for_bead`). Each fresh reservation checks availability.
   Claim publishes the dependency before binding.
   Neither the day's request count nor the returns awaiting review ever refuse a task.
5. **anchor**: ``bob agents anchor`` gives the line a block ID, guarded by
   its intent digest, note revision, and occurrence (twin-safe). A refusal
   row needs that stable locator too, so a refused line is anchored first.
6. **refuse**, **wait**, **pick** or **reserve**: a refused line gets one self-clearing
   ``⚠️ AGENT: <reason> · <fix>`` row (rewritten only when the reason
   changes, cleared once the cause or the tag is gone). A line that qualifies but
   whose task has to wait for another one (:mod:`bob_sase.waits`) keeps its tag, and
   nothing more happens to it until bob says that the other task has landed. One that
   nothing holds and that says ``sase @auto`` gets its machine from ``bob agents
   place``. The name is an edit, so the line settles again, and the machine it names
   takes it. Any other line is reserved, which draws its request ID and counts it for
   the day.

A live generation owns its anchor for as long as its task is there. When bob finds that
task at another address, its requests follow it and the tag is a new task's
(:mod:`bob_sase.run_home`). Draft rechecks an unclaimed task for withdrawal. Intake
holds a changed claim. On a re-tag it requires the previous claim's link, or that its
run was logged, looking past verified withdrawals once cleanup finishes.

Every write goes through bob, which accepts it only from the machine that owns
the task. A ``not_writer`` refusal (this host is not a configured machine, or
the default is unset) stops intake for the tick (:class:`NotWriterError`):
nothing is posted, because harvest owns notifications. A ``wrong_machine``
refusal (another machine owns the task) forgets that line and goes on.

Intake never puts vault text in the ledger or in its counts.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

from bob_sase import preclaim, run_home
from bob_sase.block_reservation import GONE_CODES, reserved_swarm
from bob_sase.config import BobSaseConfig
from bob_sase.errors import (
    BobCommandError,
    BobContractError,
    BobSaseError,
    TaskCancelPendingError,
)
from bob_sase.for_bead import (
    CANNOT_ATTACH,
    LOOKUP_FAILED,
    check_bead,
)
from bob_sase.ledger import (
    DigestCollisionError,
    Ledger,
    LedgerState,
    Observation,
    ObservedLine,
    Request,
    TaskSwarm,
    request_fingerprint,
)
from bob_sase.ledger.rows import CHANGED, PICKS, STOPS, WAITS, iso, when
from bob_sase.ledger.states import HOLDABLE
from bob_sase.models import (
    CLOSED_LANES,
    AgentList,
    AgentNote,
    AgentRequest,
    AnchorResult,
    PlaceResult,
    RefuseResult,
    RequestsReport,
    VaultSync,
    owner_of,
)
from bob_sase.sase_api import Beads, SaseApiError, SaseBeads, live_updates_on
from bob_sase.sase_client import SaseProject
from bob_sase.scan import (
    Destination,
    Refusal,
    Route,
    classify,
    wait_refusal,
)
from bob_sase.visibility import (
    StoreVisibility,
    Visibility,
    VisibilityLookup,
    VisibilityResolver,
    dispatch_mode,
    resolve_store_visibility,
)
from bob_sase.waits import unfinished

if TYPE_CHECKING:
    from bob_sase.cancel import CancelDesk

S = LedgerState

#: The bead ``mode`` field for an ``#agent`` request.
DIRECT_MODE: Final = "direct"
#: The bead ``size`` for a ``#agent`` request (``large`` for plan, else medium).
DIRECT_SIZE: Final = "medium"
#: bob's refusal to pick a machine while its configuration leaves none to pick from.
#: Only a person can change that, so the task says so.
MACHINES_EXCLUDED: Final = "capacity_pacing_excluded"
#: Meta key: when intake last read the vault, and for how long that tells when a tag it
#: did not see can have come. While intake was off, nobody waited for one.
READ_AT_KEY: Final = "intake_read_at"
READ_LASTS: Final = timedelta(minutes=5)
#: Row copy for refusals whose scan message has no `` · <fix>`` part.
_ROW_COPY: Final[Mapping[str, tuple[str, str]]] = {
    "mode_disabled": (
        "the recipe mode is disabled",
        "enable its bob_sase.modes setting, or remove the recipe",
    ),
    "enforcement_required": (
        "research mode needs enforcement enabled",
        "enable bob_sase.enforcement, or remove the tag",
    ),
    "plan_enforcement_required": (
        "plan mode needs enforcement enabled",
        "enable bob_sase.enforcement, or remove the tag",
    ),
    "enforcement_support_unavailable": (
        "installed sase lacks enforcement support",
        "upgrade sase, or remove the tag",
    ),
    "delegated_close_unavailable": (
        "installed sase lacks delegated close support",
        "upgrade sase, or remove the tag",
    ),
    "research_lookup_unavailable": (
        "installed sase lacks research lookup support",
        "upgrade sase, or remove the tag",
    ),
    "research_swarm_unavailable": (
        "installed sase lacks the research swarm macro",
        "install sase-research-artifacts, or remove the tag",
    ),
    "gmail": (
        "this machine's bob cannot read the task's email",
        "update bob there, or remove the tag",
    ),
    "gmail_private_required": (
        "an email task needs a private project",
        "route it to a 🔒 project, or write a normal task in your own words",
    ),
    "recurring": ("recurring tasks never dispatch", "remove the tag"),
    "prj_line": ("project lines never dispatch", "tag one of its tasks instead"),
    "route_unknown_project": (
        "its bob_sase.routes target is not an enabled SASE project",
        "fix the route in sase.yml, or remove the tag",
    ),
    "sase_project_unknown": (
        "its sase_project is not an enabled SASE project",
        "fix sase_project in the note, or remove the tag",
    ),
    "unclosed_sase_block": (
        "its sase block is not closed",
        "close the sase fence, or remove the sase block",
    ),
    "duplicate_sase_block": (
        "it has more than one sase block",
        "keep one sase block, or remove the sase block",
    ),
    "ambiguous_sase_block_indent": (
        "its sase block indent is ambiguous",
        "fix the sase fence indent, or remove the sase block",
    ),
    "invalid_sase_block": (
        "its sase block cannot be read",
        "fix the sase block, or remove the sase block",
    ),
    "sase_block_diagnostic": (
        "its sase block failed static analysis",
        "fix the sase block, or remove the sase block",
    ),
    "multiple_projects_in_sase_block": (
        "its sase block names more than one +project",
        "keep one +project override, or remove the sase block",
    ),
    "multiple_leading_overrides": (
        "its sase block has more than one leading +project override",
        "keep one leading +project override, or remove the sase block",
    ),
    "misplaced_project_override": (
        "its sase block +project override is misplaced",
        "move the +project override to the top, or remove the sase block",
    ),
    "ambiguous_project_override": (
        "its sase block +project override is ambiguous",
        "name one enabled project, or remove the sase block",
    ),
    "disabled_project_override": (
        "its sase block +project override names a disabled project",
        "name an enabled project, or remove the sase block",
    ),
    "unresolved_project_override": (
        "its sase block +project override names no project",
        "name an enabled project, or remove the sase block",
    ),
    "sase_block_unknown_project": (
        "its sase block +project override is not an enabled SASE project",
        "fix the +project override, or remove the sase block",
    ),
    MACHINES_EXCLUDED: (
        "every machine has capacity_pacing off, so bob can pick none",
        "turn it on for one in agents.machines, or name a machine in the sase block",
    ),
    "ambiguous_route": (
        "its route matches more than one enabled SASE project",
        "pick one with sase_project: or bob_sase.routes",
    ),
    "sase_block_unresolved_controls": (
        "its sase block controls cannot be resolved",
        "fix the sase block controls, or remove the sase block",
    ),
    "multiple_models_in_sase_block": (
        "its sase block sets the model twice",
        "keep one, or remove the sase block",
    ),
    "sase_block_multiple_swarms": (
        "its sase block declares more than one swarm",
        "keep one swarm macro, or remove the sase block",
    ),
    "sase_block_invalid_composition": (
        "its sase block mixes a swarm with other workers",
        "keep only the swarm macro, or remove the sase block",
    ),
    "sase_block_competing_workers": (
        "its sase block declares more than one worker",
        "keep one worker macro, or remove the sase block",
    ),
    "sase_block_forbidden_directive": (
        "its sase block uses a forbidden directive",
        "remove the identity or repeat directive, or remove the sase block",
    ),
    "swarms_not_enabled": (
        "swarm blocks are disabled",
        "enable bob_sase.swarms, or simplify the block to one agent",
    ),
    "swarm_enforcement_required": (
        "swarm blocks need enforcement enabled",
        "enable bob_sase.enforcement, or simplify the block to one agent",
    ),
    "swarm_support_unavailable": (
        "installed sase cannot plan swarm blocks",
        "upgrade sase, or remove the sase block",
    ),
}
_CAPABILITY_REFUSALS: Final = frozenset(
    {
        "enforcement_support_unavailable",
        "delegated_close_unavailable",
        "research_lookup_unavailable",
        "research_swarm_unavailable",
        "sase_block_analyzer_unavailable",
        "swarm_support_unavailable",
        LOOKUP_FAILED,
    }
)


class NotWriterError(BobSaseError):
    """bob refused every dispatch write from this host.

    The host is not in ``agents.machines``, or ``agents.writer`` is unset.
    """

    code: Final = "not_writer"


class IntakeBob(Protocol):
    """The ``bob`` verbs intake calls (:class:`~bob_sase.bob_client.BobClient`)."""

    def list_agents(self) -> AgentList: ...

    def show_agent(self, stem: str) -> AgentNote: ...

    def vault_sync(self) -> VaultSync: ...

    def requests(self) -> RequestsReport: ...

    def request_for_task(self, locator: str) -> AgentRequest: ...

    def anchor(
        self, *, task: str, intent_digest: str, note_revision: str, occurrence: int
    ) -> AnchorResult: ...

    def place(self, *, task: str, intent_digest: str) -> PlaceResult: ...

    def refuse(
        self,
        *,
        task: str,
        reason: str | None = None,
        fix: str | None = None,
        clear: bool = False,
    ) -> RefuseResult: ...


class Directory(Protocol):
    """Enabled SASE projects and their bead stores' visibility."""

    def projects(self) -> Sequence[SaseProject]: ...

    def visibility(self, project: SaseProject) -> StoreVisibility: ...


@dataclass(frozen=True)
class Qualified:
    """A line that may be reserved, and where it would go."""

    route: Route
    store: StoreVisibility
    #: The terminal generation an explicit re-tag supersedes, if any.
    supersedes: str | None = None
    mode: str = DIRECT_MODE
    size: str = DIRECT_SIZE
    sase_block_digest: str | None = None
    requires_cmdsub_gate: bool = False
    research_linker: bool = False
    output_stores: tuple[str, ...] = ()
    #: The agents the block starts, when there are several.
    swarm: TaskSwarm | None = None


Decision = Qualified | Refusal

#: Every count intake reports, in report order.
COUNT_KEYS: Final = (
    "tagged",
    "foreign",
    "baselined",
    "settled",
    "anchored",
    "rows_written",
    "rows_cleared",
    "waiting",
    "picked",
    "reserved",
    "joined",
    "held",
    "raced",
    "deferred",
    "forgotten",
    "dropped",
)


@dataclass
class IntakeReport:
    """Counts only: never a title, path, or locator."""

    counts: Counter[str] = field(default_factory=Counter)
    baseline_taken: bool = False
    #: Bob listed the tagged tasks with a warning, so it may have skipped a note.
    warned: bool = False

    def as_counts(self) -> dict[str, int]:
        return {key: self.counts[key] for key in COUNT_KEYS}


# --------------------------------------------------------------------------- #
# Refusal rows
# --------------------------------------------------------------------------- #


def refusal_row(
    refusal: Refusal, request: AgentRequest | None = None
) -> tuple[str, str]:
    """The ``(reason, fix)`` of the one ``⚠️ AGENT:`` row a refusal writes."""
    if refusal.code == "retired_agent_tag":
        reason, sep, fix = refusal.message.partition(" · ")
        if sep and reason.strip() and fix.strip():
            return reason.strip(), fix.strip()
    if refusal.code == "blocked":
        if request is not None and request.lane != "blocked":
            return (
                "its checkbox is not open for dispatch",
                "use an open checkbox, or remove the tag",
            )
        key = (request.blocked_reason if request else None) or "unknown"
        return (f"the task is blocked ({key})", "unblock it, or remove the tag")
    if (
        refusal.code == "mode_disabled"
        and request is not None
        and request.sase_block.is_present
    ):
        # A block task already uses the plain tag; the block's own plan or
        # research step is what this host has not enabled.
        return (
            _ROW_COPY["mode_disabled"][0],
            "enable the requested bob_sase.modes setting, or remove the sase block",
        )
    copy = _ROW_COPY.get(refusal.code)
    if copy is not None:
        return copy
    reason, sep, fix = refusal.message.partition(" · ")
    if sep and reason.strip() and fix.strip():
        return reason.strip(), fix.strip()
    return refusal.message.strip() or refusal.code, "remove the tag"


def row_text(reason: str, fix: str) -> str:
    return f"{reason} · {fix}"


def retag_refusal() -> Refusal:
    return Refusal(
        "retag_needs_link",
        "this request already ran · keep its 🤖 link or log the run, or remove the tag",
    )


# --------------------------------------------------------------------------- #
# Intake
# --------------------------------------------------------------------------- #


Lookup = Literal["owner", "twin", "unknown"]


class Intake:
    """One intake pass over one ledger (the caller holds the writer lock)."""

    def __init__(
        self,
        *,
        ledger: Ledger,
        bob: IntakeBob,
        directory: Directory,
        config: BobSaseConfig,
        analyzer: Any | None = None,
        beads: Beads | None = None,
        cancels: CancelDesk | None = None,
    ) -> None:
        self.ledger = ledger
        self.bob = bob
        self.directory = directory
        self.config = config
        self.analyzer = analyzer
        self.beads: Beads = beads or SaseBeads()
        self.cancels = cancels
        self.report = IntakeReport()
        self._counts = self.report.counts
        self._tick_locators: frozenset[str] = frozenset()
        self._capabilities: Any | None = None
        self._sync = VaultSync()

    # ------------------------------------------------------------------ #
    # The pass
    # ------------------------------------------------------------------ #

    def run(self) -> IntakeReport:
        # Asked first, so that every line here was read after that sync.
        self._sync = self.bob.vault_sync()
        read_at = self.ledger.now()
        lines = self._observe()
        arrived_at = self._arrived_at(read_at)
        self._counts["tagged"] = len(lines)
        self._tick_locators = frozenset(line.locator for line in lines)
        owned: list[AgentRequest] = []
        foreign: list[AgentRequest] = []
        for line in lines:
            if owner_of(line).owned:
                owned.append(line)
            else:
                foreign.append(line)
        self._counts["foreign"] = len(foreign)
        for line in foreign:
            self._forget_foreign(line)
        observed = [_observed_line(line) for line in owned]
        if self.ledger.baseline_taken_at() is None:
            self.ledger.take_baseline(observed)
            self.report.baseline_taken = True
            self._counts["baselined"] = len(observed)
            return self.report
        live = self._skip_baselined(owned)
        from bob_sase.enforcement import detect_mode_capabilities

        modes = {dispatch_mode(line.mode) for line in live}
        # A task with `#agent` plus a `sase` block can derive plan/research
        # modes (`#plan`, `#research_swarm`) without any legacy tag present,
        # so a present block probes both capability sets.
        has_sase_block = any(line.sase_block.is_present for line in live)
        self._capabilities = detect_mode_capabilities(
            plan_enabled=(
                self.config.enforcement.enabled
                and self.config.modes.plan
                and ("plan" in modes or has_sase_block)
            ),
            research_enabled=(
                self.config.enforcement.enabled
                and self.config.modes.research
                and ("research" in modes or has_sase_block)
            ),
        )
        # Forget lines that went away first, so a line anchored this tick can
        # never collide with a stale observation of the same key. Foreign keys
        # stay present so this host does not treat them as vanished (and write).
        self._vanish({_key(line) for line in owned} | {_key(line) for line in foreign})
        for line in live:
            obs = self.ledger.observe(_observed_line(line), arrived_at=arrived_at)
            self._advance(obs, line)
        return self.report

    def _arrived_at(self, read_at: datetime) -> datetime | None:
        """When a tag that is new in this reading came to this machine, if bob knows.

        That is the last sync with news about an agent's task, when nobody has read the
        vault since. ``None`` means that only the reading itself is known.
        """
        text = self.ledger.get_meta(READ_AT_KEY)
        last = None if text is None else when(text)
        self.ledger.set_meta(READ_AT_KEY, iso(read_at))
        news_at = self._sync.agent_tasks_at
        if last is None or news_at is None or read_at - last > READ_LASTS:
            return None
        return news_at if last < news_at <= read_at else None

    def _observe(self) -> list[AgentRequest]:
        report = self.bob.requests()
        self.report.warned = bool(report.warnings)
        lines = [line for line in report.requests if line.mode is not None]
        if any(not line.dispatch_ready for line in lines):
            raise BobContractError(
                "`bob agents requests` lacks occurrence, note_revision, or "
                "intent_digest, which dispatch needs",
                hint="update bob-cli to a build with `bob agents anchor`",
            )
        return lines

    def _skip_baselined(self, lines: Sequence[AgentRequest]) -> list[AgentRequest]:
        """Lines not in the baseline; baselined tags that went away are dropped."""
        baseline = {
            (entry.locator, entry.occurrence) for entry in self.ledger.baseline()
        }
        if not baseline:
            return list(lines)
        present = {_key(line) for line in lines}
        gone = baseline - present
        if gone:
            self.ledger.drop_baseline(sorted(gone))
        return [line for line in lines if _key(line) not in baseline]

    def _advance(self, obs: Observation, line: AgentRequest) -> None:
        if obs.state is S.OBSERVED:
            settle = self.config.dispatch.settle_seconds
            if not obs.is_confirmed(settle, self._sync.began_at):
                return
            obs = self.ledger.transition_observation(
                obs.id, expect=S.OBSERVED, to=S.SETTLED
            )
            self._counts["settled"] += 1
        try:
            if obs.state is S.RESERVED:
                self._check_reserved(obs, line)
            else:
                self._decide(obs, line)
        except BobCommandError as exc:
            self._bob_refused(exc, obs)
        except (SaseApiError, TaskCancelPendingError):
            self._counts["deferred"] += 1

    # ------------------------------------------------------------------ #
    # Qualify, anchor, refuse, reserve
    # ------------------------------------------------------------------ #

    def _decide(self, obs: Observation, line: AgentRequest) -> None:
        if line.block_id is None and obs.block_id is None:
            lookup, owner = self._restored_owner(line)
            if lookup == "unknown":
                self._counts["deferred"] += 1
                return
            if owner is not None:
                # Leave a reservation to draft's lost-create lookup and a draft
                # to claim. Only a safe withdrawal frees this restored copy.
                if owner.preclaim or owner.cleanup_pending:
                    self._counts["deferred"] += 1
                else:
                    self._hold(owner)
                return
        stopping = next(iter(line.stopping_runs), None)
        if stopping is not None:
            # Even before the tag can join a request, which may be this very run's.
            self._wait(obs, line, f"{STOPS}{stopping.agent}\t{stopping.owner or ''}")
            return
        if line.block_id and not run_home.make_way(self.ledger, self.bob, line):
            # Never let the tag join a run that may be another task's.
            self._write_row(obs, line, retag_refusal())
            return
        current = self.ledger.current_request(line.locator) if line.block_id else None
        if current is not None and (
            current.cleanup_pending
            # A crash can leave the end of a settled run for the next tick.
            or (not current.is_terminal and line.has_logged(current.bead_id))
        ):
            self._counts["deferred"] += 1
            return
        if current is not None and not current.is_terminal:
            # The line belongs to its live generation: no routing, no new count.
            if current.claim_source == "intake":
                self._join(obs, line, current)
            return
        decision = self._qualify(line, current)
        if isinstance(decision, Qualified):
            # Checked last, so that a mistake in the recipe shows at once and not
            # when the wait is over.
            decision = wait_refusal(line) or decision
        if isinstance(decision, Refusal):
            if decision.code in _CAPABILITY_REFUSALS:
                # An installed-SASE mismatch is a host readiness hold. Do not
                # anchor or write a refusal row that could be mistaken for a
                # task-level decision; leave the settled observation to retry.
                self._counts["deferred"] += 1
                return
            self._write_row(obs, line, decision)
            return
        holding = unfinished(line.waits_for)
        if holding:
            self._wait(obs, line, f"{WAITS}{holding[0].state}")
            return
        if obs.state is S.SETTLED and line.block_id is None:
            anchored = self._anchor(obs, line)
            if anchored is None:
                return
            obs = anchored
            # Bob can mint the same ID a restored copy lost. Check its history
            # before reserve() can silently join the terminal generation.
            if self.ledger.current_request(obs.locator) is not None:
                assert obs.block_id is not None
                self._decide(
                    obs, replace(line, locator=obs.locator, block_id=obs.block_id)
                )
                return
        if line.machine.auto:
            self._pick_machine(obs, line)
            return
        ready = self._make_ready(obs, line)
        if ready is not None:
            self._reserve(ready, line, decision)

    def _pick_machine(self, obs: Observation, line: AgentRequest) -> None:
        """Have bob name the machine of a line that nothing holds any more.

        The name changes the line's intent, so it settles again before it is reserved,
        which also clears an old refusal row. Without a name that row goes here, but not
        before bob has answered: the answer can be that row, which then has to stay.
        """
        assert line.intent_digest is not None
        if obs.state is S.SETTLED:
            anchored = self._anchor(obs, line)
            if anchored is None:
                return
            obs = anchored
        excluded = Refusal(MACHINES_EXCLUDED, "bob can pick no machine")
        try:
            placed = self.bob.place(task=obs.locator, intent_digest=line.intent_digest)
        except BobCommandError as exc:
            if exc.error_code == MACHINES_EXCLUDED:
                self._write_row(obs, line, excluded)
                return
            if (
                exc.error_code not in ("not_writer", "wrong_machine")
                and obs.reason != PICKS
                # One bad moment does not take back what the row says.
                and obs.reason != row_text(*refusal_row(excluded, line))
            ):
                self._clear_row(obs.locator)
                self._mark_picking(obs)
            raise
        if placed.changed:
            self._counts["picked"] += 1
        self._mark_picking(obs)

    def _mark_picking(self, obs: Observation) -> None:
        self.ledger.transition_observation(
            obs.id, expect=obs.state, to=S.ANCHORED, reason=PICKS
        )

    def _wait(self, obs: Observation, line: AgentRequest, reason: str) -> None:
        """Leave the tag where it is. bob is asked for nothing after the first time."""
        if obs.wait_state is None:
            ready = self._make_ready(obs, line)
            if ready is None:
                return
            obs = ready
        if obs.reason != reason:
            self.ledger.transition_observation(
                obs.id, expect=S.ANCHORED, to=S.ANCHORED, reason=reason
            )
        self._counts["waiting"] += 1

    def _make_ready(self, obs: Observation, line: AgentRequest) -> Observation | None:
        """The line anchored, with no refusal row and no wait on record.

        ``None`` when it changed under us and has to settle again.
        """
        if obs.state is S.SETTLED:
            anchored = self._anchor(obs, line)
            if anchored is None:
                return None
            obs = anchored
        self._clear_row(obs.locator)
        if obs.state is S.REFUSED or obs.wait_state is not None:
            obs = self.ledger.transition_observation(
                obs.id, expect=obs.state, to=S.ANCHORED
            )
        return obs

    def _qualify(self, line: AgentRequest, current: Request | None) -> Decision:
        """Refusals first, then the route and exposure.

        A fresh reservation supersedes the current terminal generation, but
        the link must name the latest generation that might have run, unless that
        run was logged.
        The scan preview uses the same :func:`bob_sase.scan.classify` checks.
        """
        item = classify(
            line,
            projects=self.directory.projects(),
            config=self.config,
            visibility=self.directory.visibility,
            capabilities=self._capabilities,
            analyzer=self.analyzer,
        )
        if (
            item.for_bead is not None
            and item.route is not None
            # A task that only sase holds up still shows what is wrong with its bead.
            and all(refusal.code == CANNOT_ATTACH for refusal in item.refusals)
        ):
            named = check_bead(self.beads, item.route.project, item.for_bead)
            if named.refusal is not None:
                return named.refusal
        if item.refusals:
            return item.refusals[0]
        assert item.route is not None
        assert item.store is not None
        assert item.effective_mode is not None
        supersedes: str | None = None
        if current is not None:
            prior = preclaim.prior_claim(self.ledger, self.bob, self.beads, current)
            if (
                prior is not None
                and (prior.bead_id is None or prior.bead_id not in line.link_stems)
                and not line.has_logged(prior.bead_id)
            ):
                return retag_refusal()
            supersedes = current.request_id
        return Qualified(
            item.route,
            item.store,
            supersedes,
            mode=item.effective_mode,
            size=item.size,
            sase_block_digest=item.sase_block_digest,
            requires_cmdsub_gate=item.requires_cmdsub_gate,
            research_linker=item.research_linker,
            output_stores=item.output_stores,
            swarm=reserved_swarm(item),
        )

    def _anchor(self, obs: Observation, line: AgentRequest) -> Observation | None:
        assert line.intent_digest and line.note_revision
        assert line.occurrence is not None
        try:
            result = self.bob.anchor(
                task=line.locator,
                intent_digest=line.intent_digest,
                note_revision=line.note_revision,
                occurrence=line.occurrence,
            )
        except BobCommandError as exc:
            if exc.error_code == "digest_mismatch":
                # The line changed under us: drop back and re-settle.
                self.ledger.transition_observation(
                    obs.id, expect=obs.state, to=S.OBSERVED
                )
                self._counts["raced"] += 1
                return None
            raise
        if result.block_id_minted or result.changed:
            self._counts["anchored"] += 1
        return self.ledger.transition_observation(
            obs.id,
            expect=obs.state,
            to=S.ANCHORED,
            locator=result.locator,
            block_id=result.block_id,
        )

    def _write_row(
        self, obs: Observation, line: AgentRequest, refusal: Refusal
    ) -> None:
        reason, fix = refusal_row(refusal, line)
        text = row_text(reason, fix)
        if obs.state is S.REFUSED and obs.reason == text:
            return
        if obs.state is S.SETTLED:
            anchored = self._anchor(obs, line)
            if anchored is None:
                return
            obs = anchored
        result = self.bob.refuse(task=obs.locator, reason=reason, fix=fix)
        if result.changed:
            self._counts["rows_written"] += 1
        self.ledger.transition_observation(
            obs.id, expect=obs.state, to=S.REFUSED, reason=text
        )

    def _clear_row(self, locator: str) -> None:
        result = self.bob.refuse(task=locator, clear=True)
        if result.changed:
            self._counts["rows_cleared"] += 1

    def _join(self, obs: Observation, line: AgentRequest, current: Request) -> None:
        """Hand a reappearing line back to its live generation (no new count)."""
        if obs.state is S.SETTLED:
            anchored = self._anchor(obs, line)
            if anchored is None:
                return
            obs = anchored
        elif obs.state is S.REFUSED:
            self._clear_row(obs.locator)
            obs = self.ledger.transition_observation(
                obs.id, expect=S.REFUSED, to=S.ANCHORED
            )
        self._hand_to(
            obs, line, current.destination, current.visibility, None, mode=current.mode
        )

    def _reserve(self, obs: Observation, line: AgentRequest, ok: Qualified) -> None:
        self._hand_to(
            obs,
            line,
            ok.route.destination,
            ok.store.visibility,
            ok.supersedes,
            mode=ok.mode,
            sase_block_digest=ok.sase_block_digest,
            requires_cmdsub_gate=ok.requires_cmdsub_gate,
            bead_size=ok.size,
            research_linker=ok.research_linker,
            swarm=ok.swarm,
        )

    def _hand_to(
        self,
        obs: Observation,
        line: AgentRequest,
        destination: Destination,
        visibility: Visibility,
        supersedes: str | None,
        *,
        mode: str = DIRECT_MODE,
        sase_block_digest: str | None = None,
        requires_cmdsub_gate: bool = False,
        bead_size: str | None = None,
        research_linker: bool = False,
        swarm: TaskSwarm | None = None,
    ) -> None:
        assert line.intent_digest is not None
        fingerprint = request_fingerprint(
            intent_digest=line.intent_digest,
            destination=destination,
            visibility=visibility,
            mode=mode,
            sase_block_digest=sase_block_digest,
            requires_cmdsub_gate=requires_cmdsub_gate,
        )
        try:
            made = self.ledger.reserve(
                obs.id,
                destination=destination,
                visibility=visibility,
                fingerprint=fingerprint,
                supersedes=supersedes,
                mode=mode,
                sase_block_digest=sase_block_digest,
                requires_cmdsub_gate=requires_cmdsub_gate,
                bead_size=bead_size,
                research_linker=research_linker,
                swarm=swarm,
            )
        except DigestCollisionError:
            # Never reuse another request's digest; draw again next tick.
            self._counts["deferred"] += 1
            return
        if made.created:
            self._counts["reserved"] += 1
            return
        self._counts["joined"] += 1
        joined = self.ledger.observation(obs.id)
        assert joined is not None
        self._check_reserved(joined, line)

    # ------------------------------------------------------------------ #
    # Identity
    # ------------------------------------------------------------------ #

    def _check_reserved(self, obs: Observation, line: AgentRequest) -> None:
        from bob_sase.block_reservation import request_warning

        if obs.request_id is None:
            return
        request = self.ledger.request(obs.request_id)
        if request is None:
            return
        if request.never_claimed or self._has_left(line):
            self.ledger.forget(obs.id, expect=S.RESERVED)
            self.ledger.observe(_observed_line(line))
            return
        if self.cancels is not None:
            if self.cancels.waits(request):
                return
            self.cancels.check(request, line)
        # Draft owns unclaimed holds, even when their sighting is missing.
        if request.awaits_claim:
            return
        warning = request_warning(request) if request.state is S.REVOKED else None
        if line.lane not in CLOSED_LANES and owner_of(line).owned:
            if warning is not None and obs.reason != row_text(*warning):
                reason, fix = warning
                if self.bob.refuse(task=request.anchor, reason=reason, fix=fix).changed:
                    self._counts["rows_written"] += 1
                self.ledger.record_warning(obs, row_text(*warning))
            elif warning is None and obs.reason:
                self._clear_row(obs.locator)
                self.ledger.record_warning(obs, None)
        if not request.preclaim:
            self._check_same(request, line)

    def _has_left(self, line: AgentRequest) -> bool:
        """Whether the run that ``line`` was handed to is, or may be, another task's.

        The tag can go and come back on a new task before intake sees it gone. Until
        bob can say whose run it is, the tag has to settle again, so nothing binds it.
        """
        try:
            found = run_home.displaced(self.ledger, self.bob, line)
        except BobCommandError:
            self._counts["deferred"] += 1
            return True
        return found is not None

    def _check_same(self, request: Request, line: AgentRequest) -> None:
        """Hold ``request`` when its line asks for something else than it reserved.

        With live updates new text goes to the bead instead. Another ``sase`` block
        still holds, and so does a tag that is back next to the link of its own bead.
        """
        from bob_sase.block_reservation import live_block_matches

        if request.intent_digest == line.intent_digest:
            return
        if (
            live_updates_on(self.config)
            and live_block_matches(request, line)
            and request.bead_id not in line.link_stems
        ):
            return
        self._hold(request)

    def _restored_owner(self, line: AgentRequest) -> tuple[Lookup, Request | None]:
        """The live request an id-less line is an older copy of, if any.

        A sync can restore a line without its block ID or link. Such a line
        **is** the live request with the same residence and intent whose
        anchored line has vanished. A twin whose anchored sibling still
        exists is a separate request, and so is one whose sibling bob finds at
        another address.
        """
        assert line.intent_digest is not None
        for request in self.ledger.live_requests_matching(
            line.residence, line.intent_digest
        ):
            if request.anchor in self._tick_locators:
                continue
            try:
                self.bob.request_for_task(request.anchor)
                continue
            except BobCommandError as exc:
                if exc.error_code != "task_not_found":
                    return "unknown", None
            try:
                moved = run_home.displaced(self.ledger, self.bob, line, run=request)
            except BobCommandError:
                return "unknown", None
            if moved is None:
                return "owner", request
        return "twin", None

    def _hold(self, request: Request) -> None:
        """Hold a live request as ``task changed`` (only from a holdable state)."""
        if request.claim_source != "intake" or request.state not in HOLDABLE:
            return
        self.ledger.transition(
            request.request_id, expect=request.state, to=S.HELD, reason=CHANGED
        )
        self._counts["held"] += 1

    # ------------------------------------------------------------------ #
    # Lines that went away
    # ------------------------------------------------------------------ #

    def _vanish(self, present: Collection[tuple[str, int]]) -> None:
        """Forget every line not seen this tick, clearing its row first."""
        for obs in self.ledger.observations():
            if (obs.locator, obs.occurrence) in present:
                continue
            if obs.state is S.RESERVED and obs.request_id is not None:
                request = self.ledger.request(obs.request_id)
                # Keep the receipt through a failed lookup or warning clear.
                if request and request.state is S.HELD and request.preclaim:
                    continue
            if obs.block_id is not None and (obs.state is not S.RESERVED or obs.reason):
                try:
                    if obs.state is S.RESERVED:
                        line = self.bob.request_for_task(obs.locator)
                        if line.mode or not owner_of(line).owned:
                            continue
                        if line.lane not in CLOSED_LANES:
                            self._clear_row(obs.locator)
                    else:
                        self._clear_row(obs.locator)
                except BobCommandError as exc:
                    if exc.error_code == "not_writer":
                        raise NotWriterError(exc.message, hint=exc.hint) from exc
                    if exc.error_code not in GONE_CODES:
                        self._counts["deferred"] += 1
                        continue
            if self.ledger.forget(obs.id, expect=obs.state):
                self._counts["forgotten"] += 1

    def _forget_foreign(self, line: AgentRequest) -> None:
        """Leave any request to its stage, which also checks for lost drafts."""
        assert line.occurrence is not None
        obs = self.ledger.observation_at(line.locator, line.occurrence)
        if obs is None:
            return
        if self.ledger.forget(obs.id, expect=obs.state):
            self._counts["forgotten"] += 1

    def _bob_refused(
        self, exc: BobCommandError, obs: Observation | None = None
    ) -> None:
        if exc.error_code == "not_writer":
            raise NotWriterError(exc.message, hint=exc.hint) from exc
        if exc.error_code == "wrong_machine":
            self._counts["foreign"] += 1
            # The line may have been anchored since ``obs`` was read.
            now = None if obs is None else self.ledger.observation(obs.id)
            if now is not None and self.ledger.forget(now.id, expect=now.state):
                self._counts["forgotten"] += 1
            return
        # stale_note, lock_busy, a closed or vanished task: try next tick.
        self._counts["deferred"] += 1


def _observed_line(line: AgentRequest) -> ObservedLine:
    assert line.occurrence is not None and line.intent_digest is not None
    return ObservedLine(
        locator=line.locator,
        occurrence=line.occurrence,
        residence=line.residence,
        intent_digest=line.intent_digest,
    )


def _key(line: AgentRequest) -> tuple[str, int]:
    assert line.occurrence is not None
    return line.locator, line.occurrence


# --------------------------------------------------------------------------- #
# The real directory
# --------------------------------------------------------------------------- #


class SaseDirectory:
    """:class:`Directory` over the ``sase`` CLI, read at most once per tick."""

    def __init__(
        self,
        load_projects: Callable[[], Sequence[SaseProject]],
        load_visibility: Callable[[], VisibilityLookup],
    ) -> None:
        self._load_projects = load_projects
        self._load_visibility = load_visibility
        self._projects: Sequence[SaseProject] | None = None
        self._visibility: VisibilityLookup | None = None

    def projects(self) -> Sequence[SaseProject]:
        if self._projects is None:
            self._projects = tuple(self._load_projects())
        return self._projects

    def visibility(
        self,
        project: SaseProject,
        mode: str = DIRECT_MODE,
        *,
        stores: Sequence[str] | None = None,
    ) -> StoreVisibility:
        if self._visibility is None:
            self._visibility = self._load_visibility()
        return resolve_store_visibility(self._visibility, project, mode, stores=stores)

    def report_stores(self) -> VisibilityResolver | None:
        """Reuse the tick's repository inventory and GitHub cache for reports."""
        if self._visibility is None:
            self._visibility = self._load_visibility()
        return (
            self._visibility
            if isinstance(self._visibility, VisibilityResolver)
            else None
        )

    def beads_store(
        self, project: SaseProject, *, fresh: bool = True
    ) -> StoreVisibility:
        """The actual destination ``beads`` store, resolved freshly by default.

        The mode-wide exposure test stays on :meth:`visibility`: its aggregate
        can be public solely because the primary, plans, or agents repo is
        public, and that must never publish a private bead's attachments. Callers
        check this store before export and again before upload. An in-tree
        store falls back to the primary repo; an absent attachment sidecar is
        never inferred from the primary's visibility here.
        """
        if self._visibility is None:
            self._visibility = self._load_visibility()
        lookup = self._visibility
        for_store = getattr(lookup, "for_store", None)
        if callable(for_store):
            resolved: StoreVisibility = for_store(project, "beads", fresh=fresh)
            return resolved
        # Test doubles supply a mode-wide callable: keep their answer without
        # pretending a missing sidecar was probed.
        return resolve_store_visibility(lookup, project, DIRECT_MODE)


def run_intake(
    *,
    ledger: Ledger,
    bob: IntakeBob,
    directory: Directory,
    config: BobSaseConfig,
    analyzer: Any | None = None,
    beads: Beads | None = None,
    cancels: CancelDesk | None = None,
) -> IntakeReport:
    """One intake pass; raises :class:`NotWriterError` on bob's writer pin."""
    return Intake(
        ledger=ledger,
        bob=bob,
        directory=directory,
        config=config,
        analyzer=analyzer,
        beads=beads,
        cancels=cancels,
    ).run()


__all__ = [
    "CHANGED",
    "COUNT_KEYS",
    "DIRECT_MODE",
    "DIRECT_SIZE",
    "MACHINES_EXCLUDED",
    "READ_AT_KEY",
    "Directory",
    "Intake",
    "IntakeBob",
    "IntakeReport",
    "NotWriterError",
    "Qualified",
    "SaseDirectory",
    "refusal_row",
    "retag_refusal",
    "row_text",
    "run_intake",
]
