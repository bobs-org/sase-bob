"""The checks behind ``sase bob status`` and ``sase bob doctor``.

Both commands are report-only: they run read-only ``bob`` verbs and never
write anything. Both probe ``bob agents list`` and ``bob agents requests``.
``doctor`` (``deep``) adds extra checks: the sase-block analyzer, task-owned
block reporting, bob's wait labels, the configured default model, and whether this host
is a configured machine while intake is on. Write verbs are never probed. Both also
read the ``#bob`` macro journal (:mod:`bob_sase.journal`) and report its recent
problems.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any, Final, Literal

from bob_sase import __version__, journal
from bob_sase.bob_client import (
    AGENTS_VERBS,
    BOB_AGENTS_RELEASE,
    CONTRACTS,
    BobClient,
    BobVersion,
    parse_agents_verbs,
)
from bob_sase.cancel import SLOW_STOP, Stop
from bob_sase.config import BobSaseConfig
from bob_sase.enforcement import (
    EnforcementSupport,
    Epic4Support,
    PlanSupport,
    ResearchSupport,
    detect_enforcement_support,
    detect_plan_support,
    detect_project_read,
    detect_research_support,
    detect_research_swarm_macro,
)
from bob_sase.errors import BobSaseError
from bob_sase.gateway import (
    GatewaySupport,
    detect_for_bead_support,
    detect_gateway_support,
)
from bob_sase.late_links import LateCheck
from bob_sase.live_updates import LiveStatus
from bob_sase.models import (
    AGENT_STATES,
    SASE_BLOCK_SCHEMA_VERSION,
    AgentList,
    MachinesRecord,
    owner_of,
)
from bob_sase.paths import vault_dir
from bob_sase.sase_api import (
    SaseBlockSupport,
    TaskSwarmSupport,
    bead_attach_available,
    check_model,
    detect_sase_block_support,
    detect_task_swarm_support,
    live_updates_on,
    task_updates_available,
)
from bob_sase.start_times import TARGET_MEDIAN, TARGET_SLOWEST_TENTH, StartTimes

CheckStatus = Literal["ok", "warn", "error"]
REPORT_SCHEMA_VERSION = 1
_SEVERITY: dict[CheckStatus, int] = {"ok": 0, "warn": 1, "error": 2}


@dataclass(frozen=True)
class Check:
    """One line of the doctor report."""

    id: str
    status: CheckStatus
    summary: str
    hint: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "summary": self.summary,
            "hint": self.hint,
        }


@dataclass(frozen=True)
class ContractFacts:
    """What sase-bob reads for one verb, and what bob answered when probed."""

    verb: str
    supported: tuple[int, ...]
    writes: bool
    observed: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "verb": self.verb,
            "supported": list(self.supported),
            "writes": self.writes,
            "observed": self.observed,
        }


@dataclass(frozen=True)
class HealthReport:
    """Everything ``status`` and ``doctor`` print."""

    bob_path: str | None
    bob_version: str | None
    agents_available: bool | None
    contracts: tuple[ContractFacts, ...]
    vault: Path
    vault_exists: bool
    config: BobSaseConfig
    agents: AgentList | None
    requests: tuple[int, int] | None = None
    foreign: int = 0
    machines: MachinesRecord | None = None
    journal_path: Path | None = None
    macro_problems: tuple[journal.JournalEntry, ...] = ()
    checks: tuple[Check, ...] = field(default=())
    dispatch: Mapping[str, Any] | None = None

    @property
    def worst(self) -> CheckStatus:
        worst: CheckStatus = "ok"
        for check in self.checks:
            if _SEVERITY[check.status] > _SEVERITY[worst]:
                worst = check.status
        return worst

    def count(self, status: CheckStatus) -> int:
        return sum(1 for check in self.checks if check.status == status)

    def to_json(self, command: str) -> dict[str, Any]:
        agents: dict[str, Any] | None = None
        if self.agents is not None:
            agents = {
                "total": len(self.agents.agents),
                "active": len(self.agents.active),
                "by_state": self.agents.count_by_state(),
            }
        requests: dict[str, Any] | None = None
        if self.requests is not None:
            requests = {
                "total": self.requests[0],
                "eligible": self.requests[1],
                "foreign": self.foreign,
            }
            if self.machines is not None:
                requests["machines"] = self.machines.to_json()
        return {
            "schema_version": REPORT_SCHEMA_VERSION,
            "command": command,
            "ok": self.worst != "error",
            "bob_sase": __version__,
            "bob": {
                "path": self.bob_path,
                "version": self.bob_version,
                "agents_available": self.agents_available,
                "agents_release": BOB_AGENTS_RELEASE,
            },
            "contracts": [facts.to_json() for facts in self.contracts],
            "vault": {"path": str(self.vault), "exists": self.vault_exists},
            "config": self.config.summary(),
            "agents": agents,
            "requests": requests,
            "macro": {
                "journal": str(self.journal_path) if self.journal_path else None,
                "window_days": journal.PROBLEM_WINDOW.days,
                "problems": [entry.to_json() for entry in self.macro_problems],
            },
            "dispatch": self.dispatch,
            "checks": [check.to_json() for check in self.checks],
        }


def collect(
    config: BobSaseConfig,
    *,
    client: BobClient | None = None,
    env: Mapping[str, str] | None = None,
    deep: bool = False,
    support: EnforcementSupport | None = None,
    research_support: ResearchSupport | None = None,
    epic4_support: Epic4Support | None = None,
    plan_support: PlanSupport | None = None,
    research_swarm_macro: bool | None = None,
    gateway_support: GatewaySupport | None = None,
    sase_block_support: SaseBlockSupport | None = None,
    bead_attach: bool | None = None,
    task_swarm_support: TaskSwarmSupport | None = None,
) -> HealthReport:
    """Run every check. ``deep`` adds doctor-only analyzer and host checks."""
    client = client or BobClient(config.bob_bin, env=env)
    checks: list[Check] = []
    observed: dict[str, int] = {}

    vault = vault_dir(client.env)
    vault_exists = vault.is_dir()
    if vault_exists:
        checks.append(Check("vault", "ok", f"Bob vault at {vault}"))
    else:
        checks.append(
            Check(
                "vault",
                "error",
                f"no Bob vault at {vault}",
                hint="set BOB_DIR to your vault, or clone it to ~/bob",
            )
        )

    checks.extend(_config_checks(config))
    journal_path = journal.journal_path(client.env)
    macro_problems = tuple(journal.recent_problems(journal.read(client.env)))
    checks.append(_macro_check(macro_problems, journal_path))
    dispatch_snapshot, dispatch_checks = _dispatch_checks(config, env=env)
    checks.extend(dispatch_checks)
    mode_support = support
    if config.enforcement.enabled and mode_support is None:
        mode_support = detect_enforcement_support()
    checks.append(_enforcement_check(config, support=mode_support))
    checks.extend(
        _modes_checks(
            config,
            research_support=research_support,
            epic4_support=epic4_support,
            enforcement_support=mode_support,
            plan_support=plan_support,
            research_swarm_macro=research_swarm_macro,
        )
    )
    checks.append(
        _swarms_check(config, support=mode_support, planner=task_swarm_support)
    )
    gateway_found = gateway_support
    if config.gateway.gate_id and gateway_found is None:
        gateway_found = detect_gateway_support(client)
    checks.append(_gateway_check(config, support=gateway_found))
    if deep:
        checks.append(_sase_block_analyzer_check(sase_block_support))
        checks.append(_bead_attach_check(bead_attach))
        if config.linked_tasks.enabled and not detect_project_read():
            checks.append(
                Check(
                    "linked_tasks.reports",
                    "warn",
                    "This sase lacks `sase artifact read -p`.",
                    hint="Update sase to show research references on linked tasks.",
                )
            )
        if config.dispatch.default_model:
            checks.append(_default_model_check(config.dispatch.default_model))

    bob_path = bob_version = None
    agents_available: bool | None = None
    agents: AgentList | None = None
    requests: tuple[int, int] | None = None
    foreign = 0
    machines: MachinesRecord | None = None
    try:
        bob_path = client.executable()
    except BobSaseError as exc:
        checks.append(Check("bob.executable", "error", exc.message, exc.hint))
    else:
        checks.append(Check("bob.executable", "ok", f"bob at {bob_path}"))
        version = _read_version(client)
        agents_available, agents_help, agents_check = _agents_check(client)
        bob_version, version_check = _version_check(
            version, agents_available, agents_help
        )
        checks.append(version_check)
        checks.append(agents_check)

    if agents_available:
        if deep:
            checks.append(_bead_note_check(client))
        try:
            agents = client.list_agents()
        except BobSaseError as exc:
            checks.append(Check("contract.agents-list", "error", exc.message, exc.hint))
        else:
            observed["agents list"] = agents.schema_version
            checks.append(
                Check(
                    "contract.agents-list",
                    "ok",
                    f"`bob agents list` speaks schema_version {agents.schema_version}",
                )
            )
            checks.extend(_agent_state_checks(agents))
            checks.extend(_task_changes_checks(config, agents))
        try:
            report = client.requests()
        except BobSaseError as exc:
            checks.append(
                Check("contract.agents-requests", "error", exc.message, exc.hint)
            )
        else:
            observed["agents requests"] = report.schema_version
            eligible = sum(1 for request in report.requests if request.eligible)
            foreign = sum(
                1 for request in report.requests if not owner_of(request).owned
            )
            requests = (len(report.requests), eligible)
            machines = report.machines
            checks.append(
                Check(
                    "contract.agents-requests",
                    "ok",
                    f"`bob agents requests` speaks schema_version "
                    f"{report.schema_version} ({len(report.requests)} tagged, "
                    f"{eligible} eligible)",
                )
            )
            if deep:
                checks.append(_sase_block_requests_check(report.schema_version))
                checks.append(_wait_labels_check(report.agent_wait_labels))
                if (
                    config.dispatch.enabled
                    and machines.configured
                    and machines.current_host not in machines.configured
                ):
                    host = machines.current_host
                    checks.append(
                        Check(
                            "dispatch.host",
                            "error",
                            f"intake is on but this host ({host}) is not a "
                            "configured machine",
                            hint="add this host to bob's machines, or turn intake off",
                        )
                    )

    contracts = tuple(
        ContractFacts(
            verb=contract.verb,
            supported=contract.supported,
            writes=contract.writes,
            observed=observed.get(contract.verb),
        )
        for contract in CONTRACTS.values()
    )
    return HealthReport(
        bob_path=bob_path,
        bob_version=bob_version,
        agents_available=agents_available,
        contracts=contracts,
        vault=vault,
        vault_exists=vault_exists,
        config=config,
        agents=agents,
        requests=requests,
        foreign=foreign,
        machines=machines,
        journal_path=journal_path,
        macro_problems=macro_problems,
        checks=tuple(checks),
        dispatch=dispatch_snapshot,
    )


def _sase_block_requests_check(schema_version: int) -> Check:
    """Note whether this bob reports task-owned ``sase`` blocks (requests v2+)."""
    if schema_version >= SASE_BLOCK_SCHEMA_VERSION:
        return Check(
            "sase_block.requests",
            "ok",
            "`bob agents requests` reports task-owned sase blocks "
            f"(schema_version {schema_version})",
        )
    return Check(
        "sase_block.requests",
        "warn",
        f"`bob agents requests` still speaks schema_version {schema_version}: "
        "it cannot report task-owned sase blocks",
        hint="update bob-cli so `bob agents requests` answers schema_version "
        f"{SASE_BLOCK_SCHEMA_VERSION}",
    )


def _wait_labels_check(labels: Sequence[str] | None) -> Check:
    """Report whether this bob knows which links keep an agent waiting."""
    name = "bob.agent_wait_labels"
    if labels is None:
        return Check(
            name,
            "warn",
            "this bob ignores relations.agent_wait_labels: a tagged task that has to "
            "wait for another one would launch at once",
            hint="update bob-cli before you set that key",
        )
    if not labels:
        return Check(name, "ok", "no link label keeps an agent waiting")
    named = ", ".join(f"“{label}”" for label in labels)
    return Check(name, "ok", f"links that keep an agent waiting: {named}")


def _sase_block_analyzer_check(support: SaseBlockSupport | None) -> Check:
    """Report whether this sase can statically analyze ``sase`` blocks."""
    found = support if support is not None else detect_sase_block_support()
    if found.ready:
        return Check(
            "sase_block.analyzer",
            "ok",
            "`sase.macro.sase_block.analyze_sase_block` is available",
        )
    return Check(
        "sase_block.analyzer",
        "warn",
        "this sase lacks `sase.macro.sase_block.analyze_sase_block`: tasks "
        "with a sase block cannot be dispatched",
        hint="upgrade sase (and sase-core)",
    )


def _bead_attach_check(attaches: bool | None) -> Check:
    """Report whether a task on this machine can work on a bead that it names."""
    name = "sase_block.for"
    if bead_attach_available() if attaches is None else attaches:
        return Check(name, "ok", "a task can work on an existing bead with #for")
    return Check(
        name,
        "warn",
        "this sase can't attach beads: tasks with #for in their sase block are refused",
        hint="update sase",
    )


def _bead_note_check(client: BobClient) -> Check:
    support = detect_for_bead_support(client)
    if support.flags and support.closed_elsewhere:
        return Check("bob.for_bead", "ok", "agent notes report the outcome of #for")
    if support.flags:
        return Check(
            "bob.for_bead",
            "warn",
            "bob agents update lacks closed_elsewhere. Agent notes show only "
            "the bead ID when it closed without this run.",
            hint="update bob-cli",
        )
    return Check(
        "bob.for_bead",
        "warn",
        "bob agents update lacks --for-bead or --for-bead-state. "
        "Agent notes omit the outcome of #for.",
        hint="update bob-cli",
    )


def _default_model_check(model: str) -> Check:
    """Report whether this sase knows ``bob_sase.dispatch.default_model``."""
    key = "bob_sase.dispatch.default_model"
    found = check_model(model, name=key)
    if found.known:
        return Check(
            "dispatch.default_model",
            "ok",
            f"tasks launch on {model} unless their sase block sets a model",
        )
    if found.known is None:
        return Check(
            "dispatch.default_model",
            "warn",
            f"could not check {key} ({model}): this sase cannot classify models",
            hint="upgrade sase (and sase-core)",
        )
    return Check(
        "dispatch.default_model",
        "error",
        found.message,
        hint=f'set {key} to a model or a quoted "@alias" sase knows, or to ""',
    )


def _config_checks(config: BobSaseConfig) -> list[Check]:
    if not config.issues:
        return [Check("config", "ok", f"bob_sase config from {config.source}")]
    return [
        Check(
            "config",
            "warn",
            issue,
            hint="fix the bob_sase: block in your sase.yml",
        )
        for issue in config.issues
    ]


def _macro_check(problems: tuple[journal.JournalEntry, ...], path: Path) -> Check:
    days = journal.PROBLEM_WINDOW.days
    if not problems:
        return Check("macro.journal", "ok", f"no #bob macro problems in {days} days")
    count = len(problems)
    noun = "problem" if count == 1 else "problems"
    return Check(
        "macro.journal",
        "warn",
        f"{count} #bob macro {noun} in {days} days; latest: "
        f"{journal.describe(problems[-1])}",
        hint=f"the macro never blocks a launch; see {path} for each one",
    )


def _read_version(client: BobClient) -> BobVersion | Check:
    try:
        return client.version()
    except BobSaseError as exc:
        return Check("bob.version", "warn", exc.message, exc.hint)


def _version_check(
    version: BobVersion | Check,
    agents_available: bool | None,
    agents_help: str | None,
) -> tuple[str | None, Check]:
    """Judge ``bob --version``; below the release, judge the verbs bob lists.

    A post-release dev build (``0.9.1+17.g…``) reads as older than
    :data:`BOB_AGENTS_RELEASE` yet may already ship every ``bob agents`` verb,
    so an older version warns only when ``bob agents --help`` lacks a verb.
    """
    if isinstance(version, Check):
        return None, version
    newer = version.at_least(BOB_AGENTS_RELEASE)
    if newer is None:
        return version.text, Check(
            "bob.version",
            "warn",
            f"could not parse `bob --version` output {version.raw!r}",
        )
    if newer:
        return version.text, Check("bob.version", "ok", f"bob {version.text}")
    update = f"update bob-cli to {BOB_AGENTS_RELEASE} or newer"
    if agents_available is None:
        return version.text, Check(
            "bob.version",
            "warn",
            f"bob {version.text} is older than {BOB_AGENTS_RELEASE}, and "
            "`bob agents --help` failed, so its verbs are unknown",
            hint=update,
        )
    listed = parse_agents_verbs(agents_help or "")
    missing = [verb for verb in AGENTS_VERBS if verb not in listed]
    if not missing:
        return version.text, Check(
            "bob.version",
            "ok",
            f"bob {version.text} (older than {BOB_AGENTS_RELEASE}, but it ships "
            "every `bob agents` verb)",
        )
    noun = "verb" if len(missing) == 1 else "verbs"
    return version.text, Check(
        "bob.version",
        "warn",
        f"bob {version.text} is older than {BOB_AGENTS_RELEASE} and lacks the "
        f"`bob agents` {noun} {', '.join(missing)}",
        hint=update,
    )


def _agents_check(client: BobClient) -> tuple[bool | None, str | None, Check]:
    """Probe ``bob agents --help``: (available, help text, check)."""
    try:
        help_text = client.agents_help()
    except BobSaseError as exc:
        return None, None, Check("bob.agents", "error", exc.message, exc.hint)
    if help_text is not None:
        return True, help_text, Check("bob.agents", "ok", "`bob agents` is available")
    return (
        False,
        None,
        Check(
            "bob.agents",
            "error",
            "this bob has no `bob agents` noun",
            hint=f"update bob-cli to {BOB_AGENTS_RELEASE} or newer",
        ),
    )


def _dispatch_checks(
    config: BobSaseConfig, *, env: Mapping[str, str] | None = None
) -> tuple[dict[str, Any], list[Check]]:
    """Ledger, trip, intake, and the inert routine: report-only, never a write."""
    from bob_sase.harvest import dispatch_status
    from bob_sase.lane import LANE_JOB_NAME, LANE_ROUTINE_NAME
    from bob_sase.ledger import ledger_path
    from bob_sase.tick import JOB_NAME, ROUTINE_NAME

    status = dispatch_status(config, env=env)
    path = ledger_path(env)
    snapshot = status.to_json()
    checks: list[Check] = []
    if path.is_file():
        checks.append(Check("dispatch.ledger", "ok", f"dispatch ledger at {path}"))
    else:
        checks.append(
            Check("dispatch.ledger", "ok", "no dispatch ledger yet (the loop is inert)")
        )
    if status.trip_reason:
        checks.append(
            Check(
                "dispatch.trip",
                "warn",
                f"intake tripped: {status.trip_reason}",
                hint="clear it with `sase bob dispatch resume --reason`",
            )
        )
    else:
        checks.append(Check("dispatch.trip", "ok", "intake is not tripped"))
    checks.append(Check("dispatch.intake", "ok", f"intake {status.intake}"))
    checks.append(_late_links_check(config, status.late_links))
    checks.append(_live_updates_check(config, status.live_updates))
    checks.append(_start_times_check(status.start_times))
    checks.append(_logged_runs_check(status.lost_runs))
    checks.append(_stopping_check(status.slow_stops))
    checks.append(
        Check(
            "dispatch.routine",
            "ok",
            f"{ROUTINE_NAME}.{JOB_NAME} and {LANE_ROUTINE_NAME}.{LANE_JOB_NAME} run "
            "only where this host's sase config enables them",
        )
    )
    checks.append(
        Check(
            "dispatch.writer",
            "ok",
            "bob accepts dispatch writes from the machine that owns the task; "
            "agents.writer owns tasks that name none",
        )
    )
    return snapshot, checks


def _late_links_check(config: BobSaseConfig, last: LateCheck | None) -> Check:
    """Report the last check for links added after dispatch, in counts only."""
    name = "dispatch.late_links"
    if not config.linked_tasks.enabled:
        return Check(name, "ok", "linked tasks are off; no late check runs")
    if last is None:
        return Check(name, "ok", "no check for links added after dispatch yet")
    state = "checked" if last.finished_at is not None else "check under way since"
    facts = ", ".join(
        [
            f"{_count(last.watched, 'bead')} watched",
            f"{_count(last.links, 'link')} and {_count(last.notes, 'note')} added",
            f"{last.failed} failed",
        ]
    )
    return Check(
        name,
        "warn" if last.failed else "ok",
        f"late links {state} {last.started_at:%Y-%m-%d %H:%M} UTC: {facts}",
        hint="the next hourly check tries again" if last.failed else None,
    )


def _logged_runs_check(lost: Sequence[str]) -> Check:
    """Name the logged runs whose tasks can never run again without help."""
    name = "dispatch.logged_runs"
    if not lost:
        return Check(name, "ok", "no logged run is missing its bead")
    return Check(
        name,
        "warn",
        f"nobody finds the bead of {_count(len(lost), 'logged run')}, so nobody can "
        f"say that it is over: {', '.join(lost)}",
        hint="enable the project of that bead in sase again, or restore the bead",
    )


def _stopping_check(slow: Sequence[Stop]) -> Check:
    """Name the canceled and logged runs that do not come to an end."""
    name = "dispatch.stopping"
    minutes = int(SLOW_STOP.total_seconds() // 60)
    if not slow:
        return Check(name, "ok", f"no run has been stopping for over {minutes} minutes")
    runs = ", ".join(
        f"{stop.name} since {stop.since.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
        for stop in slow
    )
    return Check(
        name,
        "warn",
        f"{_count(len(slow), 'run')} still stopping after {minutes} minutes: {runs}",
        hint="the log of the bob_dispatch routine says what keeps it; the next run on "
        "its task may be waiting for it",
    )


def _live_updates_check(config: BobSaseConfig, status: LiveStatus) -> Check:
    """Say whether edited tasks reach their beads, and why some did not."""
    name = "dispatch.live_updates"
    if not config.live_updates.enabled:
        return Check(name, "ok", "live updates are off; a bead keeps its first text")
    if not task_updates_available():
        return Check(
            name,
            "warn",
            "live updates are on, but this sase cannot change a bead's task text, so "
            "they stay off",
            hint="upgrade sase, or set bob_sase.live_updates.enabled false",
        )
    facts = (
        f"live updates: {_count(status.followed, 'bead')} followed, {status.behind} "
        f"behind; {_count(status.updates, 'text')} and {_count(status.notes, 'note')} "
        f"sent; {status.unread} unread, {status.missed} missed"
    )
    if not status.blocked:
        return Check(name, "ok", facts)
    reasons = ", ".join(f"{count} {code}" for code, count in status.blocked.items())
    return Check(
        name,
        "warn",
        f"{facts}; blocked: {reasons}",
        hint="those beads keep their last text; see Live updates in docs/dispatch.md",
    )


#: What to look at when a step of a start is the slow one.
_SLOW_STEPS: Final = {
    "taken": "taking the tag",
    "granted": "drafting and granting it",
    "admitted": "SASE's admission",
}


def _start_times_check(times: StartTimes) -> Check:
    """Say whether tags become launches as fast as they should."""
    name = "dispatch.start_times"
    if times.median is None or times.slowest_tenth is None:
        return Check(name, "ok", "no start from a tag in the last 7 days")
    facts = (
        f"{_count(times.starts, 'start')} from a tag in 7 days: half within "
        f"{times.median:.0f}s, slowest tenth over {times.slowest_tenth:.0f}s"
    )
    if not times.misses_target or times.slowest_step is None:
        return Check(name, "ok", facts)
    return Check(
        name,
        "warn",
        f"{facts}; the slowest step is {_SLOW_STEPS[times.slowest_step]}",
        hint=f"the target is {TARGET_MEDIAN:.0f}s and {TARGET_SLOWEST_TENTH:.0f}s; see "
        "Start times in docs/dispatch.md",
    )


def _task_changes_checks(config: BobSaseConfig, agents: AgentList) -> list[Check]:
    """Say when bob's agent notes cannot hold what became of an edited task."""
    if (
        not live_updates_on(config)
        or not agents.agents
        or any(note.task_changes is not None for note in agents.agents)
    ):
        return []
    return [
        Check(
            "bob.task_changes",
            "warn",
            "live updates are on, but this bob's agent notes cannot say what became "
            "of an edited task, so its card stays silent",
            hint="upgrade bob-cli",
        )
    ]


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _enforcement_check(
    config: BobSaseConfig, *, support: EnforcementSupport | None = None
) -> Check:
    """Report when enforcement is on but this sase cannot honour the contract."""
    if not config.enforcement.enabled:
        return Check(
            "enforcement.sase",
            "ok",
            "enforcement is off; harvest stays epic 2",
        )
    found = support if support is not None else detect_enforcement_support()
    if found.ready:
        return Check(
            "enforcement.sase",
            "ok",
            "`sase bead return` and host_completion are available",
        )
    missing: list[str] = []
    if not found.bead_return:
        missing.append("`sase bead return`")
    if not found.host_completion:
        missing.append("`sase.agent.host_completion`")
    named = " and ".join(missing)
    return Check(
        "enforcement.sase",
        "error",
        f"enforcement is on but this sase lacks {named}",
        hint="upgrade sase, or set bob_sase.enforcement.enabled false",
    )


def _modes_checks(
    config: BobSaseConfig,
    *,
    enforcement_support: EnforcementSupport | None = None,
    plan_support: PlanSupport | None = None,
    research_support: ResearchSupport | None = None,
    epic4_support: Epic4Support | None = None,
    research_swarm_macro: bool | None = None,
) -> list[Check]:
    """Report mode prerequisites (Rule 10: plan/research require enforcement)."""
    checks: list[Check] = []
    if not config.modes.research:
        checks.append(Check("modes.research", "ok", "research mode is off"))
    elif not config.enforcement.enabled:
        checks.append(
            Check(
                "modes.research",
                "error",
                "research mode is on but enforcement is off",
                hint="set bob_sase.enforcement.enabled true or disable "
                "bob_sase.modes.research",
            )
        )
    else:
        if enforcement_support is None:
            enforcement_support = detect_enforcement_support()
        if not enforcement_support.ready:
            checks.append(
                Check(
                    "modes.research",
                    "error",
                    "research mode is on but enforcement support is unavailable",
                    hint="upgrade sase, or set bob_sase.modes.research false",
                )
            )
        else:
            research_found = research_support or (
                ResearchSupport(
                    epic4_support.lookup_research_clan,
                    epic4_support.lookup_research_report,
                )
                if epic4_support is not None
                else detect_research_support()
            )
            if not research_found.ready:
                missing: list[str] = []
                if not research_found.lookup_clan:
                    missing.append("`lookup_research_clan`")
                if not research_found.lookup_report:
                    missing.append("`lookup_research_report`")
                checks.append(
                    Check(
                        "modes.research",
                        "error",
                        "research mode is on but this sase lacks "
                        f"{' and '.join(missing)}",
                        hint="upgrade sase, or set bob_sase.modes.research false",
                    )
                )
            else:
                swarm = research_swarm_macro
                if swarm is None:
                    swarm = (
                        epic4_support.research_swarm_macro
                        if epic4_support is not None
                        else detect_research_swarm_macro()
                    )
                if swarm:
                    checks.append(
                        Check(
                            "modes.research",
                            "ok",
                            "research mode and its lookup and swarm support "
                            "are available",
                        )
                    )
                else:
                    checks.append(
                        Check(
                            "modes.research",
                            "error",
                            "research mode is on but #research_swarm is unavailable",
                            hint="install sase-research-artifacts, or disable "
                            "bob_sase.modes.research",
                        )
                    )

    if config.modes.plan and not config.enforcement.enabled:
        checks.append(
            Check(
                "modes.plan",
                "error",
                "plan mode is on but enforcement is off",
                hint="set bob_sase.enforcement.enabled true or disable "
                "bob_sase.modes.plan",
            )
        )
    elif config.modes.plan:
        if enforcement_support is None:
            enforcement_support = detect_enforcement_support()
        if not enforcement_support.ready:
            checks.append(
                Check(
                    "modes.plan",
                    "error",
                    "plan mode is on but enforcement support is unavailable",
                    hint="upgrade sase, or set bob_sase.modes.plan false",
                )
            )
        else:
            plan_found = plan_support or (
                PlanSupport(epic4_support.delegated_parent_close)
                if epic4_support is not None
                else detect_plan_support()
            )
            if plan_found.ready:
                checks.append(
                    Check(
                        "modes.plan",
                        "ok",
                        "plan mode and delegated parent close support are available",
                    )
                )
            else:
                checks.append(
                    Check(
                        "modes.plan",
                        "error",
                        "plan mode is on but delegated parent close is unavailable",
                        hint="upgrade sase, or set bob_sase.modes.plan false",
                    )
                )
    return checks


def _swarms_check(
    config: BobSaseConfig,
    *,
    support: EnforcementSupport | None = None,
    planner: TaskSwarmSupport | None = None,
) -> Check:
    """Report swarm blocks that are on, but that this host would refuse anyway."""
    off = "or set bob_sase.swarms.enabled false"
    if not config.swarms.enabled:
        return Check("swarms", "ok", "swarm blocks are off")
    if not config.enforcement.enabled:
        return Check(
            "swarms",
            "error",
            "swarm blocks are on but enforcement is off",
            hint=f"set bob_sase.enforcement.enabled true, {off}",
        )
    if not (support or detect_enforcement_support()).ready:
        return Check(
            "swarms",
            "error",
            "swarm blocks are on but enforcement support is unavailable",
            hint=f"upgrade sase, {off}",
        )
    if not (planner or detect_task_swarm_support()).ready:
        return Check(
            "swarms",
            "error",
            "swarm blocks are on but this sase cannot plan them",
            hint=f"upgrade sase, {off}",
        )
    return Check(
        "swarms",
        "ok",
        f"swarm blocks are on; more than {config.swarms.ask_over} agents ask first",
    )


def _gateway_check(
    config: BobSaseConfig, *, support: GatewaySupport | None = None
) -> Check:
    """Report when gate_id harvest is on but Bob or sase cannot honour it."""
    if not config.gateway.gate_id:
        return Check(
            "gateway.gate_id",
            "ok",
            "gate_id harvest is off",
        )
    found = support if support is not None else detect_gateway_support()
    if found.ready:
        return Check(
            "gateway.gate_id",
            "ok",
            "bob --gate-id and HostCompletion.pending_notification_id are available",
        )
    missing: list[str] = []
    if not found.bob_gate_id:
        missing.append("bob --gate-id")
    if not found.pending_gate:
        missing.append("HostCompletion.pending_notification_id")
    named = " and ".join(missing)
    return Check(
        "gateway.gate_id",
        "error",
        f"gate_id harvest is on but this host lacks {named}",
        hint="upgrade bob-cli and sase, or set bob_sase.gateway.gate_id false",
    )


def _agent_state_checks(agents: AgentList) -> list[Check]:
    unknown = sorted({note.state for note in agents.agents} - AGENT_STATES)
    if not unknown:
        return []
    return [
        Check(
            "agents.states",
            "warn",
            f"agent notes use state(s) this sase-bob does not know: "
            f"{', '.join(unknown)}",
            hint="update sase-bob",
        )
    ]


__all__ = [
    "REPORT_SCHEMA_VERSION",
    "Check",
    "CheckStatus",
    "ContractFacts",
    "HealthReport",
    "collect",
]
