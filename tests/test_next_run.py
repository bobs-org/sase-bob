"""The next run on a task: it waits for a logged one, starts, and knows the last one.

The first half runs whole ticks, a minute apart, because each rule here is about what
one stage sees of another. The second half reads one previous run at a time.
"""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase import sase_api
from bob_sase.commands import _held_lines, _print_scan
from bob_sase.draft import PREVIOUS_LEAD_IN
from bob_sase.errors import BobCommandError
from bob_sase.harvest import dispatch_status
from bob_sase.launch_gate import GateOutcome
from bob_sase.ledger import Ledger, LedgerState, Request
from bob_sase.mirror import leaks_links
from bob_sase.models import AgentRequest, LoggedEvidence, LoggedRun, TaskWait
from bob_sase.previous_run import PreviousRun, find_previous_run
from bob_sase.sase_api import NEXT_RUN_REASON
from bob_sase.scan import scan
from bob_sase.tick import INTAKE, Stage, default_stages
from bob_sase.visibility import StoreVisibility
from fakes.fake_vault import FakeVault, Task, present_block, tagged, waits_on
from fakes.tick_world import BEAD, BOB_CLI, World

S = LedgerState
NEXT = "bob-cli-2"
DEV = "gh_bbugyi200__dev"
DEV_BEAD = "dev-1"
RETURNED = {
    "outcome": "partial",
    "summary": "Found the leak",
    "verify": "just test",
    "evidence": [
        {
            "text": "commit abc1234",
            "link": {
                "status": "linked",
                "url": "https://github.com/o/r/commit/abc1234",
                "label": "abc1234",
                "project": "bob-cli",
            },
        },
        {"text": "a hand-written item", "link": None},
    ],
}
QUOTE = (
    f"Bead: {BEAD}\n"
    "Outcome: partial\n"
    "Summary: Found the leak\n"
    "Check: just test\n"
    "Evidence:\n"
    "- commit abc1234 <https://github.com/o/r/commit/abc1234>\n"
    "- a hand-written item"
)


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setattr(sase_api, "task_updates_available", lambda: True)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _over(world: World, state: LedgerState = S.REVIEW) -> None:
    """The first run ended and returned something. Its card is still on the line."""
    world.running()
    world.finish_agent()
    ledger = world.ledger()
    try:
        ledger.transition(world.request.request_id, expect=S.LAUNCHED, to=state)
    finally:
        ledger.close()
    world.vault.set_note_state(BEAD, str(state))
    world.vault.claims[BEAD]["returned"] = RETURNED
    world.bead.status, world.bead.resolution = "closed", "done"


def _other_machine(world: World, bead: str = BEAD, **facts: Any) -> Task:
    """A task whose last run is of a machine that this ledger knows nothing of."""
    world.tick()
    (task,) = world.vault.add("bob.md", tagged("Water the plants", mode=None))
    world.vault.file_run(
        task,
        bead,
        **{"dispatch_host": "apollo", "returned": RETURNED, "visibility": "private"}
        | facts,
    )
    return task


def _tag(world: World, task: Task | None = None, *, ticks: int = 2) -> None:
    (task or world.task).mode = "agent"
    for _ in range(ticks):
        world.tick()


def _last(world: World) -> Request:
    return world.requests[-1]


# --------------------------------------------------------------------------- #
# Hold
# --------------------------------------------------------------------------- #


def test_a_tag_added_after_the_run_settled_starts(world: World) -> None:
    _over(world)
    world.vault.file_run(world.task, BEAD, settled=False)
    world.tick()
    assert world.vault.claims[BEAD]["log_settled_at"]
    _tag(world)
    request = _last(world)
    assert (request.generation, request.bead_id) == (2, NEXT)
    assert request.state is S.GATED
    assert world.task.links == [f"agents/2026/{NEXT}"]
    bead = world.beads.get(NEXT)
    assert bead.derives_from == BEAD
    assert bead.links == [("derives-from", BEAD, NEXT_RUN_REASON)]
    assert bead.fields["previous_run"] == QUOTE
    assert PREVIOUS_LEAD_IN in bead.description
    assert "Found the leak" not in bead.description
    assert "requested_changes" not in bead.fields


def test_a_tag_added_before_the_run_settled_waits_for_it(world: World) -> None:
    _over(world)
    # Its agent is still at work, and nothing can stop it for now.
    world.agents.seed(BEAD, is_live=True, artifacts_dir=world.artifacts)
    world.vault.file_run(world.task, BEAD, settled=False)
    _tag(world, ticks=4)
    task = world.task
    assert len(world.requests) == 1 and world.beads.creates() == 1
    assert (task.mode, task.row, task.links) == ("agent", None, [])
    status = dispatch_status(world.config)
    assert status.waits == {"stopping": 1}
    assert status.stopping == ((BEAD, "athena"),)

    world.finish_agent()
    world.tick()  # The same pass settles the run and lets the tag go on.
    assert _last(world).generation == 2
    world.tick()
    assert world.beads.get(NEXT).derives_from == BEAD


def test_a_run_of_a_machine_that_is_off_holds_for_as_long_as_it_takes(
    world: World,
) -> None:
    task = _other_machine(world)
    note = world.vault.claims[BEAD]
    settled = note.pop("log_settled_at")
    _tag(world, ticks=6)
    assert world.requests == [] and task.mode == "agent" and task.row is None
    writes = len(world.vault.writes())
    world.tick()
    assert len(world.vault.writes()) == writes

    note["log_settled_at"] = settled
    world.tick()
    assert world.requests[0].generation == 1


def test_a_wait_for_the_last_run_becomes_one_for_another_task(world: World) -> None:
    task = _other_machine(world)
    settled = world.vault.claims[BEAD].pop("log_settled_at")
    world.vault.wait_labels = ("AFTER",)
    task.waits_for = [waits_on("waiting", "not_done")]
    _tag(world, ticks=3)

    def reason() -> str | None:
        ledger = world.ledger()
        try:
            (obs,) = ledger.observations(S.ANCHORED)
            return obs.wait_state
        finally:
            ledger.close()

    assert reason() == "stopping"
    world.vault.claims[BEAD]["log_settled_at"] = settled
    world.tick()
    assert reason() == "waiting"


def test_a_tag_that_goes_away_while_it_waits_starts_nothing(world: World) -> None:
    task = _other_machine(world)
    note = world.vault.claims[BEAD]
    settled = note.pop("log_settled_at")
    _tag(world, ticks=3)
    task.mode = None
    world.tick()
    note["log_settled_at"] = settled
    for _ in range(3):
        world.tick()
    assert world.requests == []


def test_a_run_whose_log_entry_is_gone_still_holds_but_unlocks_nothing(
    world: World,
) -> None:
    _over(world)
    world.agents.seed(BEAD, is_live=True, artifacts_dir=world.artifacts)
    world.vault.file_run(world.task, BEAD, settled=False)
    world.task.lost_entries.add(BEAD)
    _tag(world, ticks=3)
    assert len(world.requests) == 1 and world.task.row is None

    world.finish_agent()
    world.tick()
    world.task.logged.clear()  # bob lists it no more once it is settled
    world.tick()
    assert len(world.requests) == 1
    assert world.task.row is not None
    assert "keep its 🤖 link or log the run" in world.task.row


def test_a_run_logged_after_intake_took_the_tag_holds_the_draft(world: World) -> None:
    task = _other_machine(world)
    world.vault.claims[BEAD].pop("log_settled_at")
    task.logged.clear()
    task.mode = "agent"

    def log(_ctx: Any) -> dict[str, int]:
        task.logged = [BEAD]
        return {}

    world.tick()
    stages = list(default_stages())
    stages.insert(stages.index(INTAKE) + 1, Stage("-", log, False))
    world.tick(stages=stages)
    assert world.request.state is S.RESERVED and world.beads.creates() == 0
    world.tick()
    assert world.beads.creates() == 0 and world.request.state is S.RESERVED
    world.vault.claims[BEAD]["log_settled_at"] = "2026-12-24T18:00:00+00:00"
    world.tick()
    assert world.request.bead_id == "bob-cli-1"


# --------------------------------------------------------------------------- #
# Accept
# --------------------------------------------------------------------------- #


def test_a_tag_without_link_or_log_is_refused(world: World) -> None:
    _over(world)
    world.task.links.clear()
    _tag(world)
    assert len(world.requests) == 1
    assert world.task.row == (
        "⚠️ AGENT: this request already ran · keep its 🤖 link or log the run, or "
        "remove the tag"
    )
    world.vault.file_run(world.task, BEAD)
    world.tick()
    world.tick()
    assert world.task.row is None and _last(world).generation == 2


def test_the_log_of_an_older_run_does_not_stand_for_the_last_one(world: World) -> None:
    _over(world)
    world.task.links.clear()
    world.vault.file_run(world.task, "bob-cli-0", visibility="private")
    _tag(world)
    assert len(world.requests) == 1
    assert world.task.row is not None and "already ran" in world.task.row


def test_an_older_bob_keeps_the_rule_of_the_link(world: World) -> None:
    _over(world)
    world.vault.log_facts = False
    world.vault.file_run(world.task, BEAD, settled=False)
    _tag(world, ticks=3)
    assert len(world.requests) == 1
    assert world.task.row is not None and "already ran" in world.task.row

    world.task.links.append(f"agents/2026/{BEAD}")
    world.tick()
    world.tick()
    assert _last(world).generation == 2
    assert world.beads.get(NEXT).derives_from == BEAD


# --------------------------------------------------------------------------- #
# Link and quote
# --------------------------------------------------------------------------- #


def test_a_run_that_kept_the_old_link_derives_and_quotes_too(world: World) -> None:
    _over(world)
    _tag(world)
    bead = world.beads.get(NEXT)
    assert bead.links == [("derives-from", BEAD, NEXT_RUN_REASON)]
    assert bead.fields["previous_run"] == QUOTE


def test_the_next_run_of_another_machine_derives_and_quotes(world: World) -> None:
    task = _other_machine(world, "bob-cli-9")
    _tag(world, task)
    request = world.request
    assert request.generation == 1  # This ledger never saw the first run.
    assert request.bead_id is not None
    bead = world.beads.get(request.bead_id)
    assert bead.derives_from == "bob-cli-9"
    assert bead.fields["previous_run"] == QUOTE.replace(BEAD, "bob-cli-9")


def test_the_next_run_in_another_project_derives_from_the_first(world: World) -> None:
    _over(world)
    world.vault.file_run(world.task, BEAD, settled=False)
    world.tick()
    world.vault.chains["bob.md"][0]["sase_project"] = "dev"
    _tag(world)
    assert _last(world).bead_id == DEV_BEAD
    assert [bead.id for bead in world.beads.stores[DEV]] == [DEV_BEAD]
    bead = world.beads.get(DEV_BEAD)
    assert bead.derives_from == BEAD and bead.fields["previous_run"] == QUOTE


@pytest.mark.parametrize("sections", [True, False])
@pytest.mark.parametrize("logged", [True, False])
@pytest.mark.parametrize("was", ["private", "unknown", None, "public"])
def test_a_public_bead_shows_only_a_public_run(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    was: str | None,
    logged: bool,
    sections: bool,
) -> None:
    monkeypatch.setattr(sase_api, "task_type_sections_available", lambda: sections)
    world.block["allow_public"] = True
    world.directory.audience = "public"
    task = _other_machine(world, "secret-7", visibility=was)
    if not logged:
        task.logged.clear()
        task.links.append("agents/2026/secret-7")
    _tag(world, task)
    # It launches either way.
    assert world.request.state is S.GATED and world.request.bead_id == BEAD
    bead = world.bead
    shown = f"{bead.description}\n{bead.fields}\n{bead.links}\n{bead.title}"
    assert ("secret-7" in shown) is (was == "public")
    assert ("Found the leak" in shown) is (was == "public")
    assert bead.derives_from == ("secret-7" if was == "public" else None)
    assert ("previous run" in shown.lower()) is (was == "public")


def test_research_then_a_plan_then_direct_are_three_linked_beads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Not every sase here has the macro installed.
    monkeypatch.setattr(
        "bob_sase.enforcement.detect_research_swarm_macro", lambda: True
    )
    world.block |= {
        "enforcement": {"enabled": True},
        "modes": {"plan": True, "research": True},
    }
    blocks = [present_block("#research_swarm\n"), present_block("#plan\n"), None]
    world.tick()
    (task,) = world.vault.add("bob.md", tagged("Pick an editor", mode=None))
    for number, block in enumerate(blocks, start=1):
        task.sase_block = block
        _tag(world, task)
        bead = f"bob-cli-{number}"
        assert _last(world).bead_id == bead
        world.vault.claims[bead]["returned"] = {**RETURNED, "summary": f"Run {number}"}
        world.sase.rounds[bead] = 1
        world.vault.file_run(task, bead, settled=False)
        world.tick()
        assert world.vault.claims[bead]["log_settled_at"]
    assert [row.mode for row in world.requests] == ["research", "plan", "direct"]
    beads = world.beads.stores[BOB_CLI]
    assert [bead.derives_from for bead in beads] == [None, "bob-cli-1", "bob-cli-2"]
    assert "previous_run" not in beads[0].fields
    for number, bead in enumerate(beads[1:], start=1):
        assert f"Summary: Run {number}\n" in bead.fields["previous_run"]


@pytest.mark.parametrize("lost", ["ledger", "link"])
@pytest.mark.parametrize("sections", [True, False])
def test_a_retry_after_a_crash_finishes_the_same_bead(
    world: World, monkeypatch: pytest.MonkeyPatch, lost: str, sections: bool
) -> None:
    monkeypatch.setattr(sase_api, "task_type_sections_available", lambda: sections)
    task = _other_machine(world, "bob-cli-9")
    world.beads.crash_after_create = True
    task.mode = "agent"
    for _ in range(3):
        world.tick(clean=False)
        if world.beads.creates():
            break
    (bead,) = world.beads.all()
    if world.requests[0].state is S.RESERVED and lost == "link":
        bead.derives_from = None
        bead.links.clear()
    # The old run's note changes meanwhile. The bead keeps the quote it has.
    before = (bead.description, dict(bead.fields))
    world.vault.claims["bob-cli-9"]["returned"] = {**RETURNED, "summary": "Other"}
    world.tick()
    world.tick()
    assert world.beads.all() == [bead] and world.request.bead_id == bead.id
    assert world.request.state is S.GATED
    assert bead.links == [("derives-from", "bob-cli-9", NEXT_RUN_REASON)]
    assert (bead.description, bead.fields) == before


def test_without_sections_the_description_quotes_the_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sase_api, "task_type_sections_available", lambda: False)
    task = _other_machine(world, "bob-cli-9")
    _tag(world, task)
    bead = world.bead
    assert "previous_run" not in bead.fields
    assert "Previous run (how the last run on this task ended" in bead.description
    assert "Summary: Found the leak" in bead.description
    assert PREVIOUS_LEAD_IN not in bead.description


def test_the_first_run_on_a_task_says_nothing_of_another(world: World) -> None:
    world.gated()
    assert world.bead.derives_from is None and world.bead.links == []
    assert "previous_run" not in world.bead.fields
    assert "revious" not in world.bead.description


# --------------------------------------------------------------------------- #
# What people see
# --------------------------------------------------------------------------- #


def _stopping(world: World) -> None:
    _other_machine(world)
    world.vault.claims[BEAD].pop("log_settled_at")
    _tag(world, ticks=3)


def test_scan_status_and_preview_name_the_run_and_its_machine(world: World) -> None:
    _stopping(world)
    waiting = f"waiting for {BEAD} to stop on apollo"
    assert dispatch_status(world.config).to_json()["waits"] == {
        "total": 1,
        "by_state": {"stopping": 1},
        "stopping": [{"agent": BEAD, "machine": "apollo"}],
    }
    request = world.vault.request_for_task("bob.md#^water-the-plants")
    report = scan(
        [request],
        projects=world.directory.projects(),
        config=world.config,
        visibility=lambda _project: StoreVisibility("o/r", "private", "gh"),
    )
    (item,) = report.items
    assert item.waiting and item.to_json()["stopping"] == [
        {"agent": BEAD, "machine": "apollo"}
    ]
    out = io.StringIO()
    _print_scan(report, out)
    assert f"⧗ {waiting}\n" in out.getvalue()
    # Both waits show while both hold, the task's own first.
    both = replace(
        request, waits_for=(TaskWait.from_json(waits_on("waiting", "not_done"), "w"),)
    )
    first, second = _held_lines(both)
    assert first == f"⧗ {waiting}" and second.startswith("⧗ after ")


# --------------------------------------------------------------------------- #
# One previous run
# --------------------------------------------------------------------------- #


def _run(**facts: Any) -> LoggedRun:
    wire = {
        "stem": "bob-cli-7",
        "agent": "bob-cli-7",
        "bead": "bob-cli-7",
        "visibility": "private",
        "owner": "athena",
        "logged_at": "2026-12-24T17:30:00+00:00",
        "log_settled_at": "2026-12-24T18:00:00+00:00",
        "logged_state": "review",
        "evidence": [],
    }
    return LoggedRun.from_json({**wire, **facts}, "run")


def test_a_logged_run_reads_what_bob_says() -> None:
    run = _run(evidence=RETURNED["evidence"], outcome="done", entry=False)
    assert run.is_settled and not run.entry
    assert run.evidence == (
        LoggedEvidence(
            "commit abc1234", "https://github.com/o/r/commit/abc1234", "linked"
        ),
        LoggedEvidence("a hand-written item"),
    )
    assert not _run(log_settled_at=None).is_settled
    assert _run(agent=None, bead=None).agent == "bob-cli-7"


@pytest.mark.parametrize(
    ("facts", "text"),
    [
        ({"bead": None, "logged_state": None}, None),
        ({}, "Bead: bob-cli-7\nOutcome: none (review)"),
        (
            {"logged_state": "needs_you", "summary": " Two\nlines "},
            "Bead: bob-cli-7\nOutcome: none (needs you)\nSummary: Two lines",
        ),
        ({"outcome": "done"}, "Bead: bob-cli-7\nOutcome: done"),
    ],
)
def test_what_a_run_shows_of_itself(facts: dict[str, Any], text: str | None) -> None:
    assert PreviousRun.of_logged(_run(**facts)).render() == text


@pytest.mark.parametrize(
    "raw",
    [
        "See [[Secret note|this]] for more",
        "Read [the doc](https://example.com/private) first",
        "At https://example.com/x?token=abc now",
        "![[pic.png]] shows it",
        "file:///home/me/x and obsidian://open?vault=bob",
    ],
)
def test_a_quote_never_trips_the_check_for_leaks(raw: str) -> None:
    run = PreviousRun.of_logged(
        _run(summary=raw, verify=raw, evidence=[{"text": raw, "link": None}])
    )
    quoted = run.render()
    assert quoted is not None
    for line in quoted.splitlines():
        assert not leaks_links(line), line


def test_a_public_bead_keeps_only_links_into_the_runs_own_project() -> None:
    items = [
        {"text": f"item {status}", "link": {"status": status, "url": f"https://x/{n}"}}
        for n, status in enumerate(("linked", "external", "foreign"))
    ]
    run = PreviousRun.of_logged(_run(visibility="public", evidence=items))
    shown = run.for_bead("public")
    assert shown is not None
    assert [item.url for item in shown.evidence] == ["https://x/0", None, None]
    assert run.for_bead("private") is run
    assert PreviousRun.of_logged(_run()).for_bead("public") is None


def _line(vault: FakeVault, task: Task) -> AgentRequest:
    task.block_id = "t"
    return vault.request_for_task("bob.md#^t")


def test_the_run_on_the_line_is_newer_than_the_logged_ones(tmp_path: Path) -> None:
    vault = FakeVault()
    (task,) = vault.add("bob.md", tagged("Water"))
    for bead in ("run-1", "run-2"):
        vault.file_run(task, bead, visibility="private")
    ledger = Ledger.connect(tmp_path / "d.sqlite")
    try:

        def find(**options: Any) -> str | None:
            found = find_previous_run(
                _line(vault, task), bob=vault, ledger=ledger, **options
            )
            return found.bead_id if found else None

        assert find() == "run-2"
        assert find(own_bead="run-2") == "run-1"
        vault.claimed_elsewhere("run-3", "private")
        vault.claims["run-3"]["task"] = "bob.md#^t"
        task.links = ["agents/2026/run-3"]
        assert find() == "run-3"
        assert find(own_bead="run-3") == "run-2"
        # A note that is gone leaves what the ledger knows of its run: nothing here.
        task.links = ["agents/2026/run-4"]
        assert find() is None
        task.links = []
        task.logged = []
        vault.claims["run-1"]["task"] = "bob.md#^t"
        assert find() is None and find(claimed="run-1") == "run-1"
    finally:
        ledger.close()


def test_a_bob_that_is_busy_is_asked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = FakeVault()
    (task,) = vault.add("bob.md", tagged("Water", links=["agents/2026/run-1"]))

    def busy(_stem: str) -> Any:
        raise vault._error("show", "lock_busy", "busy", exit=1)

    monkeypatch.setattr(vault, "show_agent", busy)
    ledger = Ledger.connect(tmp_path / "d.sqlite")
    try:
        with pytest.raises(BobCommandError):
            find_previous_run(_line(vault, task), bob=vault, ledger=ledger)
    finally:
        ledger.close()


# --------------------------------------------------------------------------- #
# A new task with the block ID of one that has left
# --------------------------------------------------------------------------- #

OLD_PLACE = "bob.md#^water-the-plants"
ARCHIVED = "done/bob_done.md#^water-the-plants"


def _archive(world: World) -> Task:
    """``bob task archive``: the done task leaves, and its agent note follows it."""
    task = world.task
    world.vault.claims[BEAD]["task"] = world.vault.archive(task)
    task.closed = True
    return task


def _move(world: World, path: str = "garden.md") -> Task:
    """``bob task move``: the same for an open task, to another live note."""
    task = world.task
    world.vault.notes["bob.md"].remove(task)
    world.vault.add(path, task)
    world.vault.claims[BEAD]["task"] = world.vault.locator(path, task)
    return task


def _reuse(world: World, *, ticks: int = 2, **changes: Any) -> Task:
    """A new tagged task in the old place, with the old task's block ID."""
    (task,) = world.vault.add(
        "bob.md",
        tagged("Water them again", **{"block_id": "water-the-plants"} | changes),
    )
    for _ in range(ticks):
        world.tick()
    return task


def _of(world: World, bead: str) -> Request:
    (found,) = [row for row in world.requests if row.bead_id == bead]
    return found


def _assert_own_run(world: World, task: Task) -> None:
    """The new task got a first run that knows nothing of the old one."""
    request = _of(world, NEXT)
    assert request.anchor == world.vault.locator("bob.md", task)
    assert (request.generation, request.state) == (1, S.GATED)
    assert task.row is None and task.links == [f"agents/2026/{NEXT}"]
    bead = world.beads.get(NEXT)
    assert bead.derives_from is None and "previous_run" not in bead.fields


def _assert_refused(world: World, task: Task) -> None:
    assert [row.bead_id for row in world.requests] == [BEAD]
    assert world.request.anchor == OLD_PLACE
    assert task.row is not None and "already ran" in task.row
    assert task.mode == "agent" and world.beads.creates() == 1


def test_a_new_task_may_reuse_the_id_of_an_archived_one(world: World) -> None:
    _over(world)
    _archive(world)
    world.tick()
    task = _reuse(world)
    _assert_own_run(world, task)
    old = _of(world, BEAD)
    assert (old.anchor, old.block_id) == (ARCHIVED, "water-the-plants")
    assert (old.residence, old.generation) == ("done/bob_done.md", 1)
    assert old.state is S.REVIEW


def test_every_earlier_run_of_the_archived_task_goes_with_it(world: World) -> None:
    _over(world)
    _tag(world)
    second = _last(world)
    ledger = world.ledger()
    try:
        ledger.transition(second.request_id, expect=S.GATED, to=S.DROPPED)
    finally:
        ledger.close()
    task = world.task
    world.vault.claims[NEXT]["task"] = world.vault.archive(task)
    task.closed = True
    new = _reuse(world)
    assert [(_of(world, bead).anchor) for bead in (BEAD, NEXT)] == [ARCHIVED] * 2
    third = _of(world, "bob-cli-3")
    assert (third.anchor, third.generation) == (OLD_PLACE, 1)
    assert new.links == ["agents/2026/bob-cli-3"]


@pytest.mark.parametrize("live", [True, False])
def test_an_agent_still_at_work_goes_on_with_the_moved_task(
    world: World, live: bool
) -> None:
    world.block["live_updates"] = {"enabled": live}
    world.running()
    _move(world)
    task = _reuse(world)
    _assert_own_run(world, task)
    assert _of(world, BEAD).anchor == "garden.md#^water-the-plants"

    # An edit to the new task is none of the old bead's business.
    before = (world.bead.title, world.bead.description, dict(world.bead.fields))
    task.title = "Water them twice"
    for _ in range(4):
        world.tick()
    assert (world.bead.title, world.bead.description, world.bead.fields) == before
    world.finish_agent()
    world.tick()
    assert _of(world, BEAD).state in (S.REVIEW, S.REVIEW_THIN)
    assert world.vault.note(BEAD)[0] in ("review", "review_thin")


def test_a_tag_that_came_back_on_a_new_task_settles_afresh(world: World) -> None:
    """Intake never saw the old tag gone, so it still has it with the old run."""
    world.gated()
    moved = _move(world)
    task = _reuse(world, ticks=1)
    assert task.mode == "agent" and task.links == []
    assert moved.links == [f"agents/2026/{BEAD}"]
    world.tick()
    _assert_own_run(world, task)
    old = _of(world, BEAD)
    assert (old.anchor, old.state) == ("garden.md#^water-the-plants", S.GATED)

    assert world.answer() == GateOutcome("ok", "launched 1")
    launched = _of(world, BEAD)
    assert launched.state in (S.LAUNCHING, S.LAUNCHED)
    assert _of(world, NEXT).state is S.GATED


@pytest.mark.parametrize("verb", ["show_agent", "request_for_task"])
def test_a_busy_bob_never_binds_a_returned_tag_to_the_old_run(
    world: World, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    world.gated()
    _move(world)
    with monkeypatch.context() as busy:
        _busy(world, busy, verb)
        task = _reuse(world, ticks=3)
        assert (task.mode, task.links, task.row) == ("agent", [], None)
        assert len(world.requests) == 1
    world.tick()
    world.tick()
    _assert_own_run(world, task)


def _busy(world: World, patch: pytest.MonkeyPatch, verb: str) -> None:
    """Bob cannot read the old run's note, or its task at its new place, for now."""
    original = getattr(world.vault, verb)

    def read(key: str) -> Any:
        if key == BEAD or not key.startswith("bob.md"):
            raise world.vault._error(verb, "lock_busy", "busy", exit=1)
        return original(key)

    patch.setattr(world.vault, verb, read)


@pytest.mark.parametrize("verb", ["show_agent", "request_for_task"])
def test_an_error_that_can_pass_writes_no_row(
    world: World, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    _over(world)
    _archive(world)
    world.tick()
    with monkeypatch.context() as busy:
        _busy(world, busy, verb)
        task = _reuse(world, ticks=3)
        assert (task.mode, task.row) == ("agent", None)
        assert len(world.requests) == 1
    world.tick()
    _assert_own_run(world, task)


def test_bob_may_mint_the_freed_id_itself(world: World) -> None:
    _over(world)
    _archive(world)
    world.tick()
    (task,) = world.vault.add("bob.md", tagged("Water the plants"))
    world.tick()
    world.tick()
    assert task.block_id == "water-the-plants"
    _assert_own_run(world, task)


def test_an_identical_line_without_an_id_is_new_once_the_run_is_elsewhere(
    world: World,
) -> None:
    world.running()
    _move(world)
    (task,) = world.vault.add("bob.md", tagged("Water the plants"))
    world.tick()
    world.tick()
    _assert_own_run(world, task)
    assert _of(world, BEAD).state is S.LAUNCHED


def test_an_identical_line_without_an_id_waits_while_the_run_has_no_other_home(
    world: World,
) -> None:
    world.running()
    world.vault.notes["bob.md"].clear()
    (task,) = world.vault.add("bob.md", tagged("Water the plants"))
    for _ in range(3):
        world.tick()
    assert len(world.requests) == 1
    assert (task.mode, task.block_id, task.links) == ("agent", None, [])


def test_the_rows_get_the_id_that_the_archive_gave_the_task(world: World) -> None:
    _over(world)
    old = world.task
    old.block_id = "water-the-plants-2"
    world.vault.claims[BEAD]["task"] = world.vault.archive(old)
    old.closed = True
    _assert_own_run(world, _reuse(world))
    row = _of(world, BEAD)
    assert (row.anchor, row.block_id) == (f"{ARCHIVED}-2", "water-the-plants-2")


def test_a_logged_run_of_the_archived_task_proves_the_move_too(world: World) -> None:
    _over(world)
    world.vault.file_run(world.task, BEAD)
    _archive(world)
    _assert_own_run(world, _reuse(world))
    assert _of(world, BEAD).anchor == ARCHIVED


@pytest.mark.parametrize(
    "case",
    [
        "no note",
        "still here",
        "no link",
        "lost entry",
        "other request",
        "other bead",
        "damaged note",
        "task gone",
        "ambiguous task",
        "no id",
    ],
)
def test_without_proof_the_tag_stays_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _over(world)
    old = world.task
    if case == "lost entry":
        world.vault.file_run(old, BEAD)
        old.lost_entries.add(BEAD)
    _archive(world)
    note = world.vault.claims[BEAD]
    if case == "no note":
        del world.vault.claims[BEAD]
    elif case == "still here":
        note["task"] = OLD_PLACE
    elif case == "no link":
        old.links.clear()
    elif case == "other request":
        note["request"] = "another"
    elif case == "other bead":
        note["bead"] = "bob-cli-9"
    elif case == "task gone":
        world.vault.notes["done/bob_done.md"].clear()
    elif case == "no id":
        old.block_id = None
        note["task"] = world.vault.locator("done/bob_done.md", old)
    elif case in ("damaged note", "ambiguous task"):
        verb, code = {
            "damaged note": ("show_agent", "agent_note_damaged"),
            "ambiguous task": ("request_for_task", "ambiguous_task"),
        }[case]
        original = getattr(world.vault, verb)

        def read(key: str) -> Any:
            if key in (BEAD, ARCHIVED):
                raise world.vault._error(verb, code, "unclear")
            return original(key)

        monkeypatch.setattr(world.vault, verb, read)
    _assert_refused(world, _reuse(world, ticks=3))


def test_a_new_place_with_runs_of_its_own_keeps_the_tag_refused(world: World) -> None:
    _over(world)
    _archive(world)
    ledger = world.ledger()
    try:
        ledger.reserve_attached(
            anchor=ARCHIVED,
            block_id="water-the-plants",
            residence="done/bob_done.md",
            intent_digest="x",
            destination=world.request.destination,
            visibility="private",
            claim_source="cli",
            worker_agent="w",
            worker_run="r",
        )
    finally:
        ledger.close()
    task = _reuse(world, ticks=3)
    assert _of(world, BEAD).anchor == OLD_PLACE and len(world.requests) == 2
    assert task.row is not None and "already ran" in task.row
    assert task.mode == "agent" and world.beads.creates() == 1


def test_a_line_with_an_earlier_link_may_be_a_copy_of_the_old_task(
    world: World,
) -> None:
    _over(world)
    _tag(world)
    ledger = world.ledger()
    try:
        ledger.transition(_last(world).request_id, expect=S.GATED, to=S.DROPPED)
    finally:
        ledger.close()
    old = world.task
    world.vault.claims[NEXT]["task"] = world.vault.archive(old)
    old.closed = True
    task = _reuse(world, ticks=3, links=[f"agents/2026/{BEAD}"])
    assert {row.anchor for row in world.requests} == {OLD_PLACE}
    assert len(world.requests) == 2
    assert task.row is not None and "already ran" in task.row


def test_a_normal_re_tag_asks_bob_nothing_more(world: World) -> None:
    _over(world)
    world.task.mode = "agent"
    world.tick()
    before = len(world.vault.calls)
    stages = [stage for stage in default_stages() if stage is INTAKE]
    world.tick(stages=stages)
    assert _last(world).generation == 2
    assert "show" not in {call[0] for call in world.vault.calls[before:]}
