"""The dispatch tick: the single-instance runner, the kill switch, and the job."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from bob_sase import dispatch_tick, tick
from bob_sase.config import parse_config
from bob_sase.errors import BobContractError
from bob_sase.intake import SaseDirectory
from bob_sase.lane import LaneResult
from bob_sase.ledger import (
    Ledger,
    LedgerSchemaError,
    ledger_path,
    only_run,
    writer_lock,
)
from bob_sase.tick import (
    CANCELS,
    CLAIM,
    DRAFT,
    GATES,
    HARVEST,
    INTAKE,
    JOB_NAME,
    REACTIONS,
    ROUTINE_NAME,
    TICK_COUNT_KEYS,
    TICK_RUN,
    TICK_SECONDS,
    UPDATES,
    Stage,
    TickContext,
    TickResult,
    default_directory,
    default_stages,
    run_tick,
)
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_vault import FakeVault, tagged
from fakes.sase_data import PROJECTS

ROOT = Path(__file__).resolve().parent.parent
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)


class Directory:
    def projects(self) -> list[Any]:
        from bob_sase.sase_client import SaseProject

        return [SaseProject.from_json(row, "p") for row in PROJECTS]

    def visibility(self, project: Any) -> Any:
        from bob_sase.visibility import StoreVisibility

        return StoreVisibility("o/r", "private", "gh")


def _config(enabled: bool = True, **dispatch: Any) -> Any:
    return parse_config(
        {
            "dispatch": {"enabled": enabled, "settle_seconds": 0, **dispatch},
        },
        source="test",
    )


def _tick(
    vault: FakeVault,
    config: Any,
    beads: FakeBeads | None = None,
    admission: Any | None = None,
    **kwargs: Any,
) -> TickResult:
    from bob_sase.sase_api import FakeAdmission

    kwargs.setdefault("gates", FakeGates())
    kwargs.setdefault("launcher", FakeLauncher())
    kwargs.setdefault("agents", FakeAgents())
    kwargs.setdefault("notifier", FakeNotifier())
    kwargs.setdefault("admission", admission or FakeAdmission())
    vault.synced_at = NOON
    return run_tick(
        config,
        bob=vault,
        directory=Directory(),
        beads=beads or FakeBeads(),
        clock=lambda: NOON,
        **kwargs,
    )


def test_cancels_and_edits_come_before_intake_and_the_stages_that_always_run() -> None:
    assert default_stages() == (
        CANCELS,
        UPDATES,
        INTAKE,
        DRAFT,
        CLAIM,
        GATES,
        REACTIONS,
        HARVEST,
    )
    assert [stage.intake for stage in default_stages()] == [
        False,
        False,
        True,
        True,
        True,
        False,
        False,
        False,
    ]


def test_intake_runs_while_enabled() -> None:
    vault = FakeVault()
    vault.add("bob.md", tagged("Old"))
    first = _tick(vault, _config())
    assert first.outcome == "ok"
    assert first.intake == "on"
    assert first.stages == (
        "cancels",
        "updates",
        "intake",
        "draft",
        "claim",
        "gates",
        "reactions",
        "harvest",
    )
    assert first.counts["baselined"] == 1
    vault.add("bob.md", tagged("New"))
    beads = FakeBeads()
    gates = FakeGates()
    _tick(vault, _config(), beads, gates=gates)
    second = _tick(vault, _config(), beads, gates=gates)
    assert second.counts["reserved"] == 1
    assert second.counts["drafted"] == 1
    assert second.counts["claimed"] == 1
    # The same tick stages its launch gate and moves the note to needs_you.
    assert second.counts["gated"] == 1
    assert second.counts["notes"] == 1
    assert second.job_status == "ok"
    assert [bead.id for bead in beads.all()] == ["bob-cli-1"]
    assert vault.claims.keys() == {"bob-cli-1"}
    assert gates.pending() == ["bob-launch-bob-cli-1"]
    assert vault.note("bob-cli-1") == ("needs_you", "launch")


def test_kill_switch_off_runs_no_intake_and_touches_no_vault() -> None:
    vault = FakeVault()
    vault.add("bob.md", tagged("Water"))
    beads = FakeBeads()
    result = _tick(vault, _config(enabled=False), beads)
    assert result.outcome == "no_op"
    assert result.reason == "intake_off"
    assert result.intake == "off"
    assert result.stages == ("cancels", "updates", "gates", "reactions", "harvest")
    assert vault.writes() == []
    # One read for the source report plus the gate/harvest reads.
    assert vault.calls and {call[0] for call in vault.calls} == {"list"}
    assert beads.calls == [] and beads.ops == []


def test_kill_switch_off_stops_draft_and_claim_of_reserved_requests() -> None:
    vault = FakeVault()
    _tick(vault, _config())
    vault.add("bob.md", tagged("Water"))
    _tick(vault, _config(), stages=(INTAKE,))
    reserved = _tick(vault, _config(), stages=(INTAKE,))
    assert reserved.counts["reserved"] == 1
    beads = FakeBeads()
    vault.calls.clear()
    result = _tick(vault, _config(enabled=False), beads)
    assert result.stages == ("cancels", "updates", "gates", "reactions", "harvest")
    assert beads.ops == []
    assert vault.writes() == []
    assert {call[0] for call in vault.calls} <= {"list", "requests"}


def test_a_trip_turns_intake_off_but_other_stages_still_run() -> None:
    with _ledger() as ledger:
        ledger.trip("duplicate launch")
    vault = FakeVault()
    vault.add("bob.md", tagged("Water"))
    result = _tick(vault, _config())
    assert result.intake == "tripped"
    assert result.stages == ("cancels", "updates", "gates", "reactions", "harvest")
    assert result.counts.get("notified", 0) == 1
    assert vault.writes() == []
    assert vault.calls and {call[0] for call in vault.calls} == {"list"}


class _ledger:
    """Open this host's ledger directly (no lock) for test setup."""

    def __enter__(self) -> Ledger:
        self.ledger = Ledger.connect(ledger_path(), synchronous="OFF")
        return self.ledger

    def __exit__(self, *exc: object) -> None:
        self.ledger.close()


@pytest.mark.parametrize("held", [only_run(TICK_RUN), writer_lock()])
def test_a_tick_that_cannot_run_alone_is_busy(
    held: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tick, "LOCK_WAIT_SECONDS", 0.0)
    vault = FakeVault()
    with held:
        result = _tick(vault, _config())
    assert result.outcome == "busy"
    assert result.reason == "busy"
    assert result.job_status == "no_op"
    assert vault.calls == []


def test_a_concurrent_tick_in_another_process_gets_busy(tmp_path: Path) -> None:
    code = (
        "import json, sys\n"
        "from bob_sase.config import parse_config\n"
        "from bob_sase.tick import run_tick\n"
        "print(json.dumps(run_tick(parse_config({}, source='t')).to_json()))\n"
    )
    with only_run(TICK_RUN):
        proc = subprocess.run(
            [sys.executable, "-c", code],
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        )
    assert json.loads(proc.stdout)["outcome"] == "busy"


def test_not_writer_makes_the_tick_refused_and_posts_nothing() -> None:
    vault = FakeVault()
    _tick(vault, _config())  # baseline
    vault.add("bob.md", tagged("Water"))
    _tick(vault, _config())  # first sighting
    vault.writer_ok = False
    result = _tick(vault, _config())
    assert result.outcome == "refused"
    assert result.reason == "not_writer"
    assert result.job_status == "no_op"
    assert result.errors == ()


def test_not_writer_skips_later_intake_stages_but_not_harvest() -> None:
    ran: list[str] = []

    def stage(name: str) -> Stage:
        def run(ctx: TickContext) -> Mapping[str, int]:
            ran.append(name)
            return {}

        return Stage(name, run, intake=name != "harvest")

    vault = FakeVault()
    _tick(vault, _config())
    vault.add("bob.md", tagged("Water"))
    _tick(vault, _config())
    vault.writer_ok = False
    stages = (INTAKE, stage("draft"), stage("harvest"))
    result = _tick(vault, _config(), stages=stages)
    assert result.outcome == "refused"
    assert ran == ["harvest"]


def test_a_failed_stage_is_reported_by_kind_and_the_next_stage_runs() -> None:
    def broken(ctx: TickContext) -> Mapping[str, int]:
        raise BobContractError("bob.md had secret text")

    def harvest(ctx: TickContext) -> Mapping[str, int]:
        return {"forgotten": 1}

    result = _tick(
        FakeVault(),
        _config(),
        stages=(Stage("intake", broken, True), Stage("harvest", harvest, False)),
    )
    assert result.outcome == "failed"
    assert result.reason == "stage_failed"
    assert result.errors == ("intake: BobContractError",)
    assert result.job_status == "check_error"
    assert "secret" not in json.dumps(result.to_json())


def test_a_quiet_tick_is_a_no_op() -> None:
    vault = FakeVault()
    _tick(vault, _config())
    result = _tick(vault, _config())
    assert result.outcome == "no_op"
    assert result.reason == "quiet"


def test_a_ledger_too_new_fails_the_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    def too_new(*args: Any, **kwargs: Any) -> Ledger:
        raise LedgerSchemaError("newer")

    monkeypatch.setattr(Ledger, "connect", too_new)
    result = _tick(FakeVault(), _config())
    assert result.outcome == "failed"
    assert result.errors == ("ledger: LedgerSchemaError",)


def test_summary_fields_are_counts_only() -> None:
    result = TickResult(outcome="ok", intake="on", counts={"reserved": 2, "claimed": 1})
    fields = result.summary_fields()
    assert fields["outcome"] == "ok"
    assert fields["reserved"] == 2
    assert fields["claimed"] == 1
    assert fields["drafted"] == 0
    assert fields["tagged"] == 0
    assert list(fields)[2 : 2 + len(TICK_COUNT_KEYS)] == list(TICK_COUNT_KEYS)
    assert len(set(TICK_COUNT_KEYS)) == len(TICK_COUNT_KEYS)
    assert fields["errors"] == 0
    assert TickResult(outcome="busy").summary_fields()["intake"] == "-"


def test_default_directory_reads_the_sase_cli_lazily(
    fake_sase: Any, fake_gh: Any
) -> None:
    from fakes.sase_data import REPOS

    fake_sase.respond(["project", "list", "--json"], json_data=PROJECTS)
    fake_sase.respond(["repo", "list", "--all", "--json"], json_data=REPOS)
    directory = default_directory()
    assert isinstance(directory, SaseDirectory)
    assert not fake_sase.log_path.exists() or fake_sase.log_path.read_text() == ""
    projects = directory.projects()
    assert projects
    directory.visibility(projects[0])
    lookup = directory._visibility
    assert lookup is not None
    assert callable(getattr(lookup, "for_store", None))
    store = directory.beads_store(projects[0])
    assert store.visibility in {"public", "private", "unknown"}


# --------------------------------------------------------------------------- #
# The job script
# --------------------------------------------------------------------------- #


def _context(tmp_path: Path, *, dry_run: bool = False) -> Path:
    result = tmp_path / "result.json"
    context = {
        "max_hook_runners": 1,
        "max_agent_runners": 1,
        "zombie_timeout_seconds": 60,
        "query": "",
        "lumberjack_name": ROUTINE_NAME,
        "state_dir": str(tmp_path / "state"),
        "all_patches_file": str(tmp_path / "all.json"),
        "filtered_patches_file": str(tmp_path / "filtered.json"),
        "dry_run": dry_run,
        "result_file": str(result),
    }
    path = tmp_path / "context.json"
    path.write_text(json.dumps(context), encoding="utf-8")
    return path


@pytest.mark.contract
def test_the_job_runs_one_tick_and_writes_a_counts_only_result(
    tmp_path: Path,
    use_config: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    use_config({"dispatch": {"enabled": False}})
    context = _context(tmp_path)
    assert dispatch_tick.main(["--context", str(context)]) == 0
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["status"] == "no_op"
    assert result["reason"] == "intake_off"
    assert result["counters"]["reserved"] == 0
    assert result["summary"].startswith(f"{JOB_NAME}: outcome=no_op intake=off")
    assert JOB_NAME in capsys.readouterr().out


@pytest.mark.contract
def test_a_dry_run_job_touches_nothing(tmp_path: Path, use_config: Any) -> None:
    use_config({"dispatch": {"enabled": True}})
    context = _context(tmp_path, dry_run=True)
    assert dispatch_tick.main(["--context", str(context)]) == 0
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["reason"] == "dry_run"
    assert not ledger_path().exists()


@pytest.mark.contract
def test_the_job_reports_stage_problems_by_kind(
    tmp_path: Path,
    use_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    use_config(None)
    failed = TickResult(outcome="failed", reason="stage_failed", errors=("x: E",))
    monkeypatch.setattr(tick, "run_tick", lambda config: failed)
    assert dispatch_tick.main(["--context", str(_context(tmp_path))]) == 0
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["status"] == "check_error"
    assert "stage problem x: E" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# The routine declaration
# --------------------------------------------------------------------------- #


def test_the_routine_ships_disabled_in_the_plugin_defaults() -> None:
    text = (ROOT / "src" / "bob_sase" / "default_config.yml").read_text()
    routine = yaml.safe_load(text)["axe"]["routines"][ROUTINE_NAME]
    assert routine["interval"] == 60
    job = routine["jobs"][JOB_NAME]
    assert job["enabled"] is False
    assert job["script"] == "bob-sase-dispatch-tick"
    for description in (routine["description"], job["description"]):
        summary, *rest = description.split("\n")
        assert 0 < len(summary) <= 100
        assert not rest or rest[0] == ""
        assert len(description) <= 2000


def test_the_console_script_is_declared_and_installed() -> None:
    import tomllib
    from importlib.metadata import entry_points

    with (ROOT / "pyproject.toml").open("rb") as handle:
        scripts = tomllib.load(handle)["project"]["scripts"]
    assert scripts == {
        "bob-sase-dispatch-tick": "bob_sase.dispatch_tick:main",
        "bob-sase-dispatch-lane": "bob_sase.dispatch_tick:lane_main",
    }
    installed = {
        ep.name: ep.load()
        for ep in entry_points(group="console_scripts")
        if ep.name in scripts
    }
    assert installed == {
        "bob-sase-dispatch-tick": dispatch_tick.main,
        "bob-sase-dispatch-lane": dispatch_tick.lane_main,
    }


@pytest.mark.contract
def test_installed_axe_accepts_the_routine(tmp_path: Path) -> None:
    # A fresh HOME keeps the developer's own ~/.config/sase/sase.yml out.
    code = (
        "import json\n"
        "from sase.axe.config import load_axe_config\n"
        "routine = load_axe_config().lumberjacks['bob_dispatch']\n"
        "jobs = [[j.name, j.script, j.enabled] for j in routine.chops]\n"
        "print(json.dumps({'interval': routine.interval, 'jobs': jobs}))\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "SASE_HOME": str(tmp_path / "sase-home"),
        },
    )
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {
        "interval": 60,
        "jobs": [["dispatch_tick", "bob-sase-dispatch-tick", False]],
    }


@pytest.mark.parametrize("authority", ["gate", "approved"])
def test_full_tick_ignores_interrupted_attaches(authority: str) -> None:
    from bob_sase.launch_gate import LaunchDesk
    from bob_sase.ledger import LedgerState as S
    from bob_sase.sase_api import FakeAdmission
    from bob_sase.scan import Destination

    vault, beads = FakeVault(), FakeBeads()
    gates, launcher = FakeGates(), FakeLauncher()
    admission = FakeAdmission(enabled=authority == "approved")
    _tick(vault, _config())  # Empty first-enable baseline.
    with _ledger() as ledger:
        ledger.set_meta("launch_authority", authority)
        for state in (S.RESERVED, S.DRAFTED, S.CLAIMED, S.HELD, S.LAUNCHING):
            task = tagged(f"Edited {state}", block_id=state.value)
            vault.add("bob.md", task)
            req = ledger.reserve_attached(
                anchor=vault.locator("bob.md", task),
                block_id=state.value,
                residence="bob.md",
                intent_digest="old-intent",
                destination=Destination("gh_bobs-org__bob-cli", "bob-cli"),
                visibility="private",
                worker_agent=f"agent-{state}",
                worker_run="20261215170000",
                claim_source="skill",
            ).request
            if state is S.RESERVED:
                continue
            ledger.transition(
                req.request_id,
                expect=S.RESERVED,
                to=S.DRAFTED,
                bead_id=f"bob-{state}",
                enforced=True,
            )
            if state is S.DRAFTED:
                continue
            claimed = ledger.transition(req.request_id, expect=S.DRAFTED, to=S.CLAIMED)
            assert not LaunchDesk._grant_eligible(claimed)
            # Even a stale hold or launch approval cannot authorize a second worker.
            if state is S.HELD:
                ledger.transition(
                    req.request_id, expect=S.CLAIMED, to=S.HELD, reason="paused"
                )
            if state is S.LAUNCHING:
                ledger.transition(
                    req.request_id,
                    expect=S.CLAIMED,
                    to=S.GATED,
                    gate_request_id="stale",
                )
                ledger.transition(req.request_id, expect=S.GATED, to=S.LAUNCHING)
        initial = ledger.requests()
    vault.calls.clear()
    for expected in ("no_op", "ok"):  # Settle each line on its second sighting.
        result = _tick(
            vault, _config(), beads, admission, gates=gates, launcher=launcher
        )
        assert result.outcome == expected
        assert result.counts.get("deferred", 0) == 0
    with _ledger() as ledger:
        assert ledger.requests() == initial
        assert ledger.budget_used(NOON.date()) == 0
    assert not beads.calls and not beads.ops
    assert not gates.creates and not launcher.submits and not admission.grants
    assert vault.writes() == []


# --------------------------------------------------------------------------- #
# The time limit
# --------------------------------------------------------------------------- #


def _job_timeout() -> int:
    text = (ROOT / "src" / "bob_sase" / "default_config.yml").read_text()
    timeout = yaml.safe_load(text)["axe"]["routines"][ROUTINE_NAME]["job_timeout"]
    assert timeout.endswith("m")
    return int(timeout[:-1]) * 60


def test_a_tick_stops_before_it_says_where_it_is_and_that_before_the_kill() -> None:
    assert TICK_SECONDS < dispatch_tick.STACK_SECONDS < _job_timeout()


def test_no_stage_begins_after_the_time_is_up() -> None:
    now = [0.0]
    ran: list[str] = []

    def stage(name: str, seconds: float) -> Stage:
        def run(ctx: TickContext) -> Mapping[str, int]:
            ran.append(name)
            now[0] += seconds
            return {}

        return Stage(name, run, intake=False)

    stages = (stage("a", TICK_SECONDS - 1), stage("b", 1), stage("c", 0), stage("d", 0))
    result = _tick(FakeVault(), _config(), stages=stages, monotonic=lambda: now[0])
    assert ran == ["a", "b"] and result.stages == ("a", "b")
    assert result.counts["deferred"] == 1 and result.errors == ()


def test_the_wait_for_the_ledger_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    real = tick.open_ledger

    def slow(*args: Any, **kwargs: Any) -> Any:
        now[0] += TICK_SECONDS
        return real(*args, **kwargs)

    monkeypatch.setattr(tick, "open_ledger", slow)
    result = _tick(FakeVault(), _config(), monotonic=lambda: now[0])
    assert result.stages == () and result.counts["deferred"] == 1


class Timer:
    """Stands in for :mod:`faulthandler`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.error: Exception | None = None
        monkeypatch.setattr(dispatch_tick, "faulthandler", self)

    def dump_traceback_later(self, seconds: float, *, file: Any) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(("arm", seconds, file))

    def cancel_dump_traceback_later(self) -> None:
        self.calls.append(("cancel",))


@pytest.fixture
def timer(monkeypatch: pytest.MonkeyPatch, use_config: Any) -> Timer:
    use_config(None)
    done = TickResult(outcome="no_op", reason="quiet")
    monkeypatch.setattr(tick, "run_tick", lambda config: done)
    return Timer(monkeypatch)


def _job(tmp_path: Path, run: Any = dispatch_tick.main, **context: bool) -> int:
    return int(run(["--context", str(_context(tmp_path, **context))]))


@pytest.mark.contract
def test_a_slow_tick_says_where_it_is(tmp_path: Path, timer: Timer) -> None:
    assert _job(tmp_path) == 0
    armed = ("arm", dispatch_tick.STACK_SECONDS, sys.__stderr__)
    assert timer.calls == [armed, ("cancel",)]


@pytest.mark.contract
def test_a_tick_that_raises_leaves_no_timer(
    tmp_path: Path, timer: Timer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(config: Any) -> TickResult:
        raise RuntimeError("injected")

    monkeypatch.setattr(tick, "run_tick", broken)
    with pytest.raises(RuntimeError):
        _job(tmp_path)
    assert [call[0] for call in timer.calls] == ["arm", "cancel"]


@pytest.mark.contract
@pytest.mark.parametrize("error", [OSError, ValueError, AttributeError, RuntimeError])
def test_a_tick_without_a_usable_stderr_just_runs(
    tmp_path: Path, timer: Timer, error: type[Exception]
) -> None:
    timer.error = error("no stderr")
    assert _job(tmp_path) == 0 and timer.calls == []


@pytest.mark.contract
def test_no_stderr_at_all_arms_nothing(
    tmp_path: Path, timer: Timer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "__stderr__", None)
    assert _job(tmp_path) == 0 and timer.calls == []


@pytest.mark.contract
def test_a_dry_run_and_the_lane_arm_nothing(
    tmp_path: Path, timer: Timer, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = LaneResult(outcome="no_op", reason="quiet")
    monkeypatch.setattr("bob_sase.lane.run_lane", lambda config: done)
    assert _job(tmp_path, dry_run=True) == 0
    assert _job(tmp_path, dispatch_tick.lane_main) == 0
    assert timer.calls == []
