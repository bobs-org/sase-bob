"""Links added to a task after its bead was drafted: what is added, when, and once."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.draft import run_claim, run_draft
from bob_sase.errors import BobCommandError
from bob_sase.harvest import dispatch_status, run_harvest
from bob_sase.health import _late_links_check
from bob_sase.intake import run_intake
from bob_sase.late_links import (
    CHECK_EVERY,
    CHECK_SECONDS,
    LATE_CHECK_KEY,
    WATCH_AFTER_END,
    Deadline,
    LateCheck,
    archived_address,
    load_late_check,
    run_late_check,
)
from bob_sase.ledger import Ledger, LedgerState, LinkedTarget, Request, ledger_path
from bob_sase.linked_copies import COPY_LIMIT
from bob_sase.linked_tasks import LINKED_TASK_LIMIT
from bob_sase.mirror import leaks_links
from bob_sase.sase_api import LATE_LINKS_LEAD
from bob_sase.store import MemoryUploader
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads, StoredBead
from fakes.fake_gates import FakeGates
from fakes.fake_vault import Task, tagged
from fakes.linked_world import LinkWorld

S = LedgerState
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PHASES = ("waiting", "running", "ended")


class LateWorld(LinkWorld):
    """A dispatched task whose links can still change."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.block["dispatch"] = {"enabled": True, "settle_seconds": 60}
        self.now = NOON
        self.seconds = 0.0
        self.beads = FakeBeads()
        self.uploads = MemoryUploader()
        self.ledger = Ledger.connect(path, clock=lambda: self.now, synchronous="OFF")
        self.ledger.take_baseline(())
        self.link()

    @property
    def config(self) -> BobSaseConfig:
        return parse_config(self.block, source="test")

    def peer(self, name: str = "peer", **changes: Any) -> Task:
        """A linked task that nobody asked an agent to do."""
        return super().peer(name, **({"mode": None} | changes))

    def _stage(self, **more: Any) -> dict[str, Any]:
        return {
            "ledger": self.ledger,
            "bob": self.vault,
            "directory": self,
            "config": self.config,
            **more,
        }

    def dispatch(self, phase: str = "waiting") -> StoredBead:
        """Draft and claim the bead, then move its run to ``phase``."""
        for _ in range(2):
            run_intake(**self._stage())
            self.now += timedelta(minutes=1)
        drafting = self._stage(beads=self.beads, image_uploader=self.uploads)
        for _ in range(2):
            # The second pass picks up what a crash left of the first.
            run_draft(**drafting)
            run_claim(**drafting)
        self.beads.ops.clear()
        if phase != "waiting":
            self.launch()
        if phase == "ended":
            self.end()
        return self.bead

    @property
    def request_row(self) -> Request:
        request = self.ledger.current_request("work.md#^ship")
        assert request is not None
        return request

    @property
    def bead(self) -> StoredBead:
        assert self.request_row.bead_id is not None
        return self.beads.get(self.request_row.bead_id)

    def _move(self, *states: LedgerState) -> None:
        for state in states:
            self.ledger.transition(
                self.request_row.request_id,
                expect=self.request_row.state,
                to=state,
                gate_request_id="gate",
            )

    def launch(self) -> None:
        self._move(S.GATED, S.LAUNCHING, S.LAUNCHED)
        self.vault.set_note_state(self.bead.id, "running")
        self.bead.status = "in_progress"

    def end(self, *, noticed: timedelta = timedelta()) -> None:
        """The run ends now. Its note says so ``noticed`` later."""
        self._move(S.REVIEW)
        note = self.vault.claims[self.bead.id]
        note.update(
            state="review",
            ended_at=self.now.isoformat(),
            state_since=(self.now + noticed).isoformat(),
        )
        self.bead.status = "closed"

    def check(self, *, after: timedelta = CHECK_EVERY) -> dict[str, int]:
        """The counts of the check that runs ``after`` that long."""
        self.now += after
        found = run_late_check(
            **self._stage(beads=self.beads),
            image_uploader=self.uploads,
            clock=lambda: self.seconds,
        )
        return {key: count for key, count in found.items() if count}

    @property
    def writes(self) -> int:
        """How often a bead store was opened."""
        return len(self.beads.ops)

    def linked(self) -> list[str]:
        return [link.target_id for link in self.bead.bob_links]

    def known(self) -> dict[str, tuple[str | None, str | None]]:
        rows = self.ledger.linked_targets(self.request_row.request_id)
        return {row.locator: (row.bead_id, row.file) for row in rows}


@pytest.fixture
def world(tmp_path: Path) -> Iterator[LateWorld]:
    made = LateWorld(tmp_path / "dispatch.sqlite")
    yield made
    made.ledger.close()


def _said(text: str = "More.") -> dict[str, Any]:
    """Changes that give a task one note, so it is more than a title."""
    return {"notes": [{"text": text, "depth": 1}]}


def _links(world: LateWorld, *peers: Task) -> None:
    world.link(*(("links", world.vault.target(peer)) for peer in peers))


LINK, NOTE = {"late_links": 1}, {"late_notes": 1}


# --------------------------------------------------------------------------- #
# What is added, and when
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("phase", PHASES)
def test_a_link_to_a_task_with_a_bead_is_added_at_any_time(
    world: LateWorld, phase: str
) -> None:
    bead = world.dispatch(phase)
    _links(world, world.peer(bead="sase-9"))
    assert world.check() == LINK
    assert world.linked() == ["sase-9"] and bead.late_notes == []


@pytest.mark.parametrize("phase", PHASES)
def test_a_link_to_a_task_without_a_bead_waits_for_the_run(
    world: LateWorld, phase: str
) -> None:
    bead = world.dispatch(phase)
    _links(world, world.peer("long", **_said()), world.peer("short"))
    if phase == "running":
        assert world.check() == {} and world.writes == 0
        world.end()
    assert world.check() == NOTE
    (note,) = bead.late_notes
    assert note == (
        f"{LATE_LINKS_LEAD}\n\n"
        "```text\n"
        "Other tasks, for context. They are not part of this one.\n\n"
        "this task — links to → “The long task”\n"
        "  ready · snapshot: linked-long.md\n\n"
        "this task — links to → “The short task”\n"
        "  ready\n"
        "```\n\n"
        "@attachment:linked-long.md"
    )
    assert not leaks_links(note)
    (wire,) = bead.late_files
    assert (wire["name"], wire["visibility"]) == ("linked-long.md", "private")
    assert world.uploads.verify(wire)


def test_one_check_writes_links_and_the_note_together(world: LateWorld) -> None:
    world.dispatch()
    _links(world, world.peer("one", bead="sase-8"), world.peer("two"))
    assert world.check() == {**LINK, **NOTE}
    assert world.beads.ops == [("late", "gh_sase-org__sase", world.bead.id)]


def test_others_may_write_before_each_bead(world: LateWorld) -> None:
    """What they did to the request counts: a bead dropped just now gains nothing."""
    world.dispatch()
    _links(world, world.peer("one", bead="sase-8"))
    turns: list[str] = []

    @contextmanager
    def others() -> Iterator[None]:
        turns.append(world.request_row.state)
        world.ledger.annotate(
            world.request_row.request_id,
            expect=world.request_row.state,
            cancel_seen_at=world.now,
        )
        yield

    world.now += CHECK_EVERY
    run_late_check(
        **world._stage(beads=world.beads),
        image_uploader=world.uploads,
        clock=lambda: world.seconds,
        others_may_write=others,
    )
    assert len(turns) == 1 and world.beads.ops == []


@pytest.mark.parametrize("phase", PHASES)
def test_a_second_check_writes_nothing(world: LateWorld, phase: str) -> None:
    world.dispatch(phase)
    _links(world, world.peer("one", bead="sase-8"), world.peer("two", **_said()))
    world.check()
    opened = world.writes
    before = world.linked(), list(world.bead.late_notes)
    for _ in range(3):
        assert world.check() == {}
    assert world.writes == opened
    assert (world.linked(), world.bead.late_notes) == before


def test_what_the_draft_had_is_not_news(world: LateWorld) -> None:
    peers = (
        world.peer("one", bead="sase-8"),
        world.peer("two", **_said()),
        world.peer("three"),
    )
    _links(world, *peers)
    bead = world.dispatch()
    assert [wire["name"] for wire in bead.copies] == ["linked-two.md"]
    assert world.known() == {
        "peers.md#^one": ("sase-8", None),
        "peers.md#^two": (None, "linked-two.md"),
        "peers.md#^three": (None, None),
    }
    assert world.check() == {} and world.writes == 0


def test_a_task_that_gets_a_bead_later_gains_the_link_and_keeps_its_copy(
    world: LateWorld,
) -> None:
    drafted, late = world.peer("one", **_said()), world.peer("two", **_said())
    _links(world, drafted)
    bead = world.dispatch("ended")
    _links(world, drafted, late)
    assert world.check() == NOTE
    for number, task in enumerate((drafted, late), 1):
        world.vault.claimed_elsewhere(f"sase-9{number}", "private")
        task.links.append(f"agents/2026/sase-9{number}")
    _links(world, drafted, late)
    assert world.check() == {"late_links": 2}
    assert world.linked() == ["sase-91", "sase-92"]
    assert len(bead.late_notes) == len(bead.late_files) == len(bead.copies) == 1
    assert world.known() == {
        "peers.md#^one": ("sase-91", "linked-one.md"),
        "peers.md#^two": ("sase-92", "linked-two.md"),
    }
    assert world.check() == {}


def test_a_removed_link_stays_on_the_bead(world: LateWorld) -> None:
    peer = world.peer(bead="sase-9")
    _links(world, peer)
    world.dispatch()
    world.link()
    assert world.check() == {}
    assert world.linked() == ["sase-9"]
    _links(world, peer)
    assert world.check() == {} and world.writes == 0


def test_a_bead_drafted_before_this_release_gets_bead_links_only(
    world: LateWorld,
) -> None:
    _links(world, world.peer("one", bead="sase-8"), world.peer("two", **_said()))
    bead = world.dispatch()
    # What a ledger holds for a bead that schema v12 drafted without its links.
    world.ledger._conn.execute("DELETE FROM linked_targets")
    world.ledger._conn.execute("UPDATE requests SET links_recorded = 0")
    bead.bob_links = ()
    assert world.check() == LINK
    assert world.linked() == ["sase-8"] and bead.late_notes == []
    assert world.check() == {} and world.writes == 1


def test_a_link_the_draft_could_not_write_is_written_later(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    _links(world, world.peer(bead="sase-9"))
    draft = world.beads.draft

    def lose_the_link(*args: Any) -> Any:
        found = draft(*args)
        if found.created is None:
            return found
        world.beads.get(found.created.id).bob_links = ()
        return replace(found, unlinked=frozenset({"sase-9"}))

    monkeypatch.setattr(world.beads, "draft", lose_the_link)
    world.dispatch()
    assert world.check() == LINK and world.linked() == ["sase-9"]


def test_a_bead_found_after_a_crash_never_repeats_its_rows(world: LateWorld) -> None:
    _links(world, world.peer("one", bead="sase-8"), world.peer("two"))
    world.beads.crash_after_create = True
    bead = world.dispatch()
    assert not world.request_row.links_recorded and world.known() == {}
    assert world.check() == {}
    assert bead.late_notes == [] and world.linked() == ["sase-8"]


# --------------------------------------------------------------------------- #
# Which beads are watched
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("late", "seen"), [(timedelta(), True), (timedelta(seconds=1), False)]
)
@pytest.mark.parametrize("noticed", [timedelta(), timedelta(hours=5)])
def test_a_bead_is_watched_for_three_days_after_its_run(
    world: LateWorld, late: timedelta, seen: bool, noticed: timedelta
) -> None:
    world.dispatch("running")
    world.end(noticed=noticed)
    _links(world, world.peer(bead="sase-9"))
    assert world.check(after=WATCH_AFTER_END + late) == (LINK if seen else {})


def test_an_old_run_is_settled_without_asking_bob_for_its_end(world: LateWorld) -> None:
    world.dispatch("ended")
    world.check(after=WATCH_AFTER_END + timedelta(hours=1))
    assert ("show", world.bead.id) not in world.vault.calls


def test_a_long_run_is_watched_until_it_ends(world: LateWorld) -> None:
    world.dispatch("running")
    _links(world, world.peer(bead="sase-9"))
    assert world.check(after=timedelta(days=30)) == LINK


def test_a_worker_that_claimed_the_task_is_running_all_along(world: LateWorld) -> None:
    bead = world.dispatch()
    world.ledger._conn.execute("UPDATE requests SET claim_source = 'skill'")
    _links(world, world.peer("one", bead="sase-8"), world.peer("two"))
    assert world.check() == LINK and bead.late_notes == []


def test_a_bead_already_taken_by_an_agent_gets_no_note(world: LateWorld) -> None:
    """A launch claims the bead before the ledger hears of the run."""
    bead = world.dispatch()
    bead.status = "in_progress"
    _links(world, world.peer("one", bead="sase-8"), world.peer("two"))
    assert world.check() == LINK and bead.late_notes == []
    assert "peers.md#^two" not in world.known()
    world.launch()
    world.end()
    assert world.check() == NOTE


@pytest.mark.parametrize("where", ["card", "ledger"])
def test_a_dropped_request_is_left_alone(world: LateWorld, where: str) -> None:
    world.dispatch()
    if where == "card":
        world.vault.set_note_state(world.bead.id, "dropped")
    else:
        world._move(S.DROPPED)
    _links(world, world.peer(bead="sase-9"))
    assert world.check() == {} and world.writes == 0


def test_a_task_that_may_be_canceled_waits_until_it_reopens(world: LateWorld) -> None:
    world.dispatch("running")
    _links(world, world.peer(bead="sase-9"))
    row = world.request_row
    world.ledger.annotate(row.request_id, expect=row.state, cancel_seen_at=world.now)
    assert world.check() == {} and world.writes == 0
    world.ledger.annotate(row.request_id, expect=row.state, cancel_seen_at=None)
    assert world.check() == LINK


def test_a_card_of_another_bead_is_not_followed(world: LateWorld) -> None:
    world.dispatch()
    world.vault.claims[world.bead.id]["bead"] = "sase-77"
    _links(world, world.peer(bead="sase-9"))
    assert world.check() == {} and world.writes == 0


@pytest.mark.parametrize("intake", ["off", "tripped"])
def test_the_check_runs_whether_intake_does_or_not(
    world: LateWorld, intake: str
) -> None:
    world.dispatch()
    world.block["dispatch"]["enabled"] = intake != "off"
    if intake == "tripped":
        world.ledger.trip("paused")
    _links(world, world.peer(bead="sase-9"))
    assert _harvest(world)["late_links"] == 1


def test_the_switch_turns_the_check_off(world: LateWorld) -> None:
    world.dispatch()
    _links(world, world.peer(bead="sase-9"))
    world.block["linked_tasks"] = {"enabled": False}
    calls = len(world.vault.calls)
    assert world.check() == {}
    assert len(world.vault.calls) == calls and load_late_check(world.ledger) is None


def test_links_from_before_the_switch_came_on_are_not_news(world: LateWorld) -> None:
    _links(world, world.peer("one", bead="sase-8"), world.peer("two"))
    world.block["linked_tasks"] = {"enabled": False}
    world.dispatch()
    del world.block["linked_tasks"]
    assert world.check() == LINK and world.bead.late_notes == []


# --------------------------------------------------------------------------- #
# Archived tasks
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("address", ["current", "stale", "stale path"])
def test_an_archived_task_is_still_read(world: LateWorld, address: str) -> None:
    """Bob moves the card's address along with the task, but it has missed some."""
    world.dispatch("ended")
    _links(world, world.peer(bead="sase-9"))
    world.vault.archive(world.holder)
    card = world.vault.claims[world.bead.id]
    card["task"] = {
        "current": "[[work_done#^ship]]",
        "stale": "[[work#^ship]]",
        "stale path": "work.md#^ship",
    }[address]
    assert world.check() == LINK


def test_a_task_that_is_gone_is_no_failure(world: LateWorld) -> None:
    world.dispatch("ended")
    world.vault.notes["work.md"].remove(world.holder)
    assert world.check() == {}
    done = load_late_check(world.ledger)
    assert done is not None and done.finished_at is not None and done.watched == 0


@pytest.mark.parametrize("how", ["archived", "moved"])
def test_a_linked_task_is_the_same_one_after_it_moves(
    world: LateWorld, how: str
) -> None:
    bead_less, with_bead = (
        world.peer("one", **_said()),
        world.peer("two", bead="sase-8"),
    )
    _links(world, bead_less, with_bead)
    world.dispatch("ended")
    if how == "archived":
        homes = [world.vault.archive(task) for task in (bead_less, with_bead)]
        assert homes == ["done/peers_done.md#^one", "done/peers_done.md#^two"]
    else:
        world.vault.notes["peers.md"].clear()
        world.vault.add("other.md", bead_less, with_bead, project="sase")
        homes = ["other.md#^one", "other.md#^two"]
    _links(world, bead_less, with_bead)
    assert world.check() == {} and world.writes == 0
    assert world.known() == {
        homes[0]: (None, "linked-one.md"),
        homes[1]: ("sase-8", None),
    }


def test_another_task_with_the_same_block_id_is_news(world: LateWorld) -> None:
    first = world.peer("twin", **_said())
    _links(world, first)
    bead = world.dispatch()
    second = world.peer("twin", path="other.md", **_said("Something else."))
    _links(world, first, second)
    assert world.check() == NOTE
    # The bead has a file of that name already.
    assert [wire["name"] for wire in bead.late_files] == ["linked-twin-2.md"]


@pytest.mark.parametrize(
    ("address", "archived"),
    [
        ("[[work#^ship]]", "[[work_done#^ship]]"),
        ("[[work#^ship|the task]]", "[[work_done#^ship]]"),
        ("work.md#^ship", "[[work_done#^ship]]"),
        ("work#^ship", "[[work_done#^ship]]"),
        ("[[areas/work#^ship]]", "done/areas/work_done.md#^ship"),
        ("areas/work.md#^ship", "done/areas/work_done.md#^ship"),
        ("[[work_done#^ship]]", None),
        ("done/areas/work_done.md#^ship", None),
        ("work.md@0a1b2c3d", None),
        ("[[work]]", None),
        ("", None),
    ],
)
def test_where_an_archived_task_is_looked_for(
    address: str, archived: str | None
) -> None:
    assert archived_address(address) == archived


# --------------------------------------------------------------------------- #
# Privacy and limits
# --------------------------------------------------------------------------- #


def test_a_private_task_never_reaches_a_public_bead(world: LateWorld) -> None:
    world.public = {"sase"}
    bead = world.dispatch("ended")
    _links(
        world,
        world.peer("hush", project="bob-cli", path="secret.md", **_said()),
        world.peer("hidden", bead="bob-cli-7", project="bob-cli", path="secret.md"),
        world.peer("quiet", bead="sase-8"),
        world.peer("open", bead="sase-9", audience="public"),
    )
    assert world.check() == LINK
    assert world.linked() == ["sase-9"] and bead.late_notes == []
    opened = world.writes
    assert world.check() == {} and world.writes == opened


def test_a_private_reservation_adds_nothing_to_a_store_gone_public(
    world: LateWorld,
) -> None:
    world.dispatch("ended")
    world.public = {"sase"}
    _links(world, world.peer("one", bead="sase-8"), world.peer("two"))
    assert world.check() == {"late_failed": 2} and world.writes == 0


def test_a_public_store_needs_its_owners_leave(world: LateWorld) -> None:
    world.public = {"sase"}
    world.dispatch("ended")
    _links(world, world.peer(bead="sase-9", audience="public"))
    world.block["allow_public"] = False
    assert world.check() == {} and world.writes == 0


def test_a_bead_carries_eight_copies_in_all(world: LateWorld) -> None:
    peers = [world.peer(f"p{n}", **_said()) for n in range(COPY_LIMIT + 2)]
    _links(world, *peers[:3])
    bead = world.dispatch()
    _links(world, *peers)
    assert world.check() == NOTE
    assert len(bead.copies) + len(bead.late_files) == COPY_LIMIT
    assert bead.late_notes[0].count("not copied") == 2


def test_a_bead_has_twenty_linked_tasks_in_all(world: LateWorld) -> None:
    peers = [world.peer(f"p{n}") for n in range(LINKED_TASK_LIMIT + 5)]
    _links(world, *peers[:18])
    world.dispatch()
    _links(world, *peers)
    assert world.check() == NOTE
    assert world.bead.late_notes[0].count("this task —") == 2
    assert world.check() == {} and len(world.known()) == LINKED_TASK_LIMIT


def test_a_copy_that_does_not_arrive_leaves_its_row(world: LateWorld) -> None:
    bead = world.dispatch()
    _links(world, world.peer(**_said()))
    world.uploads.fail_uploads = 1
    assert world.check() == NOTE
    assert "ready · not copied" in bead.late_notes[0] and bead.late_files == []


# --------------------------------------------------------------------------- #
# The hourly pass
# --------------------------------------------------------------------------- #


def test_the_check_runs_once_an_hour(world: LateWorld) -> None:
    world.dispatch()
    assert world.check() == {}
    _links(world, world.peer(bead="sase-9"))
    calls = len(world.vault.calls)
    minute = timedelta(minutes=1)
    assert world.check(after=CHECK_EVERY - minute) == {}
    assert len(world.vault.calls) == calls
    assert world.check(after=minute) == LINK


def test_a_failed_write_is_tried_again(world: LateWorld) -> None:
    bead = world.dispatch()
    _links(world, world.peer("one", bead="sase-8"), world.peer("two", **_said()))
    world.beads.fail_ops = True
    assert world.check() == {"late_failed": 2}
    assert world.known() == {} and bead.late_notes == []
    world.beads.fail_ops = False
    assert world.check() == {**LINK, **NOTE}
    assert world.check() == {}


def test_a_note_written_before_a_crash_is_not_written_twice(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    bead = world.dispatch()
    _links(world, world.peer("one", bead="sase-8"), world.peer("two", **_said()))
    remember = world.ledger.record_linked_targets
    monkeypatch.setattr(world.ledger, "record_linked_targets", _broken)
    world.check()
    assert len(bead.late_notes) == 1 and world.known() == {}
    monkeypatch.setattr(world.ledger, "record_linked_targets", remember)
    assert world.check() == {}
    assert len(bead.late_notes) == 1 and world.linked() == ["sase-8"]
    assert set(world.known()) == {"peers.md#^one", "peers.md#^two"}


def _broken(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("no luck today")


class Crowd:
    """Several watched beads, and a bob whose reads each take ``cost`` seconds."""

    def __init__(self, world: LateWorld, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.cost = 0.0
        self.tasks = [world.holder]
        for name in ("second", "third"):
            task = tagged(f"Do the {name}", block_id=name)
            world.vault.add("work.md", task)
            self.tasks.append(task)
        world.dispatch()
        kept = world.vault.request_for_task

        def slow(locator: str) -> Any:
            world.seconds += self.cost
            return kept(locator)

        monkeypatch.setattr(world.vault, "request_for_task", slow)

    def link_each(self) -> None:
        for number, task in enumerate(self.tasks):
            peer = self.world.peer(f"peer{number}", bead=f"sase-9{number}")
            self.world.holder = task
            self.world.link(("links", self.world.vault.target(peer)))

    def tick(self) -> dict[str, int]:
        return self.world.check(after=timedelta(minutes=1))


def test_a_pass_that_runs_out_of_time_goes_on_next_tick(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    crowd = Crowd(world, monkeypatch)
    crowd.link_each()
    # Each bead takes two reads: its task, and the one linked task.
    crowd.cost = CHECK_SECONDS / 2 - 1
    seen = [crowd.tick() for _ in range(3)]
    assert seen == [LINK, LINK, LINK]
    assert crowd.tick() == {}
    done = load_late_check(world.ledger)
    assert done is not None and done.finished_at is not None
    assert (done.watched, done.links, done.failed) == (3, 3, 0)


def test_a_tick_stops_in_time_even_with_nothing_to_add(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    crowd = Crowd(world, monkeypatch)
    crowd.cost = CHECK_SECONDS
    for watched in (1, 2, 3):
        crowd.tick()
        check = load_late_check(world.ledger)
        assert check is not None and check.watched == watched
        assert (check.finished_at is not None) == (watched == 3)


def test_a_slow_task_never_keeps_the_others_waiting(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    crowd = Crowd(world, monkeypatch)
    crowd.link_each()
    crowd.cost = CHECK_SECONDS * 2
    for _ in range(3):
        crowd.tick()
    done = load_late_check(world.ledger)
    assert done is not None and done.finished_at is not None and done.watched == 3


def test_a_bead_cut_short_is_read_again_before_anything_is_written(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    crowd = Crowd(world, monkeypatch)
    crowd.link_each()
    crowd.cost = CHECK_SECONDS / 3 - 1
    crowd.tick()
    # The second bead's linked task was read just as the time ran out.
    assert [bool(bead.bob_links) for bead in world.beads.all()] == [True, False, False]
    crowd.cost = 0.0
    assert crowd.tick() == {"late_links": 2}


def test_bob_being_away_does_not_use_up_the_hour(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.dispatch()
    _links(world, world.peer(bead="sase-9"))
    kept = world.vault.list_agents
    monkeypatch.setattr(world.vault, "list_agents", _away)
    assert world.check() == {"deferred": 1}
    monkeypatch.setattr(world.vault, "list_agents", kept)
    assert world.check(after=timedelta(minutes=1)) == LINK


def _check(world: LateWorld, seconds: float, **options: Any) -> dict[str, int]:
    """One check in a tick that has ``seconds`` left."""
    found = run_late_check(
        **world._stage(beads=world.beads),
        image_uploader=world.uploads,
        clock=lambda: world.seconds,
        within=Deadline(seconds, lambda: world.seconds),
        **options,
    )
    return {key: count for key, count in found.items() if count}


def test_the_tick_cuts_the_check_short_however_long_the_list_took(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    Crowd(world, monkeypatch).link_each()
    kept = world.vault.list_agents

    def slow() -> Any:
        world.seconds += CHECK_SECONDS + 5
        return kept()

    monkeypatch.setattr(world.vault, "list_agents", slow)
    world.now += CHECK_EVERY
    assert _check(world, CHECK_SECONDS + 1) == {}
    check = load_late_check(world.ledger)
    assert check is not None and check.finished_at is None and check.watched == 0
    assert all(row.links_checked_at is None for row in world.ledger.requests())
    assert _check(world, 1000) == {"late_links": 3}


def test_a_wait_for_the_lock_that_takes_all_the_time_marks_no_bead(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    Crowd(world, monkeypatch).link_each()
    turns: list[int] = []

    @contextmanager
    def others() -> Iterator[None]:
        turns.append(len(turns))
        yield
        if len(turns) == 2:
            world.seconds += CHECK_SECONDS

    world.now += CHECK_EVERY
    assert _check(world, 1000, others_may_write=others) == LINK
    checked = [row.links_checked_at for row in world.ledger.requests()]
    assert [at is not None for at in checked] == [True, False, False]
    check = load_late_check(world.ledger)
    assert check is not None and check.finished_at is None
    assert _check(world, 1000) == {"late_links": 2}
    done = load_late_check(world.ledger)
    assert done is not None and done.finished_at is not None and done.watched == 3


def test_harvest_starts_the_check_only_with_room_for_it(world: LateWorld) -> None:
    world.dispatch()
    _links(world, world.peer(bead="sase-9"))
    world.now += CHECK_EVERY
    assert _harvest(world, CHECK_SECONDS - 1)["deferred"] == 1
    assert load_late_check(world.ledger) is None and world.linked() == []
    begun = LateCheck(world.now, watched=1)
    world.ledger.set_meta(LATE_CHECK_KEY, json.dumps(begun.to_json()))
    assert _harvest(world, CHECK_SECONDS - 1)["deferred"] == 1
    assert load_late_check(world.ledger) == begun
    assert _harvest(world, CHECK_SECONDS + 60)["late_links"] == 1
    # Now nothing is due, so nothing is put off.
    assert _harvest(world, CHECK_SECONDS - 1).get("deferred", 0) == 0


def _away(*_args: Any) -> Any:
    raise BobCommandError("bob timed out", argv=("agents",), returncode=None)


def test_one_unreadable_task_leaves_the_others_alone(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    crowd = Crowd(world, monkeypatch)
    crowd.link_each()
    kept = world.vault.request_for_task

    def picky(locator: str) -> Any:
        return _away() if locator.endswith("#^second") else kept(locator)

    monkeypatch.setattr(world.vault, "request_for_task", picky)
    assert world.check() == {"late_links": 2, "late_failed": 1}


# --------------------------------------------------------------------------- #
# Harvest and doctor
# --------------------------------------------------------------------------- #


def _harvest(world: LateWorld, seconds: float | None = None) -> dict[str, int]:
    """One harvest, in a tick that has ``seconds`` left."""
    deadline = None if seconds is None else Deadline(seconds, lambda: world.seconds)
    return dict(
        run_harvest(
            **world._stage(beads=world.beads),
            gates=FakeGates(),
            agents=FakeAgents(),
            notifier=FakeNotifier(),
            image_uploader=world.uploads,
            deadline=deadline,
        )
    )


def test_trouble_in_the_check_never_reaches_the_tick(
    world: LateWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bob_sase import harvest

    world.dispatch()
    monkeypatch.setattr(harvest, "run_late_check", _broken)
    assert _harvest(world)["late_failed"] == 1


def _doctor(last: LateCheck | None, **block: Any) -> tuple[str, str, str | None]:
    found = _late_links_check(parse_config(block, source="test"), last)
    assert found.id == "dispatch.late_links"
    return found.status, found.summary, found.hint


def test_doctor_reports_the_last_check() -> None:
    assert _doctor(None)[0] == "ok" and "yet" in _doctor(None)[1]
    done = LateCheck(NOON, NOON, watched=24, links=2, notes=1)
    assert _doctor(done) == (
        "ok",
        "late links checked 2026-12-15 17:00 UTC: 24 beads watched, "
        "2 links and 1 note added, 0 failed",
        None,
    )
    status, summary, hint = _doctor(LateCheck(NOON, watched=1, links=1, failed=3))
    assert status == "warn" and "tries again" in str(hint)
    assert "check under way since" in summary and "3 failed" in summary
    assert "off" in _doctor(done, linked_tasks={"enabled": False})[1]


def test_status_reads_the_last_check_from_the_ledger(tmp_path: Path) -> None:
    config = parse_config({}, source="test")
    assert dispatch_status(config).to_json()["late_links"] is None
    ledger = Ledger.connect(ledger_path(), synchronous="OFF")
    done = LateCheck(NOON, NOON, 5, 4, 3, 2)
    ledger.set_meta(LATE_CHECK_KEY, json.dumps(done.to_json()))
    assert load_late_check(ledger) == done
    assert dispatch_status(config).late_links == done
    for broken in ("", "[]", "{}", '{"started_at": 7, "finished_at": null}'):
        ledger.set_meta(LATE_CHECK_KEY, broken)
        assert load_late_check(ledger) is None
    ledger.close()


def test_the_ledger_keeps_no_title(world: LateWorld) -> None:
    _links(world, world.peer("one", **_said("Hush")))
    world.dispatch()
    peer = world.peer("two", **_said("Quiet"))
    _links(world, peer)
    world.check()
    dump = "\n".join(world.ledger._conn.iterdump())
    assert LinkedTarget("peers.md#^two").block_id in dump
    for secret in ("The one task", "The two task", "Hush", "Quiet"):
        assert secret not in dump


def test_a_task_inside_a_late_copy_can_still_become_a_direct_link(
    world: LateWorld,
) -> None:
    from fakes.fake_vault import link_mirror

    bead = world.dispatch()
    first = world.peer("plant")
    further = world.peer("dig", **_said())
    bound = world.peer("soil", bead="design-9")
    link_mirror(
        first,
        ("depends-on", world.vault.target(further)),
        ("links", world.vault.target(bound)),
    )
    _links(world, first)
    assert world.check() == NOTE
    (copy,) = world.copies()
    assert "§1 · The dig task" in copy.data.decode()
    assert "bead:design-9" in copy.data.decode()
    assert bead.late_files[0]["sha256"] == copy.sha256
    assert world.linked() == []
    assert world.known() == {"peers.md#^plant": (None, "linked-plant.md")}
    _links(world, first, further)
    assert world.check() == NOTE
    assert [file["name"] for file in bead.late_files] == [
        "linked-plant.md",
        "linked-dig.md",
    ]
    assert world.known()["peers.md#^dig"] == (None, "linked-dig.md")


def test_a_stale_bead_link_cannot_interrupt_a_running_agent(world: LateWorld) -> None:
    bead = world.dispatch("running")
    peer = world.peer("changed", bead="sase-9", **_said())
    _links(world, peer, world.peer("other", bead="sase-8"))
    peer.links.clear()  # The task changed after Bob read the referring task.
    assert world.check() == LINK
    assert world.linked() == ["sase-8"]
    assert not bead.late_notes and not bead.late_files
    world.end()
    assert world.check() == NOTE
    assert world.known()["peers.md#^changed"] == (None, "linked-changed.md")
    assert world.check() == {} and len(bead.late_notes) == 1


def test_a_stale_bead_link_cannot_duplicate_a_copy(world: LateWorld) -> None:
    peer = world.peer("changed", **_said())
    _links(world, peer)
    bead = world.dispatch()
    world.vault.claimed_elsewhere("sase-9", "private")
    peer.links.append("agents/2026/sase-9")
    _links(world, peer, world.peer("new", **_said()))
    peer.links.clear()
    assert world.check() == NOTE
    assert [wire["name"] for wire in bead.late_files] == ["linked-new.md"]
    assert "changed" not in bead.late_notes[0]


@pytest.mark.parametrize("phase", PHASES)
def test_report_added_once_outside_a_run(
    world: LateWorld,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    from bob_sase.linked_section import REPORT_RULE
    from fakes.reports import FACTS, note, report, resolver

    calls = resolver(monkeypatch, world)
    bead = world.dispatch(phase)
    world.link(text=[note()])
    if phase == "running":
        assert world.check() == {} and not calls
        world.end()
    assert world.check() == NOTE
    (added,) = bead.late_notes
    assert FACTS in added and added.endswith("```\n\n" + REPORT_RULE)
    world.link(("links", world.vault.target(world.peer(), report=report())))
    assert world.check() == {}
    assert len(calls) == 1 and len(world.known()) == 1


def test_own_reports_never_trigger_a_late_note(
    world: LateWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fakes.reports import note, resolver

    calls = resolver(monkeypatch, world)
    bead = world.dispatch("ended")
    world.link(
        ("linked-from", note(agent=f"research.{bead.id}.final")),
        ("linked-from", note("dale", agent=None, captured=world.now.isoformat())),
    )
    assert world.check() == {} and not calls and world.writes == 0


@pytest.mark.parametrize("visibility", ["private", "unknown", "public"])
def test_plan_visibility_applies_to_drafts_files_and_late_report_rows(
    world: LateWorld,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    visibility: str,
) -> None:
    from bob_sase import sase_api
    from bob_sase.linked_section import PLAN_RULE
    from bob_sase.sase_client import SaseRepo
    from fakes.fake_vault import link_mirror
    from fakes.reports import FACTS, repo, report, resolver

    world.public.add("sase")
    key = "gh_sase-org__sase"
    ref = "plan:202612/greenhouse.md"
    plans = SaseRepo("sase", key, "plans", "sidecar", None, {"visibility": visibility})
    resolver(monkeypatch, world, repo(), plans)
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda bead: {key})
    monkeypatch.setattr(sase_api.RunReads, "approved_plan_refs", lambda *args: (ref,))
    peer = world.peer("guide", bead="sase-8", audience="public")
    root = world.peer("root")
    link_mirror(root, ("links", world.vault.target(peer)))
    _links(world, peer, root)
    bead = world.dispatch("running")
    assert PLAN_RULE in bead.description
    assert "bead:sase-8" in bead.fields["linked_tasks"]
    assert (ref in bead.fields["linked_tasks"]) == (visibility == "public")
    (copy,) = world.copies()
    assert "bead:sase-8" in copy.data.decode() and ref.encode() not in copy.data
    assert bead.copies[0]["sha256"] == copy.sha256

    reading = world.peer("read", bead="sase-9", audience="public")
    world.link(("links", world.vault.target(reading, report=report())))
    assert world.check() == {} and world.writes == 0
    world.end()
    assert world.check() == LINK | NOTE
    (note,) = bead.late_notes
    assert f"{FACTS} · bead:sase-9" in note
    assert (ref in note) == (visibility == "public")
    assert ref not in caplog.text
    if visibility != "public":
        assert "greenhouse" not in repr(bead) + repr(world.known())
    assert world.check() == {}


@pytest.mark.parametrize("sections", [True, False])
def test_reading_rule_only_once_in_both_draft_forms(
    world: LateWorld,
    monkeypatch: pytest.MonkeyPatch,
    sections: bool,
) -> None:
    from bob_sase.linked_section import REPORT_RULE
    from fakes.reports import FACTS, note, repo, report, resolver

    monkeypatch.setattr(
        "bob_sase.sase_api.task_type_sections_available", lambda: sections
    )
    resolver(monkeypatch, world, repo(), repo("dale"))
    reading = world.peer("read", **_said())
    world.link(("links", world.vault.target(reading, report=report())), text=[note()])
    bead = world.dispatch()
    assert bead.description.count(REPORT_RULE) == 1
    if sections:
        assert f"{FACTS} · snapshot: linked-read.md" in bead.fields["linked_tasks"]
    else:
        assert FACTS in bead.description and bead.description.endswith(
            REPORT_RULE + "\n"
        )
    world.link(text=[note(), note("dale")])
    assert world.check() == NOTE
    (added,) = bead.late_notes
    assert "report in dale" in added and FACTS not in added and REPORT_RULE not in added
    assert world.check() == {}


def test_no_private_report_words_anywhere_on_a_public_draft(
    world: LateWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bob_sase.linked_section import REPORT_RULE
    from fakes.reports import PATH, TITLE, note, repo, report, resolver

    world.public.add(world.project)
    resolver(monkeypatch, world, repo(visibility="private"))
    target = world.vault.target(world.peer(), display=TITLE, report=report())
    world.link(("links", target), text=[target, {**note(), "display": TITLE}])
    bead = world.dispatch()
    assert "1 linked task is private" in bead.fields["linked_tasks"]
    for secret in (TITLE, PATH, REPORT_RULE):
        assert secret not in "\n".join(
            [bead.title, bead.description, *bead.fields.values()]
        )
    assert world.check() == {} and not bead.copies


def test_preview_prefers_ledger_and_redo_keeps_earlier_work(
    world: LateWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from bob_sase.linked_reports import Authors
    from bob_sase.linked_tasks import task_links
    from fakes.reports import note

    bead = world.dispatch()
    world.link(text=[note(agent=bead.id)])
    world.vault.claims[bead.id]["bead"] = "atlas-9"
    line = world.request()
    finder = world.finder(ledger=world.ledger)
    assert not task_links(line, authors=finder.preview_authors(line))
    redo = replace(
        world.request_row,
        bead_id="atlas-9",
        mode="research",
        worker_agent="helper",
        lead_agent="study.final",
    )
    authors = Authors.for_request(redo)
    assert task_links(line, authors=authors)
    assert all(authors.includes(n) for n in ("helper", "study.final", "study.image"))


def test_preview_after_a_logged_run_names_its_report(world: LateWorld) -> None:
    from bob_sase.linked_tasks import task_links
    from fakes.reports import note

    bead = world.dispatch("ended")
    world.link(text=[note(agent=bead.id)])
    finder = world.finder(ledger=world.ledger)
    line = world.request()
    assert not task_links(line, authors=finder.preview_authors(line))
    world.vault.file_run(world.holder, bead.id)
    # The ledger still has the old run. The next bead shows what it wrote.
    line = world.request()
    assert line.logged_runs and not line.link_stems
    assert task_links(line, authors=finder.preview_authors(line))


def test_a_run_starting_during_the_write_defers_only_the_report_note(
    world: LateWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fakes.reports import FACTS, report, resolver

    resolver(monkeypatch, world)
    bead = world.dispatch()
    reading = world.peer(bead="sase-8")
    world.link(("links", world.vault.target(reading, report=report())))
    # The store sees the launch before the ledger or agent note does.
    bead.status = "in_progress"
    assert world.check() == LINK
    assert not bead.late_notes
    world.launch()
    assert world.check() == {}
    world.end()
    assert world.check() == NOTE
    assert FACTS in bead.late_notes[0] and "bead:sase-8" in bead.late_notes[0]
    assert world.check() == {}
    assert len(bead.late_notes) == 1 and world.linked() == ["sase-8"]
