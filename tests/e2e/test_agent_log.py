"""``d``, the owner that settles the run, and the next run, with a real ``bob``.

``bob agents drop --log`` itself files each run here. SASE is played by fakes, so that a
test can stop either side after any of its writes, and give each machine a ledger of its
own. ``test_real_sase_agent_log.py`` has the same loop with a real SASE.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bob_sase.bob_client import BobClient
from bob_sase.harvest import dispatch_status
from bob_sase.ledger import Ledger, LedgerState, Request
from bob_sase.sase_api import BeadReturnFacts
from e2e.harness import NOTE, OTHER_HOST, SETTLE, WRITER, CrashInjected, Suite
from fakes.fake_agents import FakeAgents
from fakes.fake_cancels import Crash
from fakes.fake_host_completion import FakeHostCompletion

pytestmark = pytest.mark.e2e

S = LedgerState
TASK = "- [ ] #task Water the ferns ^water"
SHED = "areas/shed.md"
FIRST = "%m:opus Use rain water"
NEXT = "%m:opus Use tap water"
LOG = "🤖 **AGENT LOG**"
AFTER_NOTE = "BOB_AGENTS_TEST_FAIL_AFTER_NOTE_WRITE"
AFTER_TASK = "BOB_AGENTS_TEST_FAIL_AFTER_TASK_WRITE"


class Ferns(Suite):
    """One task that runs again and again. Its runs are named by their beads."""

    note = NOTE

    def read_note(self) -> str:
        return (self.vault / self.note).read_text()

    def replace_note(self, text: str) -> None:
        (self.vault / self.note).write_text(text)

    def replace(self, old: str, new: str) -> None:
        note = self.read_note()
        assert note.count(old) == 1, note
        self.replace_note(note.replace(old, new))

    @property
    def done(self) -> FakeHostCompletion:
        assert self.host_completion is not None
        return self.host_completion

    def minutes(self, count: int = 1) -> None:
        for _ in range(count):
            self.advance(SETTLE)
            assert self.tick().errors == ()

    def use_machine(self, host: str) -> None:
        """Go on as ``host``, which has its own ledger and sees only its own agents."""
        self.sase_home = self.root / f"sase-home-{host}"
        is_new = not self.sase_home.is_dir()
        self.sase_home.mkdir(exist_ok=True)
        self.set_host(host)
        self._apply_env()
        self.agents = self.fleet.setdefault(host, FakeAgents())
        if is_new:
            self.minutes()  # Its baseline, which takes no tag.

    fleet: dict[str, FakeAgents]

    # The task ---------------------------------------------------------------

    def ask(self, recipe: str | None = None, machine: str = "") -> None:
        """Write a recipe, if there is one to write, and the tag."""
        (line,) = [row for row in self.read_note().splitlines() if "^water" in row]
        tagged = line.replace(" ^water", " #agent ^water")
        if recipe is not None:
            head = f"sase @{machine}" if machine else "sase"
            tagged += f"\n  ```{head}\n  {recipe}\n  ```"
        self.replace(line, tagged)

    @property
    def line(self) -> str:
        (line,) = [row for row in self.read_note().splitlines() if "^water" in row]
        return line

    def entries(self) -> list[str]:
        """The stem of each run in the Agent Log, newest first."""
        assert self.read_note().count(LOG) <= 1
        log = self.read_note().partition(LOG)[2]
        return re.findall(r"^\s+- [*_].*\[\[agents/\d{4}/([^|\]]+)", log, re.M)

    # Its runs ---------------------------------------------------------------

    def last(self) -> Request:
        # A task that moved counts its generations from 1 again.
        return max(self.requests(), key=lambda row: (row.created_at, row.generation))

    def launch(self) -> str:
        """The tag starts a run, and its agent goes to work."""
        self.minutes(2)
        request = self.last()
        assert request.bead_id and request.state is S.GATED, self.read_note()
        self.answer_launch(request.gate_request_id)
        self.start_worker(request.bead_id)
        self.done.seed(request.bead_id, "running")
        self.minutes()
        assert self.last().state is S.LAUNCHED
        return request.bead_id

    def finish(self, bead_id: str, summary: str) -> None:
        self.beads.close_done(
            bead_id,
            return_record=BeadReturnFacts(
                outcome="done",
                summary=summary,
                verify=f"Check that {summary}",
                evidence=("abc1234",),
            ),
        )
        self.start_worker(bead_id, done=True)
        self.beads.set_status(bead_id, "closed")
        self.done.seed(bead_id, "settled")
        self.minutes()
        assert self.state(bead_id) == "review"

    def fail(self, bead_id: str) -> None:
        """The run ends badly. Its bead stays open."""
        self.start_worker(bead_id, done=True)
        self.done.seed(bead_id, "failed")
        self.minutes()
        assert self.state(bead_id) == "failed"

    def show(self, bead_id: str) -> dict[str, Any]:
        return dict(self.bob().show_agent(bead_id).raw)

    def state(self, bead_id: str) -> str:
        return str(self.show(bead_id)["state"])

    def is_settled(self, bead_id: str) -> bool:
        note = self.show(bead_id)
        settled = note["log_settled_at"] is not None
        assert settled is (note["state"] == "dropped")
        return settled


@pytest.fixture
def ferns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bob_e2e_bin: Path) -> Ferns:
    probe = subprocess.run(
        [str(bob_e2e_bin), "agents", "drop", "--help"], capture_output=True, text=True
    )
    if "--log" not in probe.stdout:
        pytest.skip("this bob logs no runs")
    suite = Ferns(tmp_path, monkeypatch, bob_e2e_bin)
    suite.run_log = True
    suite.host_completion = FakeHostCompletion()
    suite.setup(run_baseline=False)
    suite.set_machines(WRITER, OTHER_HOST)
    suite.fleet = {}
    suite.use_machine(WRITER)
    suite.write_tasks(TASK)
    return suite


def _started_next(ferns: Ferns, first: str) -> str:
    """The second run has its bead, which knows the first one."""
    second = ferns.last()
    assert second.bead_id not in (None, first)
    assert second.bead_id is not None
    assert ferns.beads.get(second.bead_id).derives_from == first
    assert f"|🤖 {second.bead_id}]]" in ferns.line and "#agent" not in ferns.line
    return second.bead_id


# --------------------------------------------------------------------------- #
# The recipe
# --------------------------------------------------------------------------- #


def test_the_recipe_that_ran_is_logged_and_the_draft_stays(ferns: Ferns) -> None:
    ferns.ask(FIRST)
    first = ferns.launch()
    ferns.replace(FIRST, NEXT)
    ferns.finish(first, "the ferns are wet")
    reply = ferns.drop_and_log(first)
    assert (reply["log"]["recipe"], reply["log"]["task_recipe"]) == ("saved", "kept")

    task, _, log = ferns.read_note().partition(LOG)
    assert NEXT in task and FIRST not in task
    assert FIRST in log and NEXT not in log
    assert ferns.entries() == [first] and "🤖" not in ferns.line

    ferns.minutes()
    assert ferns.is_settled(first)
    ferns.ask()
    ferns.minutes(2)
    bead = ferns.beads.get(_started_next(ferns, first))
    assert bead.fields["sase_block"] == NEXT
    # The first result is in its own field, and nowhere in the task's text.
    assert "the ferns are wet" in bead.fields["previous_run"]
    for told in (bead.title, bead.description, bead.fields["bob_task"]):
        assert "the ferns are wet" not in told and FIRST not in told


# --------------------------------------------------------------------------- #
# Crashes
# --------------------------------------------------------------------------- #


def _without_stamps(note: str) -> str:
    return re.sub(r"\d{4}-\d\d-\d\d \d\d:\d\d", "TIME", note)


@pytest.mark.parametrize("settles_first", [False, True], ids=["", "settled"])
@pytest.mark.parametrize("fault", [AFTER_NOTE, AFTER_TASK])
@pytest.mark.parametrize("end", ["review", "failed"])
def test_a_repeat_finishes_a_log_that_was_cut_short(
    ferns: Ferns, end: str, fault: str, settles_first: bool
) -> None:
    ferns.ask(FIRST)
    first = ferns.launch()
    if end == "review":
        ferns.finish(first, "the ferns are wet")
    else:
        ferns.fail(first)
    before = ferns.read_note()
    ferns.drop_and_log(first, fault=fault)
    stamp = ferns.show(first)["logged_at"]
    assert stamp
    if fault == AFTER_NOTE:
        assert ferns.read_note() == before
    # A tag does not get past the half that is written.
    ferns.advance(SETTLE)
    if settles_first:
        ferns.minutes()
        assert ferns.is_settled(first)

    reply = ferns.drop_and_log(first)
    assert reply["changed"] is (fault == AFTER_NOTE)
    assert ferns.show(first)["logged_at"] == stamp
    note = ferns.read_note()
    task, _, log = note.partition(LOG)
    assert ferns.entries() == [first]
    assert ("✓ Done" if end == "review" else "✕ Failed") in log
    assert FIRST in log and FIRST not in task and "🤖" not in ferns.line
    assert ferns.drop_and_log(first)["changed"] is False
    assert ferns.read_note() == note

    ferns.minutes()
    assert ferns.is_settled(first)
    ferns.ask(NEXT)
    ferns.minutes(2)
    _started_next(ferns, first)
    assert ferns.beads.creates() == 2 and ferns.entries() == [first]


def test_a_tag_waits_behind_a_log_that_was_cut_short(ferns: Ferns) -> None:
    """The link is still on the line, and nobody has confirmed that the run is over."""
    ferns.ask(FIRST)
    first = ferns.launch()
    ferns.fail(first)
    ferns.cancels.rounds[first] = 3
    ferns.drop_and_log(first, fault=AFTER_NOTE)
    ferns.replace(" ^water", " #agent ^water")
    ferns.minutes(2)
    assert not ferns.is_settled(first)
    assert ferns.beads.creates() == 1 and "#agent" in ferns.line
    assert dispatch_status(ferns.config(), env=ferns.env).stopping == ((first, WRITER),)
    ferns.minutes(3)
    assert ferns.is_settled(first)
    _started_next(ferns, first)


def _crash_in_stop(ferns: Ferns) -> None:
    ferns.cancels.crash_next = True


def _crash_after_note(ferns: Ferns) -> None:
    real = BobClient.dispatch_update

    def update(client: BobClient, **kwargs: Any) -> Any:
        result = real(client, **kwargs)
        if kwargs.get("log_settled"):
            ferns.monkeypatch.setattr(BobClient, "dispatch_update", real)
            raise CrashInjected("after the note")
        return result

    ferns.monkeypatch.setattr(BobClient, "dispatch_update", update)


def _crash_before_ledger(ferns: Ferns) -> None:
    ferns._once(
        Ledger.transition, "transition", lambda _s, *_a, **kw: kw.get("to") is S.DROPPED
    )


@pytest.mark.parametrize(
    "crash", [_crash_in_stop, _crash_after_note, _crash_before_ledger]
)
def test_the_next_tick_finishes_a_settling_that_died(ferns: Ferns, crash: Any) -> None:
    ferns.ask(FIRST)
    first = ferns.launch()
    ferns.fail(first)
    ferns.drop_and_log(first)
    ferns.ask(NEXT)
    note = ferns.read_note()
    crash(ferns)
    ferns.advance(SETTLE)
    with pytest.raises((Crash, CrashInjected)):
        ferns.tick()
    assert ferns.beads.creates() == 1 and ferns.read_note() == note

    ferns.minutes()
    assert ferns.is_settled(first)
    (request,) = [row for row in ferns.requests() if row.bead_id == first]
    assert (request.state, request.bead_settled) == (S.DROPPED, "closed")
    assert ferns.beads.get(first).resolution == "canceled"
    ferns.minutes(2)
    _started_next(ferns, first)
    assert ferns.beads.creates() == 2 and ferns.entries() == [first]


# --------------------------------------------------------------------------- #
# Machines
# --------------------------------------------------------------------------- #


def test_the_next_run_of_another_machine_waits_for_the_first(ferns: Ferns) -> None:
    ferns.use_machine(OTHER_HOST)
    ferns.ask(FIRST, OTHER_HOST)
    first = ferns.launch()
    ferns.fail(first)

    # Apollo goes to sleep. Bryan logs its run on athena, and wants the next one there.
    ferns.use_machine(WRITER)
    reply = ferns.drop_and_log(first)
    assert (reply["log"]["owner"], reply["log"]["may_be_running"]) == (OTHER_HOST, True)
    assert f"```sase @{OTHER_HOST}" in ferns.read_note().partition(LOG)[2]
    ferns.ask(NEXT, WRITER)
    note = ferns.read_note()
    ferns.minutes(60)
    assert ferns.requests() == () and ferns.cancels.cancels == []
    assert ferns.read_note() == note
    status = dispatch_status(ferns.config(), env=ferns.env)
    assert status.stopping == ((first, OTHER_HOST),)

    # It wakes up, and stops what is left before athena goes on.
    ferns.use_machine(OTHER_HOST)
    ferns.minutes()
    assert ferns.is_settled(first) and ferns.beads.get(first).resolution == "canceled"
    assert ferns.beads.creates() == 1
    ferns.use_machine(WRITER)
    ferns.minutes(2)
    second = _started_next(ferns, first)
    assert ferns.show(second)["saved_recipe"]["machine"] == WRITER


# --------------------------------------------------------------------------- #
# Moves
# --------------------------------------------------------------------------- #


def _move(ferns: Ferns) -> None:
    """``bob task move`` takes the task to another note of the same project."""
    (ferns.vault / SHED).write_text(
        ferns.read_note().partition("## Tasks")[0].replace("# Garden Lab", "# Shed")
        + "## Tasks\n\n"
    )
    git = ["git", "-C", str(ferns.vault), "-c", "user.name=e", "-c", "user.email=e@e"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "vault"]):
        subprocess.run([*git, *args], check=True, capture_output=True, env=ferns.env)
    env = ferns.env | {
        f"GIT_{who}_{what}": "e@example.invalid"
        for who in ("AUTHOR", "COMMITTER")
        for what in ("NAME", "EMAIL")
    }
    argv = ["task", "move", "--offline", "-b", "water", NOTE, SHED]
    moved = subprocess.run(
        [str(ferns.bob_bin), *argv], env=env, capture_output=True, text=True
    )
    assert moved.returncode == 0, moved.stderr or moved.stdout
    assert "^water" not in ferns.read_note()
    ferns.note = SHED


@pytest.mark.parametrize("settled", [True, False], ids=["settled", "stopping"])
def test_a_logged_task_runs_again_in_the_note_it_moved_to(
    ferns: Ferns, settled: bool
) -> None:
    ferns.ask(FIRST)
    first = ferns.launch()
    ferns.finish(first, "the ferns are wet")
    ferns.drop_and_log(first)
    if settled:
        ferns.minutes()
    _move(ferns)
    assert ferns.entries() == [first]
    assert ferns.show(first)["task"] == f"[[{Path(SHED).stem}#^water]]"
    ferns.ask(NEXT)
    ferns.minutes(3)
    assert ferns.is_settled(first)
    second = ferns.beads.get(_started_next(ferns, first))
    assert "the ferns are wet" in second.fields["previous_run"]
    assert "the ferns are wet" not in second.fields["bob_task"]
