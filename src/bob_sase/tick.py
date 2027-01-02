"""The dispatch tick: one single-instance pass of the ``#agent`` loop.

The ``bob_dispatch`` axe routine runs :func:`run_tick` about once a minute on
every machine bob's ``agents.machines`` lists, each for the tasks it owns
(``agents.writer`` owns the tasks that name no machine). While nothing is under way, a
tick stops after a cheap look at what it depends on (:mod:`bob_sase.rest`), with the
outcome ``no_op`` and the reason ``rest``. At the first change, and every five minutes
by default, it goes on as a full tick. Each full tick:

1. takes the tick's own lock, so two ticks never overlap, and then the dispatch
   ledger's writer lock. A tick that finds another one running exits at once with
   outcome ``busy``; for the ledger it waits a moment, because the short lane
   (:mod:`bob_sase.lane`) and gate answers use it, too;
2. sees to **canceled tasks** (:mod:`bob_sase.cancel`) and to runs that a person logged
   (:mod:`bob_sase.logged_runs`), whatever the intake switch
   says and before anything else can launch, and then to **edited tasks**
   (:mod:`bob_sase.live_updates`), so that a launch finds the current text, and to
   who has read the changes (:mod:`bob_sase.live_reach`);
3. runs the **intake** stages only while ``bob_sase.dispatch.enabled`` is true
   and no trip is set (the kill switch): intake, then draft, then claim
   (:mod:`bob_sase.draft`);
4. then runs the stages that do not depend on intake, whatever the switch
   says: the launch gates (:mod:`bob_sase.launch_gate`), the card reactions
   (:mod:`bob_sase.reactions`), then harvest (:mod:`bob_sase.harvest`), which
   lends out the ledger's lock between two agents.

The stages share what the run has read from sase
(:class:`~bob_sase.sase_api.RunReads`): each project's bead store is opened once and the
agent index is read once. A stage reads again just before it launches, closes a dropped
card's bead or calls a launch unproven. The next tick starts over.

A stage that fails is reported by its name and error class, and the next
stage still runs. A ``not_writer`` refusal (this host is not a configured
machine, or the default is unset) makes the tick's outcome ``refused`` and
posts nothing: harvest owns notifications. A ``wrong_machine`` refusal (another
machine owns the task) only skips or drops that request. The result is counts
and milliseconds only, never vault text.

A tick has :data:`TICK_SECONDS`. After that it begins no other stage, and harvest no
other request: the next tick runs in full, and its harvest goes on with the first one
that this one did not reach. A step under way is never cut off, so a slow one can still
run into the job's ``job_timeout``.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, Final, Literal, cast

from bob_sase.bob_client import BobClient
from bob_sase.cancel import CANCEL_COUNT_KEYS, CancelBob, CancelDesk, record_stops
from bob_sase.config import BobSaseConfig
from bob_sase.draft import DRAFT_COUNT_KEYS, run_claim, run_draft
from bob_sase.enforcement import PlanSupport, ResearchSupport
from bob_sase.errors import BobSaseError
from bob_sase.harvest import (
    HARVEST_COUNT_KEYS,
    LAST_TICK_KEY,
    HarvestBob,
    agents_to_follow,
    record_last_tick,
    run_harvest,
)
from bob_sase.intake import (
    COUNT_KEYS,
    Directory,
    NotWriterError,
    SaseDirectory,
    run_intake,
)
from bob_sase.late_links import Deadline
from bob_sase.launch_gate import GATE_COUNT_KEYS, GateBob, run_gates
from bob_sase.ledger import (
    Clock,
    Ledger,
    LedgerBusyError,
    LedgerError,
    only_run,
    open_ledger,
)
from bob_sase.ledger.rows import iso
from bob_sase.live_reach import REACH_COUNT_KEYS, ReachBob, ReachDesk
from bob_sase.live_updates import LIVE_COUNT_KEYS, LiveBob, UpdateDesk
from bob_sase.logged_runs import LOG_COUNT_KEYS, LogBob, LogDesk
from bob_sase.models import UNREVIEWED_STATES, AgentNote
from bob_sase.reactions import REACTION_COUNT_KEYS, run_reactions
from bob_sase.rest import LOOK_STEP, REST_REASON, RestDesk
from bob_sase.sase_api import (
    READ_COUNT_KEYS,
    Admission,
    Agents,
    BeadCancels,
    Beads,
    Gates,
    HostCompletionLookup,
    Launcher,
    Notifier,
    ResearchClanLookup,
    RunReads,
    SaseAdmission,
    SaseAgents,
    SaseBeadCancels,
    SaseBeads,
    SaseGates,
    SaseHostCompletion,
    SaseLauncher,
    SaseNotifier,
    SaseResearchClan,
    SaseTaskSwarms,
    TaskSwarmLookup,
)
from bob_sase.sase_client import SaseClient
from bob_sase.visibility import VisibilityLookup, VisibilityResolver

#: The axe routine and job that run the tick (``default_config.yml``).
ROUTINE_NAME: Final = "bob_dispatch"
JOB_NAME: Final = "dispatch_tick"
#: Keeps two ticks apart (:func:`~bob_sase.ledger.only_run`).
TICK_RUN: Final = "tick"
#: How long a tick waits for the ledger. A lane pass or a gate answer takes seconds.
LOCK_WAIT_SECONDS: Final = 30.0
#: How long a tick may take before it leaves the rest to the next one. A step that has
#: begun is never cut off, so this is well below ``job_timeout``, which kills the job.
TICK_SECONDS: Final = 140.0

Outcome = Literal["ok", "no_op", "busy", "refused", "failed"]
IntakeMode = Literal["on", "off", "tripped"]
#: Counts that mean the tick changed something.
ACTION_KEYS: Final = frozenset(
    {
        "baselined",
        "settled",
        "anchored",
        "rows_written",
        "rows_cleared",
        "reserved",
        "joined",
        "held",
        "raced",
        "forgotten",
        "drafted",
        "withdrawn",
        "adopted",
        "claimed",
        "reclaimed",
        "gated",
        "restaged",
        "launched",
        "unacked",
        "dropped",
        "revoked",
        "accepted",
        "redo_reserved",
        "redo_drafted",
        "redo_claimed",
        "backfilled",
        "notes",
        "harvested",
        "refreshed",
        "notified",
        "tripped",
        "acked",
        "unproven",
        "closed_tasks",
        "granted",
        "late_links",
        "late_notes",
        "task_updates",
        "update_notes",
        "done_reminders",
        "epic_notes",
        "change_facts",
        *CANCEL_COUNT_KEYS,
        *LOG_COUNT_KEYS,
    }
)
#: Every count the admission report adds to the tick's.
REPORT_COUNT_KEYS: Final = ("reported", "report_failed")
#: Every count a tick reports, in summary order.
TICK_COUNT_KEYS: Final = (
    *COUNT_KEYS,
    *(key for key in DRAFT_COUNT_KEYS if key not in COUNT_KEYS),
    *(key for key in GATE_COUNT_KEYS if key not in COUNT_KEYS),
    *(key for key in REACTION_COUNT_KEYS if key not in COUNT_KEYS),
    *(key for key in HARVEST_COUNT_KEYS if key not in COUNT_KEYS),
    *CANCEL_COUNT_KEYS,
    *LOG_COUNT_KEYS,
    *LIVE_COUNT_KEYS,
    *REACH_COUNT_KEYS,
    *REPORT_COUNT_KEYS,
)


@dataclass
class TickContext:
    """What every stage of one tick shares (the writer lock is held)."""

    ledger: Ledger
    bob: GateBob
    directory: Directory
    config: BobSaseConfig
    beads: Beads
    gates: Gates
    launcher: Launcher
    agents: Agents
    notifier: Notifier
    host_completion: HostCompletionLookup | None = None
    research_clan: ResearchClanLookup | None = None
    task_swarms: TaskSwarmLookup | None = None
    research_support: ResearchSupport | None = None
    plan_support: PlanSupport | None = None
    admission: Admission | None = None
    image_uploader: object | None = None
    cancels: CancelDesk | None = None
    updates: ReachDesk | None = None
    report_failed: bool = False
    reads: RunReads = field(default_factory=RunReads)
    #: When the run has to be done. The short lane keeps its own time.
    deadline: Deadline | None = None
    #: Bob's agent notes as the admission report read them, at the start of the tick.
    notes: Sequence[AgentNote] = ()


StageRun = Callable[[TickContext], Mapping[str, int]]


@dataclass(frozen=True)
class Stage:
    """One named step of the tick.

    ``intake`` stages run only while intake is on (``dispatch.enabled`` and no
    trip); the others run on every full tick.
    """

    name: str
    run: StageRun
    intake: bool


def _cancels_stage(ctx: TickContext) -> Mapping[str, int]:
    if ctx.cancels is None:
        return {}
    logged = LogDesk(
        ledger=ctx.ledger,
        bob=cast(LogBob, ctx.bob),
        beads=ctx.beads,
        agents=ctx.agents,
        cancels=ctx.cancels,
        research_clan=ctx.research_clan,
        task_swarms=ctx.task_swarms,
    )
    counts = Counter(ctx.cancels.run()) + Counter(logged.run())
    record_stops(ctx.ledger)
    return counts


def _updates_stage(ctx: TickContext) -> Mapping[str, int]:
    return {} if ctx.updates is None else ctx.updates.run()


def _intake_stage(ctx: TickContext) -> Mapping[str, int]:
    report = run_intake(
        ledger=ctx.ledger,
        bob=ctx.bob,
        directory=ctx.directory,
        config=ctx.config,
        beads=ctx.beads,
        cancels=ctx.cancels,
    )
    if report.warned:
        ctx.reads.keep_awake("bob_warnings")
    return report.as_counts()


def _draft_stage(ctx: TickContext) -> Mapping[str, int]:
    return run_draft(
        ledger=ctx.ledger,
        bob=ctx.bob,
        directory=ctx.directory,
        config=ctx.config,
        beads=ctx.beads,
        image_uploader=ctx.image_uploader,
        cancels=ctx.cancels,
    )


def _claim_stage(ctx: TickContext) -> Mapping[str, int]:
    return run_claim(
        ledger=ctx.ledger,
        bob=ctx.bob,
        directory=ctx.directory,
        config=ctx.config,
        beads=ctx.beads,
        cancels=ctx.cancels,
    )


def _gates_stage(ctx: TickContext) -> Mapping[str, int]:
    return run_gates(
        ledger=ctx.ledger,
        bob=ctx.bob,
        directory=ctx.directory,
        config=ctx.config,
        beads=ctx.beads,
        gates=ctx.gates,
        launcher=ctx.launcher,
        admission=ctx.admission,
        skip_grants=ctx.report_failed,
        cancels=ctx.cancels,
        reads=ctx.reads,
    )


def _reactions_stage(ctx: TickContext) -> Mapping[str, int]:
    return run_reactions(
        ledger=ctx.ledger,
        bob=ctx.bob,  # type: ignore[arg-type]
        directory=ctx.directory,
        config=ctx.config,
        beads=ctx.beads,
        gates=ctx.gates,
        agents=ctx.agents,
        admission=ctx.admission,
        image_uploader=ctx.image_uploader,
        cancels=ctx.cancels,
        reads=ctx.reads,
        task_swarms=ctx.task_swarms,
    )


def _harvest_stage(ctx: TickContext) -> Mapping[str, int]:
    return run_harvest(
        ledger=ctx.ledger,
        bob=cast(HarvestBob, ctx.bob),
        config=ctx.config,
        beads=ctx.beads,
        gates=ctx.gates,
        agents=ctx.agents,
        notifier=ctx.notifier,
        host_completion=ctx.host_completion,
        research_clan=ctx.research_clan,
        task_swarms=ctx.task_swarms,
        research_support=ctx.research_support,
        plan_support=ctx.plan_support,
        admission=ctx.admission,
        directory=ctx.directory,
        launcher=ctx.launcher,
        sase=SaseClient(),
        image_uploader=ctx.image_uploader,
        cancels=ctx.cancels,
        reads=ctx.reads,
        deadline=ctx.deadline,
    )


#: The step before the stages, as :attr:`TickResult.stage_ms` names it.
REPORT_STEP: Final = "report"
#: The stages of a full tick, in order: canceled and edited tasks (always), then intake,
#: draft, and claim (intake-gated), then the launch gates, reactions, and harvest
#: (always).
CANCELS: Final = Stage("cancels", _cancels_stage, intake=False)
UPDATES: Final = Stage("updates", _updates_stage, intake=False)
INTAKE: Final = Stage("intake", _intake_stage, intake=True)
DRAFT: Final = Stage("draft", _draft_stage, intake=True)
CLAIM: Final = Stage("claim", _claim_stage, intake=True)
GATES: Final = Stage("gates", _gates_stage, intake=False)
REACTIONS: Final = Stage("reactions", _reactions_stage, intake=False)
HARVEST: Final = Stage("harvest", _harvest_stage, intake=False)


def default_stages() -> tuple[Stage, ...]:
    return (CANCELS, UPDATES, INTAKE, DRAFT, CLAIM, GATES, REACTIONS, HARVEST)


@dataclass(frozen=True)
class TickResult:
    """What one tick did: an outcome, counts and times, never vault text."""

    outcome: Outcome
    intake: IntakeMode | None = None
    counts: Mapping[str, int] = field(default_factory=dict)
    reason: str | None = None
    stages: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    #: How long the look, the admission report and each stage that ran took, in
    #: milliseconds.
    stage_ms: Mapping[str, int] = field(default_factory=dict)
    #: Bead stores opened, projects whose store failed, and reads of the agent index.
    reads: Mapping[str, int] = field(default_factory=dict)

    @property
    def job_status(self) -> Literal["ok", "no_op", "check_error"]:
        """The axe job result status for this outcome."""
        if self.outcome == "failed":
            return "check_error"
        return "ok" if self.outcome == "ok" else "no_op"

    def summary_fields(self) -> dict[str, str | int]:
        """The compact ``name: key=value …`` summary fields, counts only."""
        fields: dict[str, str | int] = {
            "outcome": self.outcome,
            "intake": self.intake or "-",
        }
        for key in TICK_COUNT_KEYS:
            fields[key] = int(self.counts.get(key, 0))
        for key in READ_COUNT_KEYS:
            fields[key] = int(self.reads.get(key, 0))
        for name, milliseconds in self.stage_ms.items():
            fields[f"{name}_ms"] = milliseconds
        fields["errors"] = len(self.errors)
        return fields

    def to_json(self) -> dict[str, object]:
        return {
            "outcome": self.outcome,
            "intake": self.intake,
            "counts": dict(self.counts),
            "reason": self.reason,
            "stages": list(self.stages),
            "errors": list(self.errors),
            "stage_ms": dict(self.stage_ms),
            "reads": dict(self.reads),
        }


def _for_run[Client](client: Client, reads: RunReads) -> Client:
    """``client`` reading through ``reads``, when it is one that can."""
    scoped: Any = getattr(client, "for_run", None)
    return cast("Client", scoped(reads)) if callable(scoped) else client


@dataclass(frozen=True)
class Clients:
    """Whom a run talks to. Each one that is left out is the real one."""

    bob: GateBob | None = None
    directory: Directory | None = None
    beads: Beads | None = None
    gates: Gates | None = None
    launcher: Launcher | None = None
    agents: Agents | None = None
    notifier: Notifier | None = None
    host_completion: HostCompletionLookup | None = None
    research_clan: ResearchClanLookup | None = None
    task_swarms: TaskSwarmLookup | None = None
    research_support: ResearchSupport | None = None
    plan_support: PlanSupport | None = None
    admission: Admission | None = None
    image_uploader: object | None = None
    cancels: BeadCancels | None = None


def run_tick(
    config: BobSaseConfig,
    *,
    env: Mapping[str, str] | None = None,
    clock: Clock | None = None,
    bob: GateBob | None = None,
    directory: Directory | None = None,
    beads: Beads | None = None,
    gates: Gates | None = None,
    launcher: Launcher | None = None,
    agents: Agents | None = None,
    notifier: Notifier | None = None,
    host_completion: HostCompletionLookup | None = None,
    research_clan: ResearchClanLookup | None = None,
    task_swarms: TaskSwarmLookup | None = None,
    research_support: ResearchSupport | None = None,
    plan_support: PlanSupport | None = None,
    admission: Admission | None = None,
    image_uploader: object | None = None,
    cancels: BeadCancels | None = None,
    stages: Sequence[Stage] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> TickResult:
    """Run one tick, or report ``busy`` while another one runs.

    Only a tick with its normal stages may rest. ``monotonic`` measures
    :data:`TICK_SECONDS`, in which the wait for the ledger counts, too.
    """
    deadline = Deadline(TICK_SECONDS, monotonic)
    clients = Clients(
        bob=bob,
        directory=directory,
        beads=beads,
        gates=gates,
        launcher=launcher,
        agents=agents,
        notifier=notifier,
        host_completion=host_completion,
        research_clan=research_clan,
        task_swarms=task_swarms,
        research_support=research_support,
        plan_support=plan_support,
        admission=admission,
        image_uploader=image_uploader,
        cancels=cancels,
    )
    try:
        with only_run(TICK_RUN, env):
            return run_pass(
                config,
                clients,
                stages=default_stages() if stages is None else stages,
                env=env,
                clock=clock,
                wait_seconds=LOCK_WAIT_SECONDS,
                may_rest=stages is None,
                deadline=deadline,
            )
    except LedgerBusyError:
        return TickResult(outcome="busy", reason="busy")


def run_pass(
    config: BobSaseConfig,
    clients: Clients,
    *,
    stages: Sequence[Stage],
    env: Mapping[str, str] | None = None,
    clock: Clock | None = None,
    wait_seconds: float = 0.0,
    record_as: str = LAST_TICK_KEY,
    may_rest: bool = False,
    deadline: Deadline | None = None,
    trust_unlinked: bool = False,
) -> TickResult:
    """Run ``stages`` once on the ledger, whose lock it takes within ``wait_seconds``.

    The result is also stored in the ledger's ``meta`` under ``record_as``. With
    ``may_rest``, the pass can end before the stages, and then that stays as it is.
    No stage begins after the ``deadline``. ``trust_unlinked`` is for the cancels stage
    (:attr:`~bob_sase.cancel.CancelDesk.trust_unlinked`).
    """
    bob = clients.bob or BobClient(config.bob_bin, env=env)
    admission = clients.admission or SaseAdmission()
    # Made here and dropped with the pass, so no run ever sees another run's reads.
    reads = RunReads()
    try:
        with open_ledger(env, clock=clock, wait_seconds=wait_seconds) as ledger:
            beads = _for_run(clients.beads or SaseBeads(), reads)
            ctx = TickContext(
                ledger=ledger,
                bob=bob,
                directory=clients.directory or default_directory(env),
                config=config,
                beads=beads,
                gates=clients.gates or SaseGates(),
                launcher=_for_run(clients.launcher or SaseLauncher(), reads),
                agents=_for_run(clients.agents or SaseAgents(), reads),
                notifier=clients.notifier or SaseNotifier(),
                host_completion=_for_run(
                    clients.host_completion or SaseHostCompletion(), reads
                ),
                research_clan=_for_run(
                    clients.research_clan or SaseResearchClan(), reads
                ),
                task_swarms=_for_run(clients.task_swarms or SaseTaskSwarms(), reads),
                research_support=clients.research_support,
                plan_support=clients.plan_support,
                admission=admission,
                image_uploader=clients.image_uploader,
                cancels=CancelDesk(
                    ledger=ledger,
                    bob=cast(CancelBob, bob),
                    sase=_for_run(clients.cancels or SaseBeadCancels(), reads),
                    beads=beads,
                    admission=admission,
                    reads=reads,
                    trust_unlinked=trust_unlinked,
                ),
                reads=reads,
                deadline=deadline,
            )
            assert ctx.cancels is not None
            ctx.updates = ReachDesk(
                ledger=ledger,
                bob=cast(ReachBob, bob),
                config=config,
                beads=ctx.beads,
                updates=UpdateDesk(
                    ledger=ledger,
                    bob=cast(LiveBob, bob),
                    directory=ctx.directory,
                    config=config,
                    beads=ctx.beads,
                    cancels=ctx.cancels,
                    image_uploader=clients.image_uploader,
                ),
            )
            ctx.cancels.ask_sync = ctx.updates.waiting
            reads.read_notes_along(ctx.updates.unread)
            reads.read_together(lambda: agents_to_follow(ledger, ctx.beads, ctx.notes))
            if not may_rest:
                return _run_stages(ctx, stages, record_as)
            rest = RestDesk(
                ledger=ledger,
                bob=bob,
                config=config,
                admission=admission,
                reach=ctx.updates,
                reads=reads,
                env=env,
            )
            return _look_first(ctx, rest, stages, record_as)
    except LedgerBusyError:
        return TickResult(outcome="busy", reason="busy")
    except LedgerError as exc:
        return TickResult(
            outcome="failed", reason="ledger", errors=(f"ledger: {_kind(exc)}",)
        )


def _admission_mode(ctx: TickContext) -> tuple[IntakeMode, bool]:
    """The intake mode the source report uses, and whether it inhibits.

    A ledger trip or a paused journal reports ``tripped``: the pause takes
    precedence over ``dispatch.enabled``. An unreadable journal status fails
    closed to an inhibiting mode so the tick never publishes a healthy ``on``.
    """
    trip = ctx.ledger.active_trip()
    if trip is not None:
        return "tripped", True
    admission = ctx.admission or SaseAdmission()
    try:
        paused = bool(admission.status().get("paused", False))
    except Exception:
        ctx.reads.keep_awake("no_journal")
        return "off", True
    if paused:
        return "tripped", True
    if ctx.config.dispatch.enabled:
        return "on", False
    return "off", True


def _report_admission(
    ctx: TickContext, mode: IntakeMode, inhibiting: bool
) -> Mapping[str, int]:
    """Report one source line; never raises, never publishes a healthy guess.

    On an unreadable backlog the tick reports an inhibiting mode (``off``,
    preserving ``tripped``) with no new grants. A failed report surfaces a
    sanitized failure count and the tick continues to harvest: the previous
    successful report stays valid in core until its freshness limit.
    """
    admission = ctx.admission or SaseAdmission()
    backlog_ok = True
    try:
        listed = ctx.bob.list_agents()
        if listed.warnings:
            ctx.reads.keep_awake("bob_warnings")
        ctx.notes = agents = listed.agents
        unreviewed = sum(1 for note in agents if note.state in UNREVIEWED_STATES)
    except Exception:
        backlog_ok = False
        unreviewed = 0
    report_mode: IntakeMode = mode
    if not backlog_ok:
        # Never publish a healthy zero by guessing: inhibit instead.
        report_mode = "tripped" if mode == "tripped" else "off"
    try:
        admission.report(intake=report_mode, unreviewed=int(unreviewed))
    except Exception:
        return {"report_failed": 1}
    if not backlog_ok:
        return {"reported": 1, "report_failed": 1}
    if inhibiting and mode in ("off", "tripped"):
        # Inhibiting reports are still successful reports; count them.
        return {"reported": 1}
    return {"reported": 1}


def _look_first(
    ctx: TickContext, rest: RestDesk, stages: Sequence[Stage], record_as: str
) -> TickResult:
    """Stop after a look if nothing changed on a machine at rest, else run it all."""
    if not ctx.config.dispatch.rest_seconds:
        rest.forget()
        return _run_stages(ctx, stages, record_as)
    began = time.monotonic()
    rests = rest.look()
    took = {LOOK_STEP: round((time.monotonic() - began) * 1000)}
    if rests:
        return TickResult(
            outcome="no_op",
            intake=_ledger_intake(ctx),
            reason=REST_REASON,
            stage_ms=took,
            reads=dict.fromkeys(READ_COUNT_KEYS, 0),
        )
    result = _run_stages(ctx, stages, record_as, stage_ms=took)
    with suppress(LedgerBusyError):  # harvest did not get the lock back
        rest.settle(result.outcome, result.counts, result.reads)
    return result


def _ledger_intake(ctx: TickContext) -> IntakeMode:
    """Whether the intake stages may run, by the ledger's trip and the switch."""
    if ctx.ledger.active_trip() is not None:
        return "tripped"
    return "on" if ctx.config.dispatch.enabled else "off"


def _run_stages(
    ctx: TickContext,
    stages: Sequence[Stage],
    record_as: str,
    *,
    stage_ms: Mapping[str, int] | None = None,
) -> TickResult:
    """Run the admission report and the stages. ``stage_ms`` is what came before."""
    intake = _ledger_intake(ctx)
    counts: Counter[str] = Counter()
    ran: list[str] = []
    errors: list[str] = []
    stage_ms = dict(stage_ms or {})
    refused = False

    @contextmanager
    def timed(name: str) -> Iterator[None]:
        began = time.monotonic()
        try:
            yield
        finally:
            stage_ms[name] = round((time.monotonic() - began) * 1000)

    # Report before issuing any grant: a trip harvest raises is reported
    # by the next tick, not this one. A busy tick never reaches here, and
    # the dry-run job never calls run_tick, so neither reports.
    try:
        with timed(REPORT_STEP):
            mode, inhibiting = _admission_mode(ctx)
            reported = _report_admission(ctx, mode, inhibiting)
        counts.update(reported)
        ctx.report_failed = int(reported.get("report_failed", 0)) > 0
    except Exception:
        counts.update({"report_failed": 1})
        ctx.report_failed = True
    for stage in stages:
        if stage.intake and (intake != "on" or refused):
            continue
        if ctx.deadline is not None and ctx.deadline.spent:
            counts["deferred"] += 1
            ctx.reads.keep_awake("out_of_time")
            break
        ran.append(stage.name)
        try:
            with timed(stage.name):
                counts.update(stage.run(ctx))
        except NotWriterError:
            refused = True
        except (BobSaseError, LedgerError) as exc:
            errors.append(f"{stage.name}: {_kind(exc)}")
    acted = any(counts[key] for key in ACTION_KEYS)
    outcome: Outcome
    reason: str | None = None
    if refused:
        outcome, reason = "refused", "not_writer"
    elif errors:
        outcome, reason = "failed", "stage_failed"
    elif acted:
        outcome = "ok"
    else:
        outcome = "no_op"
        reason = {"off": "intake_off", "tripped": "tripped"}.get(intake, "quiet")
    result = TickResult(
        outcome=outcome,
        intake=intake,
        counts=dict(counts),
        reason=reason,
        stages=tuple(ran),
        errors=tuple(errors),
        stage_ms=stage_ms,
        reads={key: ctx.reads.counts[key] for key in READ_COUNT_KEYS},
    )
    record = {
        "at": iso(ctx.ledger.now()),
        "outcome": result.outcome,
        "intake": result.intake,
        "reason": result.reason,
        "stages": list(result.stages),
        "counts": {key: int(result.counts.get(key, 0)) for key in TICK_COUNT_KEYS},
        "not_writer": result.reason == "not_writer",
        "stage_ms": dict(result.stage_ms),
        "reads": dict(result.reads),
    }
    with suppress(LedgerBusyError):  # harvest did not get the lock back
        record_last_tick(ctx.ledger, record, key=record_as)
    return result


def default_directory(env: Mapping[str, str] | None = None) -> SaseDirectory:
    """Projects and store visibility from the ``sase`` CLI, read lazily."""
    sase = SaseClient(env=env)

    def visibility() -> VisibilityLookup:
        # Return the resolver itself so ``SaseDirectory.beads_store`` can call
        # ``for_store``. The bound ``for_project_mode`` method is mode-wide and
        # would publish a mixed-visibility project's private bead attachments.
        return VisibilityResolver(sase.repos(), env=env)

    return SaseDirectory(sase.projects, visibility)


def _kind(exc: BaseException) -> str:
    """An error's class and bob code only: messages can carry vault paths."""
    code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
    name = type(exc).__name__
    return f"{name}({code})" if isinstance(code, str) and code else name


__all__ = [
    "ACTION_KEYS",
    "CANCELS",
    "CLAIM",
    "DRAFT",
    "GATES",
    "HARVEST",
    "INTAKE",
    "JOB_NAME",
    "LOCK_WAIT_SECONDS",
    "REPORT_COUNT_KEYS",
    "REPORT_STEP",
    "ROUTINE_NAME",
    "TICK_COUNT_KEYS",
    "TICK_RUN",
    "TICK_SECONDS",
    "UPDATES",
    "Clients",
    "Stage",
    "TickContext",
    "TickResult",
    "default_directory",
    "default_stages",
    "run_pass",
    "run_tick",
]
