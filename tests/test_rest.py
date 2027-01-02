"""A tick with nothing to do looks and stops (:mod:`bob_sase.rest`)."""

from __future__ import annotations

import io
import json
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase import rest, sase_api, tick
from bob_sase.commands import _print_dispatch_status
from bob_sase.harvest import LAST_LANE_KEY, Harvest, dispatch_status
from bob_sase.intake import READ_AT_KEY
from bob_sase.lane import LANE_STAGES
from bob_sase.late_links import LATE_CHECK_KEY
from bob_sase.ledger import (
    LAUNCH_ROLLBACK_KEY,
    Ledger,
    LedgerState,
    ledger_path,
    open_ledger,
    writer_lock,
)
from bob_sase.ledger.rows import iso
from bob_sase.live_updates import UpdateDesk
from bob_sase.models import AgentList, RequestsReport
from bob_sase.rest import REST_KEY, load_rest
from bob_sase.sase_api import INDEX_READS, STORES_OPENED, HostCompletionRecord
from bob_sase.tick import Clients, TickResult, run_pass
from fakes.fake_vault import FakeVault, present_block, tagged, waits_on
from fakes.tick_world import BEAD, BOB_CLI, NOON, World
from test_harvest import _enforced, _stopped_dispatch
from test_run_reads import Sase
from test_run_reads import sase as sase
from test_takeover import _fail, _start

S = LedgerState
OTHER = {
    "stem": "far-1",
    "state": "running",
    "origin": "dispatch",
    "host": "apollo",
    "request": "elsewhere",
    "path": "agents/2026/far-1.md",
}


class FiledVault(FakeVault):
    """The vault, with a file for each of its notes."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.warnings: tuple[str, ...] = ()
        self.request_warnings: tuple[str, ...] = ()

    def list_agents(self) -> AgentList:
        listed = super().list_agents()
        notes = tuple(
            replace(note, path=note.path or f"agents/2026/{note.stem}.md")
            for note in listed.agents
        )
        return replace(listed, agents=notes, warnings=self.warnings)

    def requests(self) -> RequestsReport:
        return replace(super().requests(), warnings=self.request_warnings)

    def save(self) -> None:
        """Write each note that reads differently now."""
        for path, tasks in self.notes.items():
            self.write(path, repr([asdict(task) for task in tasks]))
        for stem, claim in self.claims.items():
            if f"agents/2026/{stem}.md" not in self.notes:
                self.write(f"agents/2026/{stem}.md", repr(claim))

    def write(self, path: str, text: str) -> None:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        if not file.is_file() or file.read_text() != text:
            file.write_text(text)


class RestWorld(World):
    may_rest = True

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.vault: FiledVault = FiledVault(Path(os.environ["BOB_DIR"]))

    def tick(self, **options: Any) -> TickResult:
        self.vault.save()
        self.vault.calls.clear()
        self.beads.calls.clear()
        return super().tick(**options)

    def idle(self) -> None:
        """A machine that rests since its last tick but one."""
        self.vault.add("bob.md", tagged("An old idea", mode=None))
        self.tick()
        assert self.mark is not None
        assert self.tick().reason == "rest"

    @property
    def mark(self) -> rest.RestMark | None:
        return self.read(load_rest)

    def read[T](self, ask: Callable[[Ledger], T]) -> T:
        ledger = self.ledger()
        try:
            return ask(ledger)
        finally:
            ledger.close()

    def meta(self, key: str) -> str | None:
        return self.read(lambda ledger: ledger.get_meta(key))

    def set_meta(self, key: str, value: str) -> None:
        self.read(lambda ledger: ledger.set_meta(key, value))


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """This machine, with an agent index and a bob configuration of its own."""
    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("BOB_CONFIG_FILE", raising=False)
    index().write_bytes(b"index")


@pytest.fixture
def world(tmp_path: Path) -> RestWorld:
    return RestWorld(tmp_path)


def index(suffix: str = "") -> Path:
    from sase.core.agent_scan_facade import default_agent_artifact_index_path

    path = Path(default_agent_artifact_index_path())
    assert path.is_relative_to(os.environ["SASE_HOME"])
    return path.with_name(path.name + suffix)


def is_full(result: TickResult) -> bool:
    return result.reason != "rest" and result.stages[-1:] == ("harvest",)


# --------------------------------------------------------------------------- #
# An idle machine
# --------------------------------------------------------------------------- #


def test_an_idle_machine_runs_one_tick_in_five_in_full(world: RestWorld) -> None:
    first = world.tick()
    assert (first.outcome, first.reason) == ("no_op", "quiet")
    assert is_full(first) and "look" in first.stage_ms
    last_tick = world.meta("last_tick")
    for minute in range(1, 5):
        result = world.tick()
        assert (result.outcome, result.intake, result.reason) == ("no_op", "on", "rest")
        assert result.job_status == "no_op"
        assert result.stages == () and list(result.stage_ms) == ["look"]
        assert not any(result.counts.values()) and not any(result.reads.values())
        assert result.summary_fields()["look_ms"] == result.stage_ms["look"]
        # One list of agent notes, and no store, no lookup, and no scan for tasks.
        assert world.vault.calls == [("list",)]
        assert world.beads.calls == [] and world.agents.finds == []
        mark = world.mark
        assert mark is not None and mark.since == NOON + timedelta(minutes=1)
        assert mark.looked_at == mark.since + timedelta(minutes=minute)
        assert world.meta("last_tick") == last_tick
    sixth = world.tick()
    assert is_full(sixth)
    assert ("requests",) in world.vault.calls
    assert world.tick().reason == "rest"


def test_a_machine_without_intake_rests_too(world: RestWorld) -> None:
    world.block["dispatch"]["enabled"] = False
    world.set_meta(READ_AT_KEY, iso(NOON))
    assert world.tick().reason == "intake_off"
    result = world.tick()
    assert (result.intake, result.reason) == ("off", "rest")
    # Nobody waited for a tag.
    assert world.meta(READ_AT_KEY) == iso(NOON)
    world.block["dispatch"]["enabled"] = True
    world.read(lambda ledger: ledger.trip("privacy incident"))
    world.tick()  # posts the trip
    assert world.tick().reason == "tripped"
    before = world.meta(READ_AT_KEY)
    result = world.tick()
    assert (result.intake, result.reason) == ("tripped", "rest")
    assert world.meta(READ_AT_KEY) == before == iso(NOON)


def test_zero_seconds_turns_the_look_off(world: RestWorld) -> None:
    world.idle()
    world.block["dispatch"]["rest_seconds"] = 0
    for _ in range(3):
        result = world.tick()
        assert is_full(result) and "look" not in result.stage_ms
        assert world.mark is None


def test_a_shorter_rest_ends_sooner(world: RestWorld) -> None:
    world.block["dispatch"]["rest_seconds"] = 90
    world.idle()
    assert is_full(world.tick())


def test_a_mark_from_the_future_or_of_another_shape_counts_for_nothing(
    world: RestWorld,
) -> None:
    world.idle()
    mark = json.loads(world.meta(REST_KEY) or "")
    later = mark | {"since": iso(world.now + timedelta(hours=1))}
    for text in (json.dumps(later), "[]", "{", '{"since": 3}'):
        world.set_meta(REST_KEY, text)
        assert is_full(world.tick())
        assert world.tick().reason == "rest"


@pytest.mark.parametrize(
    "seconds, full", [(600, False), (180, True), (181, False), (None, True)]
)
def test_the_admission_report_never_gets_too_old(
    world: RestWorld, monkeypatch: pytest.MonkeyPatch, seconds: int | None, full: bool
) -> None:
    import sase.bead.config as bead_config

    def lasts() -> int:
        if seconds is None:
            raise RuntimeError("injected")
        return seconds

    world.idle()
    name = "get_approved_launch_report_max_age_seconds"
    monkeypatch.setattr(bead_config, name, lasts)
    # The report is two minutes old, and three at the next tick.
    assert is_full(world.tick()) is full


def test_the_hourly_check_for_late_links_ends_a_rest(world: RestWorld) -> None:
    world.idle()
    late = json.loads(world.meta(LATE_CHECK_KEY) or "")
    began = iso(world.now - timedelta(minutes=59))
    world.set_meta(LATE_CHECK_KEY, json.dumps(late | {"started_at": began}))
    assert is_full(world.tick())
    late = json.loads(world.meta(LATE_CHECK_KEY) or "")
    assert late["started_at"] == iso(world.now)


def test_a_wait_for_the_ledger_ends_a_rest(world: RestWorld) -> None:
    world.idle()
    with writer_lock() as lock:
        threading.Timer(0.05, lock.release).start()
        assert is_full(world.tick())
    assert world.tick().reason == "rest"


# --------------------------------------------------------------------------- #
# What wakes it
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("rests", [True, False])
def test_a_new_tag_is_taken_as_fast_as_without_a_rest(
    world: RestWorld, rests: bool
) -> None:
    world.may_rest = rests
    world.vault.add("bob.md", tagged("An old idea", mode=None))
    world.tick()
    assert (world.tick().reason == "rest") is rests
    # Typed here, so no sync says that it came.
    assert world.vault.news_at is None
    world.vault.add("bob.md", tagged("Water the plants"))
    seen = world.tick()
    assert is_full(seen) and seen.counts["tagged"] == 1
    assert world.tick().counts["reserved"] == 1


def _tag_under_agents(world: RestWorld) -> None:
    world.vault.add("agents/2026/Ideas.MD", tagged("Water the plants"))


def _queued_change(world: RestWorld) -> None:
    # Bob applies it when it reads the tasks. The note itself is as it was.
    world.vault.write(".bob/note-queue/athena.jsonl", '{"tag": "agent"}')
    world.vault.task("bob.md").mode = "agent"
    os.utime(world.vault.root / "bob.md")


def _moved_here(world: RestWorld) -> None:
    config = Path(os.environ["XDG_CONFIG_HOME"], "bob", "config.yml")
    config.parent.mkdir(parents=True)
    config.write_text("agents: {writer: athena}")
    world.vault.default_machine = "athena"


@pytest.mark.parametrize("change", [_tag_under_agents, _queued_change, _moved_here])
def test_a_tag_is_found_wherever_it_comes_from(
    world: RestWorld, change: Callable[[RestWorld], None]
) -> None:
    if change is _moved_here:
        world.vault.machines = ("athena", "apollo")
        world.vault.default_machine = "apollo"
        world.vault.add("home.md", tagged("Water the plants"))
    world.idle()
    if change is _queued_change:
        frozen = (world.vault.root / "bob.md").stat()
        change(world)
        world.vault.save = lambda: None  # type: ignore[method-assign]
        times = (frozen.st_atime_ns, frozen.st_mtime_ns)
        os.utime(world.vault.root / "bob.md", ns=times)
    else:
        change(world)
    result = world.tick()
    assert is_full(result) and result.counts["tagged"] == 1
    assert result.counts["foreign"] == 0
    assert len(world.read(lambda ledger: ledger.observations())) == 1


def _card(**facts: Any) -> Callable[[RestWorld], None]:
    """An agent note that this machine follows, which says something else now."""

    def change(world: RestWorld) -> None:
        world.vault.listed[-1].update(facts)

    return change


ONE_CHANGE: dict[str, Callable[[RestWorld], None]] = {
    "a note": lambda w: w.vault.write("new.md", "text"),
    "a deleted note": lambda w: (w.vault.root / "spare.md").unlink(),
    "a deep note": lambda w: w.vault.write("a/b/c.md", "text"),
    "the task settings": lambda w: w.vault.write(
        ".obsidian/plugins/obsidian-tasks-plugin/data.json", "{}"
    ),
    "the conflict journal": lambda w: w.vault.write("_conflicts/journal/m.jsonl", "{}"),
    "the queue": lambda w: w.vault.write(".bob/note-queue/mac.jsonl", "{}"),
    "the index": lambda w: index().write_bytes(b"more than that") and None,
    "the index's log": lambda w: index("-wal").write_bytes(b"new") and None,
    "no index": lambda w: index().unlink(),
    "a pause": lambda w: setattr(w.admission, "paused", True),
    "one more review elsewhere": lambda w: w.vault.agent_states.append("review"),
    "a lane pass": lambda w: w.set_meta(LAST_LANE_KEY, "{}"),
    "a rollback": lambda w: w.set_meta(LAUNCH_ROLLBACK_KEY, "active"),
    "a trip": lambda w: w.read(lambda ledger: ledger.trip("stop")) and None,
    "a setting": lambda w: w.block.update(allow_public=True),
    "a bound agent's note": _card(progress="1/2"),
    "a warning about the agent notes": lambda w: setattr(
        w.vault, "warnings", ("skipped a.md",)
    ),
}


@pytest.mark.parametrize("name", ONE_CHANGE)
def test_one_change_ends_a_rest(world: RestWorld, name: str) -> None:
    world.vault.write("spare.md", "text")
    world.vault.listed.append({"stem": "hand-1", "state": "running", "origin": "bind"})
    world.idle()
    ONE_CHANGE[name](world)
    assert is_full(world.tick(clean=False))


@pytest.mark.parametrize(
    "change",
    [
        lambda w: w.vault.write(".trash/old.md", "text"),
        lambda w: w.vault.write("picture.png", "text"),
        lambda w: index("-wal").write_bytes(b""),
        lambda w: index("-shm").write_bytes(b"readers"),
    ],
)
def test_what_no_tick_reads_ends_no_rest(
    world: RestWorld, change: Callable[[RestWorld], object]
) -> None:
    world.idle()
    change(world)
    assert world.tick().reason == "rest"


def test_a_new_host_name_ends_a_rest(
    world: RestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.idle()
    monkeypatch.setenv("HOSTNAME", "zeus")
    assert is_full(world.tick())


@pytest.mark.parametrize("trouble", ["folder", "list", "journal"])
def test_a_look_that_fails_leaves_no_mark(
    world: RestWorld, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    world.idle()
    real = os.scandir
    if trouble == "folder":
        (world.vault.root / "closed").mkdir()

        def scandir(path: Any) -> Any:
            if Path(path).name == "closed":
                raise PermissionError("injected")
            return real(path)

        monkeypatch.setattr("bob_sase.rest.os.scandir", scandir)
    elif trouble == "list":
        world.vault.warnings = ("skipped a.md",)
    else:

        def status() -> Any:
            raise RuntimeError("injected")

        monkeypatch.setattr(world.admission, "status", status)
    for _ in range(2):
        assert is_full(world.tick(clean=False))
        assert world.mark is None


def test_a_note_that_changes_during_the_tick_ends_the_rest(
    world: RestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.vault.add("bob.md", tagged("An old idea", mode=None))
    real = Harvest.run

    def run(self: Harvest) -> Any:
        found = real(self)
        world.vault.write("bob.md", "changed while harvest was at work")
        return found

    with monkeypatch.context() as patch:
        patch.setattr(Harvest, "run", run)
        world.tick()
    assert world.mark is not None
    assert is_full(world.tick())


# --------------------------------------------------------------------------- #
# The agent notes of other machines
# --------------------------------------------------------------------------- #


def test_another_machines_card_costs_one_scan_and_no_store(world: RestWorld) -> None:
    world.vault.add("home.md", tagged("From before"))  # the baseline has it
    world.vault.listed.append(dict(OTHER))
    world.vault.write(OTHER["path"], "one")
    world.tick()
    world.idle()
    since = world.mark.since if world.mark else None
    world.vault.write(OTHER["path"], "two")
    world.vault.listed[0]["observed_at"] = "later"
    assert world.tick().reason == "rest"
    assert world.vault.calls == [("list",), ("requests",)]
    assert world.beads.calls == []
    assert world.mark is not None and world.mark.since == since
    # What it says now is known, so the next look asks for nothing.
    assert world.tick().reason == "rest"
    assert world.vault.calls == [("list",)]
    # And none of that has moved the end of the rest.
    assert world.tick().reason == "rest"
    assert is_full(world.tick())


@pytest.mark.parametrize("trouble", [None, "warning", "error"])
def test_a_tag_inside_an_agent_note_is_found(
    world: RestWorld, trouble: str | None
) -> None:
    world.vault.listed.append(dict(OTHER))
    world.vault.write(OTHER["path"], "one")
    world.idle()
    if trouble is None:
        world.vault.add(OTHER["path"], tagged("Water the plants"))
        assert world.tick().counts["tagged"] == 1
        return
    world.vault.write(OTHER["path"], "two")
    if trouble == "warning":
        world.vault.request_warnings = ("skipped a.md",)
    else:
        world.vault.requests = _fails  # type: ignore[method-assign]
    assert is_full(world.tick(clean=False))
    assert world.mark is None


def _fails() -> Any:
    from bob_sase.errors import BobSaseError

    raise BobSaseError("injected")


def test_a_baselined_tag_that_goes_away_is_seen_gone(world: RestWorld) -> None:
    world.vault.listed.append(dict(OTHER))
    (old,) = world.vault.add(OTHER["path"], tagged("From before"))
    world.tick()
    world.idle()
    old.mode = None
    assert is_full(world.tick())
    assert world.read(lambda ledger: ledger.baseline()) == ()


def test_a_task_inside_an_agent_note_wakes_the_tick_without_its_tag(
    sase: Sase,
) -> None:
    """An agent works on it, and Bryan cancels it: nothing else says so."""
    path = "agents/2026/far-1.md"
    launched = _stopped_dispatch(sase.h, "direct")
    sase.h.vault.listed.append(dict(OTHER))
    sase.h.ledger._conn.execute(
        "UPDATE requests SET anchor = ? WHERE request_id = ?",
        (f"agents/2026/far-1.md#^{launched.block_id}", launched.request_id),
    )
    sase.h.vault.notes[path] = sase.h.vault.notes.pop("bob.md")
    sase.h.vault.chains[path] = sase.h.vault.chains.pop("bob.md")
    file = Path(os.environ["BOB_DIR"], path)
    file.parent.mkdir(parents=True)
    file.write_text("one")
    _settle(sase)
    file.write_text("canceled")
    assert is_full(_tick(sase))


# --------------------------------------------------------------------------- #
# Agents
# --------------------------------------------------------------------------- #


def _tick(sase: Sase) -> TickResult:
    sase.h.clock.advance(minutes=1)
    sase.opened.clear()
    sase.index_reads.clear()
    return sase.tick()


def _settle(sase: Sase) -> None:
    """Quiet full ticks until the machine rests."""
    for _ in range(3):
        if _tick(sase).reason == "rest":
            return
    raise AssertionError("it never rests")


def test_a_stopped_worker_without_a_verdict_keeps_nobody_awake(sase: Sase) -> None:
    launched = _stopped_dispatch(sase.h, "direct")
    bead_id = str(launched.bead_id)
    assert _tick(sase).counts["forgotten"] == 1  # the tag that started it all
    quiet = _tick(sase)
    assert (quiet.outcome, quiet.reason) == ("no_op", "quiet")
    assert quiet.reads[STORES_OPENED] == 1 and quiet.reads[INDEX_READS] == 1
    assert _tick(sase).reason == "rest"
    assert sase.opened == [] and sase.index_reads == []
    assert sase.h.vault.note(bead_id) == ("running", "")
    assert sase.h._req(launched.request_id).state is S.LAUNCHED
    # Its record says how it ended after all, and SASE's index changes with that.
    sase.h.host_completion.seed(bead_id, "failed", recovery="none")
    index().write_bytes(b"the verdict")
    assert is_full(_tick(sase))
    assert sase.h.vault.note(bead_id)[0] == "failed"


@pytest.mark.parametrize("why", ["unavailable", "live", "gate", "verdict", "recovery"])
def test_an_agent_that_works_or_that_nobody_can_ask_keeps_it_awake(
    sase: Sase, why: str
) -> None:
    launched = _stopped_dispatch(sase.h, "direct")
    bead_id = str(launched.bead_id)
    _settle(sase)
    seed = sase.h.agents.seed
    if why == "unavailable":
        seed(bead_id, unavailable=True)
    elif why == "live":
        seed(bead_id, is_live=True)
    elif why == "gate":
        sase.h.host_completion.seed(bead_id, "unknown", waiting=True)
    elif why == "recovery":
        sase.h.host_completion.seed(bead_id, "unknown", recovery="pending")
    else:
        sase.h.host_completion.seed(bead_id, "needs_you")
    index().write_bytes(why.encode())
    for _ in range(3):
        assert is_full(_tick(sase))
        assert load_rest(sase.h.ledger) is None


def test_a_sase_without_the_shared_read_never_rests(
    sase: Sase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sase.agent.host_completion as host_completion
    import sase.agent.names._lookup_named as names

    _stopped_dispatch(sase.h, "direct")
    monkeypatch.delattr(host_completion, "observe")
    monkeypatch.setattr(names, "find_named_agent", lambda name, **_more: None)
    for _ in range(3):
        assert is_full(_tick(sase))


@pytest.mark.parametrize("days", [0, 40])
def test_a_failed_card_rests_until_somebody_takes_it_over(
    sase: Sase, tmp_path: Path, days: int
) -> None:
    h = sase.h
    request = _enforced(h)
    _fail(h, request)
    h.clock.advance(days=days)
    _settle(sase)
    assert sase.opened == []
    _start(h, tmp_path, request, "coder-2")
    index().write_bytes(b"coder-2 is new")
    result = _tick(sase)
    assert is_full(result)
    assert h._req(request.request_id).state is S.LAUNCHED
    assert h.vault.note(str(request.bead_id)) == ("running", "")
    assert is_full(_tick(sase))


def test_a_clan_member_at_work_is_remembered() -> None:
    reads = sase_api.RunReads()
    for verdict, awake in (("unknown", False), ("settled", False), ("running", True)):
        reads._note_work(sase_api.AgentLookup(), HostCompletionRecord(verdict))
        assert bool(reads.restless) is awake
    reads.forget_agent("anyone")
    assert reads.restless == {"agent_at_work"}


# --------------------------------------------------------------------------- #
# What keeps it awake
# --------------------------------------------------------------------------- #


def _live_agent(world: RestWorld, _patch: pytest.MonkeyPatch) -> None:
    world.running()


def _open_gate(world: RestWorld, _patch: pytest.MonkeyPatch) -> None:
    world.gated()


def _waiting_cancel(world: RestWorld, _patch: pytest.MonkeyPatch) -> None:
    world.running()
    world.cancel_task()
    world.tick(synced=False)
    world.vault.synced_at = NOON  # and no sync comes any more


def _stopping_cancel(world: RestWorld, _patch: pytest.MonkeyPatch) -> None:
    world.running()
    world.sase.rounds[BEAD] = 99
    world.cancel_task()


def _stopping_after_a_cancel_in_sase(
    world: RestWorld, _patch: pytest.MonkeyPatch
) -> None:
    """The request stays as it is, and no count says that agents are left."""
    _launched_without_an_agent(world)
    world.sase.rounds[BEAD] = 99
    world.sase.close(BOB_CLI, BEAD, reason="not needed")


def _stopping_logged_run(world: RestWorld, _patch: pytest.MonkeyPatch) -> None:
    world.running()
    world.kill_agent()
    world.tick()
    world.sase.rounds[BEAD] = 99
    world.vault.log_run(BEAD)


def _refused_tag(world: RestWorld, _patch: pytest.MonkeyPatch) -> None:
    world.tick()
    world.vault.add("bob.md", tagged("Water", flags={"recurring": True}))


def _waiting_tag(world: RestWorld, _patch: pytest.MonkeyPatch) -> None:
    world.tick()
    world.vault.wait_labels = ("starts after",)
    task = tagged("Water", waits_for=[waits_on("waiting", "agent_active")])
    world.vault.add("bob.md", task)


def _research(world: RestWorld, _patch: pytest.MonkeyPatch) -> None:
    _launched_without_an_agent(world)
    _set_request(world, mode="research")


def _launched_without_an_agent(world: RestWorld) -> None:
    """A launched request that no tick finds anything to do about."""
    world.running()
    world.agents.by_name.clear()


def _set_request(world: RestWorld, **values: Any) -> None:
    ledger = world.ledger()
    for name, value in values.items():
        ledger._conn.execute(f"UPDATE requests SET {name} = ?", (value,))
    ledger.close()


def _waiting_text(world: RestWorld, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(sase_api, "task_updates_available", lambda: True)
    world.block["live_updates"] = {"enabled": True}
    _launched_without_an_agent(world)
    world.task.edits += 1
    world.task.title = "Water the flowers"
    world.tick()
    world.vault.synced_at = NOON


def _unwritten_text(world: RestWorld, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(sase_api, "task_updates_available", lambda: True)
    world.block["live_updates"] = {"enabled": True}
    _launched_without_an_agent(world)
    patch.setattr(UpdateDesk, "run", lambda _self: {})
    ledger = world.ledger()
    text = ledger.live_text(world.request.request_id)
    ledger.save_live_text(replace(text, writing_digest="abc"))
    ledger.close()


def _out_of_time(world: RestWorld, patch: pytest.MonkeyPatch) -> None:
    _launched_without_an_agent(world)
    patch.setattr("bob_sase.cancel.STAGE_SECONDS", -1.0)


def _deferred(world: RestWorld, patch: pytest.MonkeyPatch) -> None:
    real = tick.run_harvest
    patch.setattr(
        tick, "run_harvest", lambda **more: {**real(**more), "late_failed": 1}
    )


def _half_a_late_check(world: RestWorld, patch: pytest.MonkeyPatch) -> None:
    world.tick()
    late = json.loads(world.meta(LATE_CHECK_KEY) or "")
    world.set_meta(LATE_CHECK_KEY, json.dumps(late | {"finished_at": None}))
    patch.setattr("bob_sase.harvest.run_late_check", lambda **_more: {})


def _no_agent_notes(world: RestWorld, patch: pytest.MonkeyPatch) -> None:
    real = Harvest._refresh_binds

    def refresh(self: Harvest) -> None:
        with pytest.MonkeyPatch.context() as broken:
            broken.setattr(world.vault, "list_agents", _fails)
            real(self)

    patch.setattr(Harvest, "_refresh_binds", refresh)


KEPT_AWAKE = [
    _live_agent,
    _open_gate,
    _waiting_cancel,
    _stopping_cancel,
    _stopping_after_a_cancel_in_sase,
    _stopping_logged_run,
    _refused_tag,
    _waiting_tag,
    _research,
    _waiting_text,
    _unwritten_text,
    _out_of_time,
    _deferred,
    _half_a_late_check,
    _no_agent_notes,
]


@pytest.mark.parametrize("busy", KEPT_AWAKE)
def test_whatever_is_left_keeps_every_tick_full(
    world: RestWorld,
    monkeypatch: pytest.MonkeyPatch,
    busy: Callable[[RestWorld, pytest.MonkeyPatch], None],
) -> None:
    busy(world, monkeypatch)
    for _ in range(4):
        assert is_full(world.tick(synced=False))
        assert world.mark is None


def test_an_edit_that_the_lane_saved_ends_a_rest(
    world: RestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It has to settle, and the request does not show it."""
    monkeypatch.setattr(sase_api, "task_updates_available", lambda: True)
    world.block["live_updates"] = {"enabled": True}
    _launched_without_an_agent(world)
    while world.tick().reason != "rest":
        assert world.now < NOON + timedelta(hours=1)
    ledger = world.ledger()
    text = ledger.live_text(world.request.request_id)
    ledger.save_live_text(replace(text, watch_digest="abc", watch_since=world.now))
    ledger.close()
    assert is_full(world.tick())


def test_a_launched_request_alone_lets_it_rest(world: RestWorld) -> None:
    """What the cases above build on: without their trouble, the machine rests."""
    _launched_without_an_agent(world)
    results = [world.tick().reason for _ in range(3)]
    assert results[-1] == "rest"


@pytest.mark.parametrize(
    "values, at_rest",
    [
        ({}, True),
        ({"bead_id": None}, False),
        ({"mode": "research"}, False),
        ({"cancel_seen_at": NOON}, False),
        ({"bead_settled": "canceling"}, False),
        ({"state": S.FAILED}, True),
        ({"state": S.FAILED, "bead_settled": "canceling"}, False),
        ({"state": S.HELD}, False),
        ({"state": S.LAUNCHING}, False),
        ({"state": S.REVOKED}, False),
        ({"state": S.REVOKED, "bead_settled": "ready"}, True),
    ],
)
def test_which_requests_need_no_further_tick(
    world: RestWorld, values: dict[str, Any], at_rest: bool
) -> None:
    world.running()
    assert rest._is_at_rest(replace(world.request, **values)) is at_rest


def test_a_trip_that_is_cleared_while_harvest_lends_the_lock_leaves_no_mark(
    world: RestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Intake was skipped, and nothing else says that it has to run now."""
    world.read(lambda ledger: ledger.trip("stop"))
    world.tick()  # posts the trip
    real = Ledger.lent
    cleared: list[bool] = []

    @contextmanager
    def lent(self: Ledger, wait_seconds: float) -> Iterator[set[str]]:
        with real(self, wait_seconds) as changed:
            if not cleared:
                cleared.append(True)
                with open_ledger() as other:
                    other.clear_trip()
            yield changed

    monkeypatch.setattr(Ledger, "lent", lent)
    result = world.tick()
    assert (result.outcome, result.reason) == ("no_op", "tripped")
    assert cleared and world.mark is None
    assert world.tick().intake == "on"


def test_the_lane_never_skips_a_pass_and_leaves_no_mark(world: RestWorld) -> None:
    world.idle()

    def lane() -> TickResult:
        return run_pass(
            world.config,
            Clients(
                bob=world.vault,
                directory=world.directory,
                beads=world.beads,
                gates=world.gates,
                launcher=world.launcher,
                agents=world.agents,
                notifier=world.notifier,
                admission=world.admission,
                cancels=world.sase,
            ),
            stages=LANE_STAGES,
            clock=world.clock,
            record_as=LAST_LANE_KEY,
        )

    before = world.meta(REST_KEY)
    result = lane()
    assert result.reason == "quiet" and "intake" in result.stages
    assert "look" not in result.stage_ms and world.meta(REST_KEY) == before
    assert is_full(world.tick())


# --------------------------------------------------------------------------- #
# What it records
# --------------------------------------------------------------------------- #


def test_a_tag_after_a_long_rest_keeps_the_time_it_came(world: RestWorld) -> None:
    world.block["dispatch"]["settle_seconds"] = 60
    world.idle()
    for _ in range(3):
        assert world.tick().reason == "rest"
    assert world.meta(READ_AT_KEY) == iso(world.now)
    world.vault.add("bob.md", tagged("Water the plants"))
    world.vault.news_at = came = world.now + timedelta(seconds=20)
    assert world.tick().counts["tagged"] == 1
    (seen,) = world.read(lambda ledger: ledger.observations())
    assert seen.arrived_at == came


def test_the_status_says_since_when_it_rests(world: RestWorld) -> None:
    def shown() -> tuple[Any, str]:
        status, out = dispatch_status(world.config, clock=world.clock), io.StringIO()
        _print_dispatch_status(status, out)
        return status.to_json()["rest"], out.getvalue()

    assert shown()[0] is None and "  rest " not in shown()[1]
    world.idle()
    before = world.meta(REST_KEY)
    since, looked = (NOON + timedelta(minutes=n) for n in (1, 2))
    wire, text = shown()
    assert wire == {"since": iso(since), "looked_at": iso(looked)}
    assert f"  rest    since {iso(since)} · looked {iso(looked)}\n" in text
    assert world.meta(REST_KEY) == before
    world.vault.write("new.md", "text")
    world.vault.add("bob.md", tagged("Water the plants"))
    world.tick()
    assert shown()[0] is None


def test_the_mark_holds_no_vault_text_and_no_path(world: RestWorld) -> None:
    world.vault.listed.append(dict(OTHER))
    world.vault.write(OTHER["path"], "Secret plans")
    world.idle()
    text = world.meta(REST_KEY) or ""
    data = json.loads(text)
    assert set(data) == {"since", "looked_at", "seen", "ledger"}
    for digest in (*data["seen"].values(), data["ledger"]):
        assert len(digest) == 64 and int(digest, 16) >= 0
    for word in ("bob.md", "An old idea", "Secret", "far-1", "agents/", "/"):
        assert word not in text
    assert ledger_path().is_file()


def test_a_block_is_no_reason_to_stay_awake(world: RestWorld) -> None:
    """A task without a tag is nobody's work, whatever else it holds."""
    world.vault.add("bob.md", tagged("Plan", mode=None, sase_block=present_block("x")))
    world.idle()


def test_a_tick_that_ran_out_of_time_leaves_no_mark(
    world: RestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.idle()
    world.vault.add("bob.md", tagged("Another idea", mode=None))  # ends the rest
    with monkeypatch.context() as patch:
        patch.setattr("bob_sase.tick.TICK_SECONDS", 0.0)
        result = world.tick()
    assert result.stages == () and result.counts["deferred"] == 1
    assert world.mark is None
    assert is_full(world.tick())
