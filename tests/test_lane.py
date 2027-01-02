"""The short lane: how fast a tag starts, what never starts, and what stays the tick's.

Time here is one fake clock. A sleep moves it on, and the vault syncs every 15 seconds,
as it does on the server. Each sync takes one.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from bob_sase import dispatch_tick, lane, sase_api
from bob_sase.harvest import Harvest, dispatch_status
from bob_sase.lane import (
    FOLLOW_SECONDS,
    LANE_JOB_NAME,
    LANE_ROUTINE_NAME,
    LANE_RUN,
    LANE_STAGES,
    LOOK_SECONDS,
    TRIES,
    LaneResult,
    run_lane,
)
from bob_sase.ledger import (
    Ledger,
    LedgerBusyError,
    LedgerState,
    Request,
    only_run,
    writer_lock,
)
from bob_sase.models import RequestsReport, VaultSync
from bob_sase.sase_api import BeadRecord, RunReads
from bob_sase.task_types import BOB_TASK_FIELD
from bob_sase.tick import HARVEST, REACTIONS, Clients, TickResult, default_stages
from fakes.fake_vault import FakeVault, Task, tagged, waits_on
from fakes.tick_world import BEAD, BOB_CLI, NOON, World

S = LedgerState
ROOT = Path(__file__).resolve().parent.parent
SYNC_EVERY = 15


class LaneVault(FakeVault):
    """A vault that a job syncs every 15 seconds, for one second."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        super().__init__()
        self.clock = clock
        #: Seconds after NOON -> what the sync at or after that time brings in.
        self.coming: dict[float, Callable[[], None]] = {}
        self.syncs = True

    def vault_sync(self) -> VaultSync:
        self.sync()
        return super().vault_sync()

    def requests(self) -> RequestsReport:
        self.sync()
        return super().requests()

    def sync(self) -> None:
        """Every sync that has finished by now."""
        while self.syncs:
            last = self.synced_at or NOON - timedelta(seconds=SYNC_EVERY)
            began_at = last + timedelta(seconds=SYNC_EVERY)
            if began_at + timedelta(seconds=1) > self.clock():
                return
            self.synced_at = began_at
            for seconds, change in sorted(self.coming.items()):
                if NOON + timedelta(seconds=seconds) <= began_at:
                    del self.coming[seconds]
                    change()
                    self.news_at = began_at


class LaneWorld(World):
    """The world of whole ticks, with the lane beside them and approved launches."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.vault = LaneVault(self.clock)
        self.block["dispatch"] = {"enabled": True}
        self.admission.enabled = True
        #: Run at the start of every sleep, for what happens in between.
        self.on_sleep: Callable[[], None] = lambda: None
        self.sleeps = 0
        self.passed: list[TickResult] = []

    @property
    def seconds(self) -> float:
        return (self.now - NOON).total_seconds()

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.on_sleep()
        self.now += timedelta(seconds=seconds)

    def lane(self, **options: Any) -> LaneResult:
        clients = Clients(
            bob=self.vault,
            directory=self.directory,
            beads=self.beads,
            gates=self.gates,
            launcher=self.launcher,
            agents=self.agents,
            notifier=self.notifier,
            host_completion=self.host_completion,
            research_clan=self.research_clan,
            admission=self.admission,
            image_uploader=self.uploads,
            cancels=self.sase,
        )
        result = run_lane(
            self.config,
            clients=clients,
            clock=self.clock,
            sleep=self.sleep,
            monotonic=lambda: self.seconds,
            **options,
        )
        assert result.errors == ()
        return result

    def tick(self, **options: Any) -> TickResult:
        return super().tick(**({"synced": False} | options))

    def approved(self) -> None:
        """A machine that has read its vault once and launches by itself."""
        self.tick()
        ledger = self.ledger()
        try:
            ledger._set_launch_authority("approved")
        finally:
            ledger.close()

    def gated_by_hand(self) -> None:
        """A task whose launch waits for an answer."""
        ledger = self.ledger()
        try:
            ledger.set_meta("launch_authority", "gate")
        finally:
            ledger.close()
        self.admission.enabled = False
        self.tag()
        self.lane()
        assert self.request.state is S.GATED

    def tag(self, title: str = "Water the plants", **changes: Any) -> Task:
        task = tagged(title, **changes)
        self.vault.add("bob.md", task)
        return task


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setattr(sase_api, "task_updates_available", lambda: True)


@pytest.fixture
def world(tmp_path: Path) -> LaneWorld:
    world = LaneWorld(tmp_path)
    world.approved()
    return world


# --------------------------------------------------------------------------- #
# A tag
# --------------------------------------------------------------------------- #


def test_a_tag_is_granted_after_the_next_sync(world: LaneWorld) -> None:
    world.tag()
    came = world.now
    result = world.lane()
    assert (result.outcome, result.passes) == ("ok", 2)
    assert result.counts["reserved"] == result.counts["granted"] == 1
    assert world.request.state is S.CLAIMED
    assert world.request.grant_state == "granted"
    # The next sync is done in 16 seconds, and one look later the lane knows.
    assert world.now - came <= timedelta(seconds=SYNC_EVERY + 1 + LOOK_SECONDS)


def test_the_lane_never_harvests(world: LaneWorld) -> None:
    assert HARVEST not in LANE_STAGES and REACTIONS not in LANE_STAGES
    assert set(LANE_STAGES) < set(default_stages())
    world.tag()
    result = world.lane()
    assert "harvest" not in result.stages


def test_every_pass_takes_the_last_scans_word_for_runs_without_a_link(
    world: LaneWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[Any] = []

    def run_pass(*args: Any, **options: Any) -> TickResult:
        told.append((options["trust_unlinked"], options.get("deadline")))
        return real(*args, **options)

    real = lane.run_pass
    monkeypatch.setattr(lane, "run_pass", run_pass)
    world.tag()
    world.lane()
    assert told == [(True, None)] * 2


def test_every_pass_reports_that_this_machine_takes_launches(world: LaneWorld) -> None:
    """Without that report, SASE holds a grant as ``source unknown``."""
    world.admission.calls.clear()
    world.tag()
    assert world.lane().passes == 2
    calls = [call for call in world.admission.calls if call[0] in ("report", "grant")]
    assert [call[0] for call in calls] == ["report", "report", "grant"]
    assert calls[0][1] == "on"


def test_a_tag_removed_within_ten_seconds_starts_nothing(world: LaneWorld) -> None:
    task = world.tag()
    left = world.now + timedelta(seconds=9)

    def untag() -> None:
        if world.now + timedelta(seconds=LOOK_SECONDS) >= left:
            task.mode = None

    world.on_sleep = untag
    world.lane()
    world.tick()
    world.tick()
    assert world.requests == [] and world.beads.all() == []


def test_a_sync_that_briefly_brings_back_an_old_version_starts_nothing(
    world: LaneWorld,
) -> None:
    """The tag is gone elsewhere. One sync brings it back, the next corrects that."""
    task = world.tag()
    task.mode = None
    world.tick()
    at = world.seconds
    world.vault.coming = {
        at + 1: lambda: setattr(task, "mode", "agent"),
        at + 16: lambda: setattr(task, "mode", None),
    }
    world.now += timedelta(seconds=SYNC_EVERY + 1)
    result = world.lane()
    assert result.counts["tagged"] == 1  # it was there for one reading
    assert task.mode is None
    world.tick()
    world.tick()
    assert world.requests == [] and world.beads.all() == []


def test_a_tag_waits_a_minute_while_bob_cannot_say_when_it_synced(
    world: LaneWorld,
) -> None:
    world.vault.syncs, world.vault.synced_at = False, None
    world.tag()
    came = world.now
    result = world.lane()
    assert (result.passes, world.sleeps) == (1, 0)  # it cannot count in time
    world.now += timedelta(seconds=30)
    assert world.lane().counts["reserved"] == 1
    assert world.now - came >= timedelta(seconds=60)


def test_a_second_tag_during_the_lane_is_taken_by_the_same_run(
    world: LaneWorld,
) -> None:
    world.now += timedelta(seconds=5)
    world.tag()
    world.vault.coming = {world.seconds + 1: lambda: world.tag("Feed the cat") and None}
    result = world.lane()
    assert result.counts["reserved"] == 2
    assert [row.state for row in world.requests] == [S.CLAIMED] * 2


def test_nothing_new_is_one_pass_and_no_wait(world: LaneWorld) -> None:
    result = world.lane()
    assert (result.outcome, result.passes, world.sleeps) == ("no_op", 1, 0)


def test_a_vault_that_does_not_sync_ends_the_lane_in_time(world: LaneWorld) -> None:
    world.vault.syncs = False
    world.tag()
    started = world.now
    result = world.lane()
    assert result.passes == 1 and world.requests == []
    assert world.now - started <= timedelta(seconds=FOLLOW_SECONDS)
    # The tick takes the tag once the vault syncs again.
    world.vault.syncs = True
    assert world.tick().counts["reserved"] == 1


def test_a_pass_that_cannot_decide_is_tried_a_few_times(world: LaneWorld) -> None:
    """bob keeps refusing the anchor, as when a sync changes the note right then."""
    world.tag()
    refuse = {"anchor": "note_changed"}
    world.on_sleep = lambda: world.vault.fail_next.update(refuse)
    result = world.lane()
    assert result.passes <= 2 + TRIES
    assert world.now - NOON <= timedelta(seconds=60 + FOLLOW_SECONDS)
    world.vault.fail_next.clear()
    assert world.tick().counts["reserved"] == 1


# --------------------------------------------------------------------------- #
# A tag that waits for another task
# --------------------------------------------------------------------------- #


@pytest.fixture
def waiting(world: LaneWorld) -> Task:
    """A tag that the lane found waiting."""
    world.vault.wait_labels = ("starts after",)
    task = world.tag(waits_for=[waits_on("waiting", "agent_active")])
    assert world.lane().counts["waiting"] == 1
    assert world.requests == []
    return task


def test_the_lane_does_not_stay_for_a_waiting_tag(
    world: LaneWorld, waiting: Task
) -> None:
    sleeps = world.sleeps
    result = world.lane()
    assert (result.outcome, result.passes, world.sleeps) == ("no_op", 1, sleeps)
    assert waiting.row is None
    status = dispatch_status(world.config)
    assert status.waits == {"waiting": 1}


def test_the_lane_takes_a_new_tag_beside_a_waiting_one(
    world: LaneWorld, waiting: Task
) -> None:
    world.tag("Feed the cat")
    result = world.lane()
    assert (result.outcome, result.counts["reserved"]) == ("ok", 1)
    assert world.request.anchor != f"bob.md#^{waiting.block_id}"


def test_checking_the_other_task_off_starts_this_one_in_the_first_pass(
    world: LaneWorld, waiting: Task
) -> None:
    """The change wakes the lane, and nothing about this tag has to settle."""
    waiting.waits_for = [waits_on("finished", "done_by_hand")]
    asked = world.now
    result = world.lane()
    assert result.counts["reserved"] == result.counts["granted"] == 1
    assert (result.passes, world.now) == (1, asked)
    assert world.request.grant_state == "granted"


def test_a_tick_starts_the_task_once_the_other_agent_has_landed(
    world: LaneWorld, waiting: Task
) -> None:
    world.now += timedelta(hours=2)
    waiting.waits_for = [waits_on("finished", "landed")]
    assert world.tick().counts["granted"] == 1
    start = world.request
    # Two hours of waiting are not a slow start.
    assert start.tag_arrived_at == start.created_at == world.now
    world.lane()
    world.tick()
    assert len(world.requests) == 1 and len(world.admission.grants) == 1


# --------------------------------------------------------------------------- #
# Beside the tick
# --------------------------------------------------------------------------- #


def test_the_lane_and_the_tick_take_one_tag_once(world: LaneWorld) -> None:
    """A whole tick runs in every pause of the lane."""
    world.tag()
    world.on_sleep = lambda: world.tick() and None
    world.lane()
    world.on_sleep = lambda: None
    world.tick()
    world.lane()
    assert [row.generation for row in world.requests] == [1]
    assert [bead.id for bead in world.beads.all()] == [BEAD]
    assert len(world.admission.grants) == 1


def test_two_jobs_at_the_same_moment_take_each_tag_once(world: LaneWorld) -> None:
    """The same with two threads that fight for the real lock."""
    titles = ("One", "Two", "Three", "Four")
    failed: list[BaseException] = []
    start = threading.Barrier(2)

    def job(run: Callable[[], object], times: int) -> None:
        try:
            start.wait(timeout=10)
            for _ in range(times):
                run()
        except BaseException as exc:
            failed.append(exc)

    for title in titles:
        world.tag(title)
    threads = [
        threading.Thread(target=job, args=(world.lane, 4)),
        threading.Thread(target=job, args=(world.tick, 4)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert failed == [] and not any(thread.is_alive() for thread in threads)
    world.tick()
    requests = world.requests
    assert [row.generation for row in requests] == [1] * len(titles)
    assert len({row.anchor for row in requests}) == len(titles)
    assert len(world.beads.all()) == len(world.admission.grants) == len(titles)


def test_harvest_keeps_the_lock_for_one_agent_at_a_time(
    world: LaneWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three agents are at work. A tag that comes after the first one is not kept."""
    for title in ("One", "Two", "Three"):
        world.tag(title)
    world.lane()
    assert len(world.requests) == 3
    order: list[str] = []
    harvest_one, lend = Harvest._harvest_one, Ledger.lent

    def one(harvest: Harvest, request: Request) -> None:
        order.append("agent")
        with pytest.raises(LedgerBusyError), writer_lock():
            pass  # pragma: no cover - harvest has it
        harvest_one(harvest, request)

    @contextmanager
    def lent(ledger: Ledger, wait_seconds: float) -> Iterator[set[str]]:
        with lend(ledger, wait_seconds) as changed:
            if order == ["agent"]:
                world.tag("Four")
                result = world.lane()
                assert result.outcome == "ok" and result.counts["granted"] == 1
                order.append("lane")
            yield changed

    monkeypatch.setattr(Harvest, "_harvest_one", one)
    monkeypatch.setattr(Ledger, "lent", lent)
    world.tick(stages=(HARVEST,))
    assert order == ["agent", "lane", "agent", "agent"]
    assert len(world.requests) == 4


def test_harvest_reads_again_what_the_lane_changed(
    world: LaneWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its first read of the beads is older than the bead that the lane drafts."""
    world.tag()
    world.lane()
    forgotten: list[tuple[str, str]] = []
    lend = Ledger.lent

    @contextmanager
    def lent(ledger: Ledger, wait_seconds: float) -> Iterator[set[str]]:
        with lend(ledger, wait_seconds) as changed:
            if not forgotten:
                world.cancel_task()
                world.lane()
                forgotten.append(("lane", "ran"))
            yield changed

    monkeypatch.setattr(Ledger, "lent", lent)
    for kind in ("beads", "agent"):
        name = f"forget_{kind}"
        real = getattr(RunReads, name)

        def forget(self: RunReads, key: str, kind: str = kind, real: Any = real) -> Any:
            forgotten.append((kind, key))
            return real(self, key)

        monkeypatch.setattr(RunReads, name, forget)
    world.tick(stages=(HARVEST,))
    assert ("beads", BOB_CLI) in forgotten and ("agent", BEAD) in forgotten


def test_a_tag_that_starts_while_harvest_reads_the_beads_keeps_its_grant(
    world: LaneWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harvest read the project's beads just before the lane drafted another one."""
    runs: list[Any] = []

    def for_run(reads: RunReads) -> Any:
        """The beads as harvest has them: read once, and again where it forgot them."""
        if runs:
            return world.beads  # This one is for the lane.
        run, held = copy.copy(world.beads), dict[str, dict[str, BeadRecord]]()
        forget = reads.forget_beads

        def bead(project: str, bead_id: str) -> BeadRecord | None:
            if project not in held:
                stored = world.beads.stores.get(project, [])
                held[project] = {row.id: row.record() for row in stored}
            return held[project].get(bead_id)

        def forget_beads(project: str) -> None:
            held.pop(project, None)
            forget(project)

        monkeypatch.setattr(run, "bead", bead, raising=False)
        monkeypatch.setattr(reads, "forget_beads", forget_beads)
        runs.append(run)
        return run

    lend = Ledger.lent

    @contextmanager
    def lent(ledger: Ledger, wait_seconds: float) -> Iterator[set[str]]:
        with lend(ledger, wait_seconds) as changed:
            if world.requests == []:
                assert runs[0].bead(BOB_CLI, BEAD) is None
                world.tag()
                assert world.lane().counts["granted"] == 1
            yield changed

    monkeypatch.setattr(world.beads, "for_run", for_run, raising=False)
    monkeypatch.setattr(Ledger, "lent", lent)
    world.tick(stages=(HARVEST,))
    world.lane()
    world.tick()
    request = world.request
    assert (request.state, request.reason) == (S.CLAIMED, None)
    assert (request.grant_state, request.gate_only) == ("granted", False)
    assert world.gates.pending() == [] and world.note == ("queued", "")


def test_harvest_stops_when_the_lock_does_not_come_back(
    world: LaneWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.tag()
    world.lane()
    monkeypatch.setattr("bob_sase.harvest.LOCK_BACK_SECONDS", 0.0)
    lend = Ledger.lent
    other = writer_lock()

    @contextmanager
    def lent(ledger: Ledger, wait_seconds: float) -> Iterator[set[str]]:
        with lend(ledger, wait_seconds) as changed:
            other.__enter__()
            yield changed

    # A context of its own: undoing the shared one would lead out of the sandbox.
    with monkeypatch.context() as patch:
        patch.setattr(Ledger, "lent", lent)
        try:
            result = world.tick()
        finally:
            other.__exit__(None, None, None)
    assert result.counts["deferred"] == 1 and result.errors == ()
    assert world.tick().counts.get("deferred", 0) == 0


@pytest.mark.parametrize("held", [only_run(LANE_RUN), writer_lock()])
def test_a_lane_that_cannot_run_alone_is_busy(
    world: LaneWorld, held: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lane, "FOLLOW_SECONDS", 0.0)
    monkeypatch.setattr(lane, "LOOK_SECONDS", 0.0)
    world.tag()
    with held:
        result = world.lane()
    assert (result.outcome, result.reason, result.job_status) == (
        "busy",
        "busy",
        "no_op",
    )
    assert world.requests == []


def test_a_trip_and_the_kill_switch_stop_the_lane_as_they_stop_the_tick(
    world: LaneWorld,
) -> None:
    world.tag()
    ledger = world.ledger()
    ledger.trip("duplicate launch")
    ledger.close()
    result = world.lane()
    assert (result.intake, result.passes) == ("tripped", 1)
    ledger = world.ledger()
    ledger.clear_trip()
    ledger.close()
    world.block["dispatch"]["enabled"] = False
    result = world.lane()
    assert (result.intake, result.passes) == ("off", 1)
    assert world.requests == []


def test_the_lane_leaves_the_last_tick_as_it_was(world: LaneWorld) -> None:
    before = dispatch_status(world.config).last_tick
    world.tag()
    world.lane()
    status = dispatch_status(world.config)
    assert status.last_tick == before
    assert status.last_lane is not None
    assert "harvest" not in status.last_lane["stages"]  # type: ignore[operator]
    assert status.to_json()["last_lane"] == status.last_lane


# --------------------------------------------------------------------------- #
# Edits and cancels
# --------------------------------------------------------------------------- #


def test_an_edit_that_settles_soon_goes_out_with_the_lane(world: LaneWorld) -> None:
    world.block["live_updates"] = {"enabled": True}
    world.tag()
    world.lane()
    world.run_agent()
    for _ in range(3):
        world.tick()
    assert world.request.state is S.LAUNCHED
    task = world.task
    task.title, task.edits = "Water the ferns", 1
    world.vault.news_at = world.now
    first = world.lane()
    # It has to settle for a minute, which is longer than the lane stays.
    assert (first.passes, first.counts.get("task_updates", 0)) == (1, 0)
    world.now += timedelta(seconds=30)
    second = world.lane()
    assert (second.passes, second.counts["task_updates"]) == (2, 1)
    assert "ferns" in world.bead.fields[BOB_TASK_FIELD]


def test_a_canceled_task_loses_its_bead_within_the_lane(world: LaneWorld) -> None:
    world.gated_by_hand()
    world.cancel_task()
    assert world.lane().passes == 1
    world.now += timedelta(seconds=30)
    result = world.lane()
    assert result.passes == 2
    world.assert_dropped()


def test_news_while_the_lane_waits_brings_a_pass_at_once(world: LaneWorld) -> None:
    """The marker moves during a run, which axe would tell only the next run."""
    world.block["dispatch"]["settle_seconds"] = 20
    world.now += timedelta(seconds=5)
    world.tag()
    at = world.seconds
    world.vault.coming = {at + 1: lambda: world.tag("Feed the cat") and None}
    passes: list[float] = []
    run_pass = lane.run_pass

    def noted(*args: Any, **options: Any) -> TickResult:
        passes.append(world.seconds - at)
        return run_pass(*args, **options)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lane, "run_pass", noted)
        world.lane()
    # The sync that begins after 10 seconds brings the news, long before the first tag
    # has lasted for 20.
    assert passes[:2] == [0, 12]


# --------------------------------------------------------------------------- #
# The sum of the passes, and the job
# --------------------------------------------------------------------------- #


def test_the_result_of_a_run_adds_up_its_passes() -> None:
    quiet = TickResult(
        "no_op", "on", {"tagged": 1}, "quiet", ("intake",), stage_ms={"intake": 5}
    )
    good = TickResult(
        "ok",
        "on",
        {"tagged": 1, "reserved": 1},
        stages=("intake", "draft"),
        stage_ms={"intake": 7, "draft": 9},
        reads={"stores_opened": 1},
    )
    failed = TickResult("failed", "on", {}, "stage_failed", errors=("draft: E",))
    result = LaneResult.of([quiet, good])
    assert (result.outcome, result.reason, result.passes) == ("ok", None, 2)
    assert result.counts == {"tagged": 2, "reserved": 1}
    assert result.stages == ("intake", "draft")
    assert result.stage_ms == {"intake": 12, "draft": 9}
    assert result.summary_fields()["passes"] == 2
    worst = LaneResult.of([good, failed, quiet])
    assert (worst.outcome, worst.errors) == ("failed", ("draft: E",))
    assert LaneResult.of([quiet]).outcome == "no_op"


def test_the_lane_routine_ships_disabled_and_waits_for_bobs_marker() -> None:
    text = (ROOT / "src" / "bob_sase" / "default_config.yml").read_text()
    routine = yaml.safe_load(text)["axe"]["routines"][LANE_ROUTINE_NAME]
    assert routine["interval"] <= 5
    job = routine["jobs"][LANE_JOB_NAME]
    assert job["enabled"] is False
    assert job["script"] == "bob-sase-dispatch-lane"
    assert job["trigger"]["provider"] == "fs"
    assert job["trigger"]["paths"] == [
        {"path": "~/.local/state/bob-cli/agent-tasks-changed"}
    ]
    for description in (routine["description"], job["description"]):
        summary, *rest = description.splitlines()
        assert 0 < len(summary) <= 100
        assert rest[0] == ""


@pytest.mark.contract
def test_installed_axe_accepts_the_lane(tmp_path: Path) -> None:
    code = (
        "import json\n"
        "from sase.axe.config import load_axe_config\n"
        f"routine = load_axe_config().lumberjacks['{LANE_ROUTINE_NAME}']\n"
        "jobs = [[j.name, j.script, j.enabled] for j in routine.chops]\n"
        "print(json.dumps([routine.interval, jobs]))\n"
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
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [
        2,
        [[LANE_JOB_NAME, "bob-sase-dispatch-lane", False]],
    ]


@pytest.mark.contract
@pytest.mark.parametrize("dry_run", [False, True])
def test_the_lane_job_reports_counts_only(
    tmp_path: Path, use_config: Any, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    use_config({"dispatch": {"enabled": True}})
    ran = LaneResult("ok", "on", {"reserved": 1}, passes=2)
    runs: list[Any] = []
    monkeypatch.setattr(lane, "run_lane", lambda config: runs.append(config) or ran)
    context = tmp_path / "context.json"
    result = tmp_path / "result.json"
    context.write_text(
        json.dumps(
            {
                "max_hook_runners": 1,
                "max_agent_runners": 1,
                "zombie_timeout_seconds": 60,
                "query": "",
                "lumberjack_name": LANE_ROUTINE_NAME,
                "state_dir": str(tmp_path / "state"),
                "all_patches_file": str(tmp_path / "all.json"),
                "filtered_patches_file": str(tmp_path / "filtered.json"),
                "dry_run": dry_run,
                "result_file": str(result),
            }
        )
    )
    assert dispatch_tick.lane_main(["--context", str(context)]) == 0
    written = json.loads(result.read_text())
    if dry_run:
        assert (runs, written["reason"]) == ([], "dry_run")
    else:
        assert written["counters"]["reserved"] == 1
        assert written["counters"]["passes"] == 2
        assert written["summary"].startswith(f"{LANE_JOB_NAME}: outcome=ok intake=on")


def test_a_new_recipe_settles_again_in_the_lane(
    world: LaneWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fakes.fake_vault import present_block

    task = world.tag()
    real = world.beads.draft

    def edit_after_create(*args: Any) -> Any:
        result = real(*args)
        if result.created:
            monkeypatch.setattr(world.beads, "draft", real)
            task.edits += 1
            task.sase_block = present_block("%model:opus")
        return result

    monkeypatch.setattr(world.beads, "draft", edit_after_create)
    result = world.lane()
    assert result.counts["withdrawn"] == result.counts["granted"] == 1
    old, new = world.requests
    assert old.never_claimed and old.bead_settled == "closed"
    assert new.generation == 2 and new.grant_state == "granted"
    assert (
        new.bead_id
        and world.beads.get(new.bead_id).fields["sase_block"] == "%model:opus"
    )
    assert world.tick().counts.get("granted", 0) == 0
    assert len(world.admission.grants) == 1
