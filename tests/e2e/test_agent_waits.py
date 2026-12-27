"""A tagged task that starts after another one has landed, with a real ``bob``."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from bob_sase.enforcement import detect_research_swarm_macro
from bob_sase.ledger import LedgerState, Request
from bob_sase.sase_api import BeadReturnFacts
from bob_sase.sase_client import SaseProject
from e2e.harness import (
    NOTE,
    OTHER_HOST,
    PROJECT_KEY,
    SETTLE,
    WRITER,
    CrashInjected,
    Suite,
)
from fakes.fake_host_completion import FakeHostCompletion
from fakes.sase_data import project_row

pytestmark = pytest.mark.e2e

S = LedgerState
CONFIG = """relations:
  agent_wait_labels: [starts after]
  complete_labels:
    - {label: implemented by, dependents: move}
"""
MIX = "- [ ] #task Mix the soil #agent ^mix"
SHIP = "- [ ] #task Ship the beds #agent ^ship"
AFTER_MIX = "  - 🪢 **LINKS:** starts after [[#^mix]]"


class Beds(Suite):
    """What one says about the tasks of the vault, by their block IDs."""

    @property
    def done(self) -> FakeHostCompletion:
        assert self.host_completion is not None
        return self.host_completion

    def minute(self) -> dict[str, int]:
        self.advance(SETTLE)
        result = self.tick()
        assert result.errors == ()
        return dict(result.counts)

    def settle(self) -> None:
        """Two readings: every new tag is meant, and starts or waits."""
        self.minute()
        self.minute()

    def runs(self, block: str) -> list[Request]:
        found = [row for row in self.requests() if row.block_id == block]
        return sorted(found, key=lambda row: row.generation)

    def bead(self, block: str) -> str:
        bead_id = self.runs(block)[-1].bead_id
        assert bead_id is not None
        return bead_id

    def wait(self, block: str) -> str | None:
        """The state of the wait that holds this tag."""
        ledger = self.peek()
        try:
            held = {row.block_id: row.wait_state for row in ledger.observations()}
        finally:
            ledger.close()
        return held.get(block)

    def launch(self, block: str) -> None:
        """Answer the launch gate, and let the worker start."""
        run = self.runs(block)[-1]
        self.answer_launch(run.gate_request_id)
        bead = self.bead(block)
        self.start_worker(bead)
        self.done.seed(bead, "running")
        self.minute()
        assert self.runs(block)[-1].state is S.LAUNCHED

    def end(self, block: str, outcome: str = "done", *, settled: bool = True) -> None:
        """The worker closes its bead, and its last agent finishes when ``settled``."""
        bead = self.bead(block)
        thin = {} if outcome == "done" else {"no_evidence": "it did not get that far"}
        self.beads.close_done(
            bead,
            return_record=BeadReturnFacts(
                outcome=outcome,
                summary="Mixed it",
                verify="Look",
                evidence=("abc1234",) if outcome == "done" else (),
                **thin,
            ),
        )
        if settled:
            self.done.seed(bead, "settled")
        self.minute()

    def replace(self, old: str, new: str) -> None:
        note = self.read_note()
        assert note.count(old) == 1, note
        self.replace_note(note.replace(old, new))

    def check_off(self, title: str) -> None:
        """Somebody checks a task off, wherever its line is by now."""
        lines = self.read_note().splitlines(keepends=True)
        (at,) = [n for n, line in enumerate(lines) if f"#task {title}" in line]
        lines[at] = f"- [x]{lines[at][5:]}"
        self.replace_note("".join(lines))

    def use_machine(self, host: str) -> None:
        """Dispatch as ``host``, which has a ledger of its own."""
        self.sase_home = self.root / f"sase-home-{host}"
        self.sase_home.mkdir(exist_ok=True)
        self.set_host(host)
        self._apply_env()


@pytest.fixture
def beds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bob_e2e_bin: Path) -> Beds:
    suite = Beds(tmp_path, monkeypatch, bob_e2e_bin)
    suite.bob_config = CONFIG
    suite.setup()
    suite.host_completion = FakeHostCompletion()
    if suite.bob().requests().agent_wait_labels is None:
        pytest.skip("this debug bob predates `relations.agent_wait_labels`")
    return suite


def _mix_and_ship(beds: Beds) -> None:
    """Both tasks tagged in one sitting; the first one has its bead."""
    beds.write_tasks(MIX, SHIP, AFTER_MIX)
    beds.settle()
    assert len(beds.runs("mix")) == 1 and beds.runs("ship") == []
    assert beds.wait("ship") == "waiting"


def _assert_only_waits(beds: Beds) -> None:
    """The waiting task is as somebody left it: a tag, its block ID, and no agent."""
    assert SHIP in beds.read_note()
    assert "⚠️" not in beds.read_note()
    assert beds.runs("ship") == []
    assert len(beds.beads.all()) == len(beds.runs("mix"))


def test_the_second_task_starts_once_after_the_first_has_landed(beds: Beds) -> None:
    _mix_and_ship(beds)
    beds.launch("mix")
    asked = len(beds.bob_calls)
    for _ in range(3):
        assert beds.minute()["waiting"] == 1
        _assert_only_waits(beds)
    assert not any("ship" in str(call["argv"]) for call in beds.bob_calls[asked:])

    beds.end("mix")
    released = beds.clock.now
    beds.minute()
    (run,) = beds.runs("ship")
    assert run.tag_arrived_at is not None and run.tag_arrived_at >= released
    assert "#agent" not in beds.read_note()

    # Its agent reads what the first one did.
    bead = beds.beads.get(beds.bead("ship"))
    mixed = beds.bead("mix")
    assert [(link.target_id, link.label) for link in bead.bob_links] == [
        (mixed, "starts after")
    ]
    assert "this task — starts after → “Mix the soil”" in bead.fields["linked_tasks"]
    assert mixed in bead.fields["linked_tasks"]

    beds.launch("ship")
    beds.settle()
    assert [bead for _, bead in beds.launcher.submits] == [mixed, bead.id]


def test_a_closed_bead_holds_the_next_task_until_its_last_agent_is_done(
    beds: Beds,
) -> None:
    _mix_and_ship(beds)
    beds.launch("mix")
    beds.end("mix", settled=False)
    beds.settle()
    assert beds.wait("ship") == "waiting"
    _assert_only_waits(beds)
    beds.done.seed(beds.bead("mix"), "settled")
    beds.settle()
    assert len(beds.runs("ship")) == 1


def test_a_partial_result_waits_until_somebody_checks_the_task_off(
    beds: Beds,
) -> None:
    _mix_and_ship(beds)
    beds.launch("mix")
    beds.end("mix", "partial")
    beds.settle()
    assert beds.wait("ship") == "needs_you"
    _assert_only_waits(beds)
    beds.check_off("Mix the soil")
    beds.minute()
    assert len(beds.runs("ship")) == 1


def test_a_failed_task_that_is_redone_and_lands_starts_the_next(beds: Beds) -> None:
    _mix_and_ship(beds)
    beds.launch("mix")
    failed = beds.bead("mix")
    beds.done.seed(failed, "failed", outcome="timeout")
    run = beds.start_worker(failed, done=True)
    beds.agents.seed(failed, artifacts_dir=run, is_done=True, outcome="failed")
    beds.settle()
    assert beds.runs("mix")[-1].state is S.FAILED
    assert beds.wait("ship") == "needs_you"

    redo = subprocess.run(
        [str(beds.bob_bin), *("agents", "redo", "-a", failed, "-F", "-")],
        input="Sieve it first.",
        capture_output=True,
        text=True,
        env=beds.env,
        check=False,
    )
    assert redo.returncode == 0, redo.stderr
    beds.settle()
    assert [run.generation for run in beds.runs("mix")] == [1, 2]
    assert beds.wait("ship") == "waiting"
    beds.launch("mix")
    beds.end("mix")
    beds.minute()
    assert len(beds.runs("ship")) == 1


def test_no_agent_of_a_waiting_research_swarm_starts(beds: Beds) -> None:
    if not detect_research_swarm_macro():
        pytest.skip("this sase has no #research_swarm")
    beds.modes = {"research": True}
    beds.write_tasks(MIX, SHIP, AFTER_MIX, "  ```sase", "  #research_swarm", "  ```")
    beds.settle()
    assert beds.wait("ship") == "waiting"
    beds.launch("mix")
    mixed = beds.bead("mix")
    assert beds.launcher.beads() == [mixed] and set(beds.agents.by_name) == {mixed}
    beds.end("mix")
    beds.minute()
    (run,) = beds.runs("ship")
    assert run.mode == "research"
    beds.answer_launch(run.gate_request_id)
    assert beds.launcher.beads() == [mixed, run.bead_id]


def test_a_task_that_another_one_implements_waits_for_that_one(beds: Beds) -> None:
    _mix_and_ship(beds)
    beds.replace(
        "- [ ] #task Ship",
        "- [ ] #task Buy the soil instead #agent ^buy\n- [ ] #task Ship",
    )
    beds.settle()
    beds.launch("buy")
    beds.check_off("Mix the soil")
    beds.replace(
        "- [/] #task Buy", "  - 🪢 **LINKS:** implemented by [[#^buy]]\n- [/] #task Buy"
    )
    beds.settle()
    assert beds.wait("ship") == "waiting" and beds.runs("ship") == []
    (wait,) = beds.bob().request_for_task(f"{NOTE}#^ship").waits_for
    assert (wait.locator, wait.through) == (f"{NOTE}#^buy", (f"{NOTE}#^mix",))
    beds.end("buy")
    beds.minute()
    assert len(beds.runs("ship")) == 1


LOOP = "⚠️ AGENT: the tasks it starts after lead back to it · remove one of those links"


@pytest.mark.parametrize("through", ["starts after", "depends on"])
def test_tasks_that_wait_for_each_other_say_so_and_never_start(
    beds: Beds, through: str
) -> None:
    mix = MIX, "  - 🪢 **LINKS:** starts after [[#^ship]]"
    if through == "depends on":
        mix = MIX.replace("[ ]", "[?]"), "  - ⛓️ **DEPENDS ON:** [[#^ship]]"
    beds.write_tasks(*mix, SHIP, AFTER_MIX)
    beds.settle()
    beds.settle()
    note = beds.read_note()
    assert beds.requests() == () and beds.beads.all() == []
    assert LOOP in note[note.index("Ship the beds") :]
    # A task with an open prerequisite is blocked, and its own row says so.
    assert note.count("⚠️ AGENT:") == 2
    assert note.count(LOOP) == (2 if through == "starts after" else 1)

    beds.replace(AFTER_MIX + "\n", "")
    beds.settle()
    assert len(beds.runs("ship")) == 1
    assert LOOP not in beds.read_note()


def test_without_the_link_the_task_starts_and_without_the_tag_it_does_not(
    beds: Beds,
) -> None:
    other = SHIP.replace("Ship", "Label").replace("^ship", "^label")
    beds.write_tasks(MIX, SHIP, AFTER_MIX, other, AFTER_MIX)
    beds.settle()
    assert (beds.wait("ship"), beds.wait("label")) == ("waiting", "waiting")
    note = beds.read_note()
    first = note.index(AFTER_MIX)
    note = note[:first] + note[first + len(AFTER_MIX) + 1 :]
    beds.replace_note(note.replace("Label the beds #agent", "Label the beds"))
    beds.settle()
    assert len(beds.runs("ship")) == 1
    beds.launch("mix")
    beds.end("mix")
    beds.settle()
    assert beds.runs("label") == [] and "Label the beds ^label" in beds.read_note()


def test_a_dispatcher_that_dies_at_the_release_launches_once(beds: Beds) -> None:
    """Every tick here is a new dispatcher, which only knows what is on disk."""
    _mix_and_ship(beds)
    beds.launch("mix")
    beds.end("mix")
    beds.crash_before_draft_record()
    beds.advance(SETTLE)
    with pytest.raises(CrashInjected):
        beds.tick()
    beds.settle()
    assert len(beds.runs("ship")) == 1
    assert len([row for row in beds.beads.all() if "Ship" in row.title]) == 1
    beds.launch("ship")
    beds.settle()
    assert beds.launcher.beads().count(beds.bead("ship")) == 1


def test_a_task_waits_for_one_of_another_project_and_machine(beds: Beds) -> None:
    beds.set_machines(WRITER, OTHER_HOST)
    seeds = "gh_e2e-org__seed-lab"
    beds.directory.extras.append(
        SaseProject.from_json(project_row(seeds, "Seed Lab"), "e2e")
    )
    for host in (OTHER_HOST, WRITER):
        beds.use_machine(host)
        beds.minute()  # the first reading never starts anything
    other = beds.vault / "areas" / "seed-lab.md"
    other.write_text(
        '---\ntype: "[[project]]"\nsase_project: Seed Lab\n---\n\n## Tasks\n\n'
        f"- [ ] #task Sow the seeds #agent ^sow\n  ```sase @{OTHER_HOST}\n  ```\n"
    )
    beds.write_tasks(SHIP, "  - 🪢 **LINKS:** starts after [[seed-lab#^sow]]")
    beds.settle()
    assert beds.wait("ship") == "waiting" and beds.requests() == ()

    beds.use_machine(OTHER_HOST)
    beds.settle()
    beds.launch("sow")
    beds.use_machine(WRITER)
    beds.settle()
    assert beds.wait("ship") == "waiting"

    beds.use_machine(OTHER_HOST)
    beds.end("sow")
    assert beds.runs("ship") == []
    beds.use_machine(WRITER)
    beds.minute()
    assert len(beds.runs("ship")) == 1
    beds.launch("ship")
    assert [project for project, _ in beds.launcher.submits] == [seeds, PROJECT_KEY]


def test_a_mistake_in_the_label_list_starts_nothing(beds: Beds) -> None:
    beds.bob_config = CONFIG.replace("[starts after]", "[starts after, 7]")
    beds.set_writer(WRITER)
    beds.write_tasks(SHIP, "- [ ] #task Water the beds #agent ^water")
    for _ in range(2):
        beds.advance(SETTLE)
        result = beds.tick()
        assert "agent_wait_labels" in str(result.errors)
    assert beds.requests() == ()
    beds.bob_config = CONFIG
    beds.set_writer(WRITER)
    beds.settle()
    assert len(beds.requests()) == 2
