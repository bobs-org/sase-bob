"""Dispatch intake: observe, settle, baseline, qualify, rows, anchor, reserve."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.enforcement import (
    EnforcementSupport,
    ModeCapabilities,
    PlanSupport,
)
from bob_sase.errors import BobContractError
from bob_sase.intake import (
    CHANGED,
    Intake,
    IntakeReport,
    NotWriterError,
    Qualified,
    SaseDirectory,
    refusal_row,
    retag_refusal,
    row_text,
    run_intake,
)
from bob_sase.ledger import Ledger, LedgerState, ObservedLine, new_york_day
from bob_sase.ledger.rows import PICKS
from bob_sase.models import AgentRequest
from bob_sase.sase_client import SaseProject
from bob_sase.scan import Destination, Refusal
from bob_sase.visibility import StoreVisibility
from fakes.fake_vault import (
    FakeVault,
    Task,
    calls_of,
    invalid_block,
    present_block,
    strip_tag,
    tagged,
    told,
    untellable,
    waits_on,
)
from fakes.mail import MAIL_WORDS, RECIPES, gmail_task, leaked, recipe_analyzer
from fakes.sase_data import PROJECTS

S = LedgerState
#: 2026-12-15 12:00 New York (EST).
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")
UNKNOWN = StoreVisibility(None, "unknown", "none", "`gh` is not installed")
NOT_OPEN = "bead store visibility unknown"


class Clock:
    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class Directory:
    """Every fixture project, each with a 🔒 store unless told otherwise."""

    def __init__(self) -> None:
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]
        self.stores: dict[str, StoreVisibility] = {}

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return self.stores.get(project.name, PRIVATE)


class Harness:
    """A ledger, a fake vault, and a settable config, ticked by hand."""

    def __init__(self, path: Path, clock: Clock) -> None:
        self.path = path
        self.clock = clock
        self.vault = FakeVault()
        self.directory = Directory()
        self.block: dict[str, Any] = {
            "dispatch": {"enabled": True, "settle_seconds": 60},
        }
        self.analyzer: Any | None = None
        self.beads: Any | None = None
        self.ledger = self.open()
        self.baselined = False

    def open(self) -> Ledger:
        return Ledger.connect(self.path, clock=self.clock, synchronous="OFF")

    def restart(self) -> None:
        self.ledger.close()
        self.ledger = self.open()

    @property
    def config(self) -> BobSaseConfig:
        return parse_config(self.block, source="test")

    def tick(self, *, advance: float = 60) -> IntakeReport:
        """Advance the clock, then run one intake pass."""
        self.clock.advance(seconds=advance)
        return run_intake(
            ledger=self.ledger,
            bob=self.vault,
            directory=self.directory,
            config=self.config,
            analyzer=self.analyzer,
            beads=self.beads,
        )

    def start(self) -> IntakeReport:
        """The first intake ever: takes the baseline."""
        report = self.tick(advance=0)
        assert report.baseline_taken
        return report

    def settle(self) -> IntakeReport:
        """Two ticks: a first sighting, then the settling one."""
        self.tick()
        return self.tick()

    def obs(self, state: LedgerState | None = None) -> list[Any]:
        found = self.ledger.observations(*(() if state is None else (state,)))
        return list(found)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def h(tmp_path: Path, clock: Clock) -> Iterator[Harness]:
    harness = Harness(tmp_path / "dispatch.sqlite", clock)
    yield harness
    harness.ledger.close()


# --------------------------------------------------------------------------- #
# Observe, settle, baseline
# --------------------------------------------------------------------------- #


def test_first_enable_baselines_every_tag_and_fires_none(h: Harness) -> None:
    h.vault.add("bob.md", tagged("Old one"), tagged("Old two"))
    report = h.start()
    assert report.as_counts()["baselined"] == 2
    assert h.ledger.baseline_taken_at() is not None
    for _ in range(3):
        later = h.tick()
        assert later.as_counts()["tagged"] == 2
    assert h.vault.writes() == []
    assert h.obs() == []
    assert h.ledger.requests() == ()


def test_a_baselined_tag_fires_only_after_it_goes_away_and_returns(
    h: Harness,
) -> None:
    (task,) = h.vault.add("bob.md", tagged("Old one"))
    h.start()
    h.tick()
    assert h.obs() == []
    task.mode = None  # untagged for one tick
    h.tick()
    assert h.ledger.baseline() == ()
    task.mode = "agent"  # tagged again
    h.tick()
    assert [o.state for o in h.obs()] == [S.OBSERVED]
    report = h.tick()
    assert report.as_counts()["reserved"] == 1
    assert task.block_id == "old-one"


def test_a_new_tag_settles_on_its_second_sighting(h: Harness) -> None:
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water the plants"))
    first = h.tick()
    assert first.as_counts()["settled"] == 0
    assert [o.state for o in h.obs()] == [S.OBSERVED]
    assert h.vault.writes() == []
    second = h.tick()
    counts = second.as_counts()
    assert counts["settled"] == 1
    assert counts["anchored"] == 1
    assert counts["reserved"] == 1
    (request,) = h.ledger.requests()
    assert request.state is S.RESERVED
    assert request.anchor == "bob.md#^water-the-plants"
    assert request.destination.name == "bob-cli"
    assert request.generation == 1
    assert task.row is None
    # Later sightings keep the line handed to its request: no new writes.
    writes = len(h.vault.writes())
    h.tick()
    assert len(h.vault.writes()) == writes
    assert [o.state for o in h.obs()] == [S.RESERVED]


def test_a_tag_settles_in_ten_seconds_once_the_vault_has_synced(h: Harness) -> None:
    h.block["dispatch"].pop("settle_seconds")
    h.start()
    h.vault.synced_at = h.clock.now
    h.vault.add("bob.md", tagged("Water the plants"))
    h.tick(advance=5)
    assert h.tick(advance=10).as_counts()["settled"] == 0  # no sync since
    h.vault.synced_at = h.clock.now
    assert h.tick(advance=1).as_counts()["reserved"] == 1


def test_a_tag_came_with_the_last_sync_that_had_news(h: Harness) -> None:
    h.start()
    h.vault.news_at = came = h.clock.now + timedelta(seconds=20)
    h.vault.add("bob.md", tagged("Water the plants"))
    h.tick()
    h.vault.news_at = h.clock.now + timedelta(seconds=5)  # news about something else
    h.tick()
    (request,) = h.ledger.requests()
    assert request.tag_arrived_at == came
    assert request.created_at - came == timedelta(seconds=100)


@pytest.mark.parametrize("known", ["no news", "older news", "intake was off"])
def test_a_tag_whose_arrival_is_unknown_came_when_it_was_seen(
    h: Harness, known: str
) -> None:
    h.start()
    if known == "older news":
        h.vault.news_at = h.clock.now - timedelta(seconds=5)
    h.vault.add("bob.md", tagged("Water the plants"))
    if known == "intake was off":
        h.vault.news_at = h.clock.now + timedelta(seconds=1)
        h.clock.advance(hours=2)
    h.tick()
    (obs,) = h.obs()
    assert obs.arrived_at == h.clock.now


def test_settle_needs_settle_seconds_between_sightings(h: Harness) -> None:
    h.block["dispatch"]["settle_seconds"] = 120
    h.start()
    h.vault.add("bob.md", tagged("Slow"))
    h.tick()
    assert h.tick().as_counts()["settled"] == 0  # 60 s after the first
    assert h.tick().as_counts()["settled"] == 1  # 120 s after the first


def test_an_edit_restarts_the_settle_clock(h: Harness) -> None:
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Draft"))
    h.tick()
    task.title = "Draft, edited"
    assert h.tick().as_counts()["settled"] == 0
    assert h.tick().as_counts()["reserved"] == 1


def test_an_old_bob_without_identity_fields_refuses_intake(h: Harness) -> None:
    h.start()
    h.vault.add("bob.md", tagged("Water"))
    original = h.vault.requests

    def old_requests() -> Any:
        report = original()
        stripped = [
            AgentRequest.from_json(
                {
                    k: v
                    for k, v in r.raw.items()
                    if k not in ("occurrence", "note_revision", "intent_digest")
                }
            )
            for r in report.requests
        ]
        return type(report)(1, tuple(stripped))

    h.vault.requests = old_requests  # type: ignore[method-assign]
    with pytest.raises(BobContractError, match="intent_digest"):
        h.tick()


def test_missing_plan_capability_defers_without_anchor_or_debit(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bob_sase.enforcement as enforcement

    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"plan": True}
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Plan", sase_block=present_block("#plan\n")))
    monkeypatch.setattr(
        enforcement,
        "detect_mode_capabilities",
        lambda **_kwargs: ModeCapabilities(
            enforcement=EnforcementSupport(True, True), plan=PlanSupport(False)
        ),
    )

    report = h.settle()

    assert report.as_counts()["deferred"] == 1
    assert task.row is None
    assert calls_of(h.vault, "anchor") == []
    assert h.ledger.requests() == ()
    assert h.ledger.budget_used(new_york_day(h.clock.now)) == 0


# --------------------------------------------------------------------------- #
# Waiting for another task
# --------------------------------------------------------------------------- #

RUNNING = waits_on("waiting", "agent_active")
LANDED = waits_on("finished", "landed")


@pytest.fixture
def w(h: Harness) -> Harness:
    """Intake on a bob whose ``starts after`` links keep an agent waiting."""
    h.vault.wait_labels = ("starts after",)
    h.start()
    return h


def _held(h: Harness, *waits: dict[str, Any]) -> Task:
    """A tag that intake has read twice and found waiting."""
    (task,) = h.vault.add("bob.md", tagged("Ship it", waits_for=list(waits)))
    assert h.settle().as_counts()["waiting"] == 1
    return task


def test_a_waiting_tag_is_anchored_once_and_then_left_alone(w: Harness) -> None:
    task = _held(w, RUNNING)
    (obs,) = w.obs()
    assert (obs.state, obs.reason) == (S.ANCHORED, "waits:waiting")
    assert task.block_id == "ship-it" and task.row is None
    assert w.ledger.requests() == ()
    assert w.ledger.budget_used(new_york_day(w.clock.now)) == 0
    asked = len(w.vault.calls)
    for _ in range(3):
        report = w.tick()
        assert +report.counts == {"tagged": 1, "waiting": 1}
    # One reading of the vault per tick, and not one question or write more.
    assert w.vault.calls[asked:] == [("vault-sync", "status"), ("requests",)] * 3
    (later,) = w.obs()
    assert (later.reason, later.arrived_at) == (obs.reason, obs.arrived_at)


def test_a_waiting_tag_starts_once_when_every_wait_is_finished(w: Harness) -> None:
    task = _held(w, RUNNING, waits_on("not_started", "no_agent"))
    task.waits_for[0] = LANDED
    assert w.tick().as_counts()["waiting"] == 1
    task.waits_for[1] = waits_on("finished", "done_by_hand")
    counts = w.tick().as_counts()
    assert (counts["waiting"], counts["reserved"]) == (0, 1)
    (request,) = w.ledger.requests()
    assert request.anchor == "bob.md#^ship-it"
    # It could not start before now, so the wait does not count as a slow start.
    assert request.tag_arrived_at == w.clock.now
    w.tick()
    assert len(w.ledger.requests()) == 1
    assert len(calls_of(w.vault, "anchor")) == 1


def test_a_tag_whose_waits_are_finished_starts_like_any_other(w: Harness) -> None:
    w.vault.add("bob.md", tagged("Ship it", waits_for=[LANDED]), tagged("Alone"))
    counts = w.settle().as_counts()
    assert (counts["waiting"], counts["reserved"]) == (0, 2)
    assert {r.tag_arrived_at for r in w.ledger.requests()} == {
        w.clock.now - timedelta(seconds=60)
    }


def test_a_wait_keeps_the_code_of_its_most_urgent_link(w: Harness) -> None:
    task = _held(w, RUNNING, RUNNING)
    writes = len(w.vault.writes())
    for state, verdict in (
        ("needs_you", waits_on("needs_you", "partial")),
        ("not_started", waits_on("not_started", "no_agent")),
        ("waiting", LANDED),
    ):
        task.waits_for[1] = verdict
        assert w.tick().as_counts()["waiting"] == 1
        assert [obs.reason for obs in w.obs()] == [f"waits:{state}"]
    assert len(w.vault.writes()) == writes and task.row is None


def test_a_failed_task_that_is_redone_and_lands_lets_the_next_one_start(
    w: Harness,
) -> None:
    task = _held(w, RUNNING)
    codes = []
    for verdict in (waits_on("needs_you", "agent_failed"), RUNNING, LANDED):
        task.waits_for = [verdict]
        w.tick()
        codes += [obs.reason or obs.state for obs in w.obs()]
    assert codes == ["waits:needs_you", "waits:waiting", S.RESERVED]


def test_a_wait_survives_a_restart(w: Harness) -> None:
    task = _held(w, RUNNING)
    w.restart()
    assert w.tick().as_counts()["waiting"] == 1
    task.waits_for = [LANDED]
    w.restart()
    w.tick()
    w.restart()
    w.tick()
    assert [r.generation for r in w.ledger.requests()] == [1]


@pytest.mark.parametrize("gone", ["tag", "task"])
def test_a_tag_that_goes_away_during_the_wait_starts_nothing(
    w: Harness, gone: str
) -> None:
    task = _held(w, RUNNING)
    if gone == "tag":
        task.mode = None
    else:
        task.closed = True
    assert w.tick().as_counts()["forgotten"] == 1
    task.waits_for = [LANDED]
    w.settle()
    assert w.obs() == [] and w.ledger.requests() == ()


def test_a_link_removed_during_the_wait_starts_the_task(w: Harness) -> None:
    task = _held(w, RUNNING)
    task.waits_for = []
    assert w.tick().as_counts()["reserved"] == 0  # an edit settles first
    edited = w.clock.now
    assert w.tick().as_counts()["reserved"] == 1
    assert w.ledger.requests()[0].tag_arrived_at == edited


def test_a_verdict_that_changes_after_the_start_stops_nothing(w: Harness) -> None:
    (task,) = w.vault.add("bob.md", tagged("Ship it", waits_for=[LANDED]))
    w.settle()
    # Somebody reopens the other task, or cancels it.
    for verdict in (RUNNING, waits_on("refused", "target_canceled")):
        task.waits_for = [verdict]
        counts = w.tick().as_counts()
        assert (counts["waiting"], counts["held"], counts["rows_written"]) == (0, 0, 0)
    assert [r.state for r in w.ledger.requests()] == [S.RESERVED]
    assert task.row is None


def test_a_waiting_tag_with_a_live_agent_joins_it(h: Harness) -> None:
    h.vault.wait_labels = ("starts after",)
    task = _reserve_one(h)
    task.mode = None
    h.tick()
    task.mode, task.waits_for = "agent", [RUNNING]
    counts = h.settle().as_counts()
    assert (counts["joined"], counts["waiting"]) == (1, 0)
    assert len(h.ledger.requests()) == 1


@pytest.mark.parametrize(
    ("reason", "row"),
    [
        (
            "target_canceled",
            "a task it needs first was canceled · remove that link, or link its "
            "replacement",
        ),
        (
            "loop",
            "the tasks it needs first lead back to it · remove one of those links",
        ),
        (
            "new_reason",
            "a task it needs first can never land · fix or remove that link",
        ),
    ],
)
def test_a_wait_that_can_never_end_writes_one_row(
    w: Harness, reason: str, row: str
) -> None:
    w.vault.wait_labels = ("starts after", "needs first")
    never = waits_on("refused", reason, label="needs first", title="SECRET errand")
    (task,) = w.vault.add("bob.md", tagged("Ship it", waits_for=[RUNNING, never]))
    counts = w.settle().as_counts()
    assert (counts["rows_written"], counts["waiting"]) == (1, 0)
    assert task.row == f"⚠️ AGENT: {row}"
    (obs,) = w.obs()
    assert obs.state is S.REFUSED and "SECRET" not in str(w.ledger.observations())
    writes = len(w.vault.writes())
    assert w.tick().as_counts()["rows_written"] == 0
    assert len(w.vault.writes()) == writes and w.ledger.requests() == ()


def test_a_canceled_task_that_is_reopened_turns_the_row_into_a_wait(
    w: Harness,
) -> None:
    (task,) = w.vault.add(
        "bob.md", tagged("Ship", waits_for=[waits_on("refused", "target_canceled")])
    )
    w.settle()
    assert task.row is not None
    task.waits_for = [RUNNING]
    counts = w.tick().as_counts()
    assert (counts["rows_cleared"], counts["waiting"]) == (1, 1)
    assert task.row is None
    assert [obs.reason for obs in w.obs()] == ["waits:waiting"]
    task.waits_for = [waits_on("refused", "target_canceled")]
    assert w.tick().as_counts()["rows_written"] == 1
    assert [obs.state for obs in w.obs()] == [S.REFUSED]


def test_a_mistake_in_the_task_shows_before_its_wait_is_over(w: Harness) -> None:
    w.directory.stores["bob-cli"] = UNKNOWN
    never = waits_on("refused", "loop")
    (task,) = w.vault.add("bob.md", tagged("Ship", waits_for=[RUNNING, never]))
    w.settle()
    assert task.row is not None and NOT_OPEN in task.row
    w.directory.stores.pop("bob-cli")
    w.tick()
    assert task.row is not None and "lead back to it" in task.row


def test_a_note_that_changes_while_a_waiting_tag_is_anchored_settles_again(
    w: Harness,
) -> None:
    w.vault.add("bob.md", tagged("Ship it", waits_for=[RUNNING]))
    w.tick()
    w.vault.fail_next["anchor"] = "digest_mismatch"
    assert w.tick().as_counts()["waiting"] == 0
    assert [obs.state for obs in w.obs()] == [S.OBSERVED]
    assert w.settle().as_counts()["waiting"] == 1


# --------------------------------------------------------------------------- #
# A machine that bob picks once nothing holds the task
# --------------------------------------------------------------------------- #

EXCLUDED_ROW = (
    "⚠️ AGENT: every machine has capacity_pacing off, so bob can pick none · turn it "
    "on for one in agents.machines, or name a machine in the sase block"
)


@pytest.fixture
def p(w: Harness) -> Harness:
    w.vault.machines = ("athena", "apollo")
    return w


def test_a_released_task_gets_its_machine_first_and_then_starts_once(
    p: Harness,
) -> None:
    (task,) = p.vault.add(
        "bob.md", tagged("Ship it", machine="auto", waits_for=[RUNNING])
    )
    assert p.settle().as_counts()["waiting"] == 1
    for verdict in (waits_on("needs_you", "agent_partial"), RUNNING):
        task.waits_for = [verdict]
        p.tick()
    assert calls_of(p.vault, "place") == [] and task.machine == "auto"

    task.waits_for = [LANDED]
    released = p.clock.now + timedelta(seconds=60)
    counts = p.tick().as_counts()
    assert (counts["picked"], counts["reserved"], counts["waiting"]) == (1, 0, 0)
    assert task.machine == "athena" and p.ledger.requests() == ()
    for _ in range(4):
        p.tick()
    (request,) = p.ledger.requests()
    assert request.state is S.RESERVED
    # Picking and settling are part of how long the start took.
    assert request.tag_arrived_at == released
    assert len(calls_of(p.vault, "place")) == 1


def test_a_task_that_never_waited_gets_a_block_id_and_then_its_machine(
    p: Harness,
) -> None:
    (task,) = p.vault.add("bob.md", tagged("Ship it", machine="auto"))
    assert p.settle().as_counts()["picked"] == 1
    assert (task.block_id, task.machine) == ("ship-it", "athena")
    ((_, locator, _),) = calls_of(p.vault, "place")
    assert locator == "bob.md#^ship-it"
    assert p.settle().as_counts()["reserved"] == 1


def test_a_picked_machine_other_than_this_one_takes_the_task(p: Harness) -> None:
    p.vault.pick = "apollo"
    (task,) = p.vault.add("bob.md", tagged("Ship it", machine="auto"))
    assert p.settle().as_counts()["picked"] == 1
    assert task.machine == "apollo" and calls_of(p.vault, "refuse") == []
    counts = p.tick().as_counts()
    assert (counts["foreign"], counts["forgotten"]) == (1, 1)
    assert p.obs() == [] and p.ledger.requests() == ()


def test_with_every_machine_excluded_one_row_stays_as_it_is(p: Harness) -> None:
    p.vault.pick = None
    (task,) = p.vault.add("bob.md", tagged("Ship it", machine="auto"))
    assert p.settle().as_counts()["rows_written"] == 1
    assert task.row == EXCLUDED_ROW
    rows = calls_of(p.vault, "refuse")
    for failure in (None, "lock_busy", None):
        if failure:
            p.vault.fail_next["place"] = failure
        counts = p.tick().as_counts()
        assert (counts["rows_written"], counts["rows_cleared"]) == (0, 0)
        assert [obs.state for obs in p.obs()] == [S.REFUSED]
    assert calls_of(p.vault, "refuse") == rows and task.row == EXCLUDED_ROW

    p.vault.pick = "athena"
    assert p.tick().as_counts()["picked"] == 1
    counts = p.settle().as_counts()
    assert (counts["rows_cleared"], counts["reserved"]) == (1, 1)
    assert task.row is None


@pytest.mark.parametrize(
    "code", ["note_queue_cannot_place", "task_held", "digest_mismatch", "lock_busy"]
)
def test_a_pick_that_fails_waits_for_the_next_tick(p: Harness, code: str) -> None:
    never = waits_on("refused", "loop")
    (task,) = p.vault.add("bob.md", tagged("Ship", machine="auto", waits_for=[never]))
    p.settle()
    assert task.row is not None
    task.waits_for = [waits_on("finished", "landed")]
    for cleared in (1, 0):
        p.vault.fail_next["place"] = code
        counts = p.tick().as_counts()
        assert (counts["deferred"], counts["picked"]) == (1, 0)
        # The old row is wrong by now. It goes once, and nothing takes its place.
        assert (counts["rows_cleared"], task.row) == (cleared, None)
        (obs,) = p.obs()
        assert (obs.state, obs.reason, obs.wait_state) == (S.ANCHORED, PICKS, None)
    assert p.ledger.requests() == () and task.machine == "auto"
    assert p.tick().as_counts()["picked"] == 1


def test_a_task_that_waits_again_before_its_pick_only_waits(p: Harness) -> None:
    (task,) = p.vault.add(
        "bob.md", tagged("Ship it", machine="auto", waits_for=[LANDED])
    )
    p.vault.fail_next["place"] = "lock_busy"
    p.settle()
    task.waits_for = [RUNNING]
    assert p.tick().as_counts()["waiting"] == 1
    assert [obs.reason for obs in p.obs()] == ["waits:waiting"]


def test_a_pick_that_this_machine_may_not_make(p: Harness) -> None:
    p.vault.add("bob.md", tagged("Ship it", machine="auto"))
    p.vault.fail_next["place"] = "wrong_machine"
    counts = p.settle().as_counts()
    assert (counts["foreign"], counts["forgotten"]) == (1, 1)
    assert p.obs() == [] and calls_of(p.vault, "refuse") == []
    p.vault.fail_next["place"] = "not_writer"
    p.tick()
    with pytest.raises(NotWriterError):
        p.tick()


# --------------------------------------------------------------------------- #
# Refusal rows
# --------------------------------------------------------------------------- #


def test_area_and_child_project_tags_each_reserve_once_without_enrollment(
    h: Harness,
) -> None:
    """No project list: an area note and a project note under it both dispatch.

    The destination is public here, so the one owner switch is the only opt-in.
    """
    h.block["allow_public"] = True
    h.directory.stores["sase-spotify"] = StoreVisibility("o/r", "public", "gh")
    h.start()
    area = h.vault.add("spotify.md", tagged("Area task"), project="sase-spotify")
    child = h.vault.add("playlists.md", tagged("Child task"), project="sase-spotify")
    # The child names no project itself and inherits its parent area's route.
    h.vault.chains["playlists.md"][0]["sase_project"] = None
    h.vault.chains["playlists.md"].append(dict(h.vault.chains["spotify.md"][0]))

    h.settle()
    for _ in range(3):
        h.tick()

    reserved = h.ledger.requests(S.RESERVED)
    assert len(reserved) == len(h.ledger.requests()) == 2
    assert {request.destination.name for request in reserved} == {"sase-spotify"}
    assert {request.visibility for request in reserved} == {"public"}
    assert len({request.anchor for request in reserved}) == 2
    assert all(task.row is None for task in (*area, *child))


def test_a_refused_tag_is_anchored_then_gets_one_row_without_churn(
    h: Harness,
) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    report = h.settle()
    assert report.as_counts()["rows_written"] == 1
    assert task.block_id == "water"
    assert task.row is not None and NOT_OPEN in task.row
    (obs,) = h.obs()
    assert obs.state is S.REFUSED and obs.reason is not None and NOT_OPEN in obs.reason
    writes = len(h.vault.writes())
    for _ in range(3):
        h.tick()
    assert len(h.vault.writes()) == writes  # nothing changed, nothing written
    assert h.ledger.requests() == ()


def test_a_refusal_row_is_rewritten_only_when_its_reason_changes(
    h: Harness,
) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.settle()
    # Change the refusal reason: unknown with a different detail still rewrites.
    from bob_sase.visibility import StoreVisibility

    h.directory.stores["bob-cli"] = StoreVisibility(
        None, "unknown", "none", "no remote"
    )
    report = h.tick()
    assert report.as_counts()["rows_written"] == 1
    assert task.row is not None and task.row.startswith(
        "⚠️ AGENT: bead store visibility unknown"
    )
    (obs,) = h.obs()
    assert obs.reason is not None and obs.reason.startswith("bead store visibility")
    assert len(calls_of(h.vault, "anchor")) == 1  # anchored once, ever


def test_a_refusal_row_clears_once_the_cause_is_gone(h: Harness) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.settle()
    h.directory.stores.pop("bob-cli", None)
    report = h.tick()
    counts = report.as_counts()
    assert counts["rows_cleared"] == 1
    assert counts["reserved"] == 1
    assert task.row is None
    assert [o.state for o in h.obs()] == [S.RESERVED]


def test_unreadable_instructions_warn_on_the_task_until_the_note_is_fixed(
    h: Harness,
) -> None:
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.vault.instruct("bob.md", "dev", untellable())
    h.settle()
    assert task.row == (
        "⚠️ AGENT: agent_instructions on dev cannot be read: item 1 is cut short at "
        "an unquoted # · put quotes around each item in dev.md"
    )
    assert h.ledger.requests() == ()
    writes = len(h.vault.writes())
    h.tick()
    assert len(h.vault.writes()) == writes  # the same row, unchanged

    h.vault.instruct("bob.md", "dev", told("Run #plan first"))
    counts = h.tick().as_counts()
    assert counts["rows_cleared"] == 1 and counts["reserved"] == 1
    assert task.row is None


def test_a_refusal_row_clears_when_the_tag_is_removed(h: Harness) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.settle()
    task.mode = None
    report = h.tick()
    counts = report.as_counts()
    assert counts["rows_cleared"] == 1
    assert counts["forgotten"] == 1
    assert task.row is None
    assert h.obs() == []


def test_a_removed_block_id_is_re_anchored_without_a_collision(h: Harness) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.settle()
    task.block_id = None  # Bryan deletes the block ID; the row stays
    h.tick()
    report = h.tick()
    assert task.block_id == "water"
    assert report.as_counts()["rows_written"] == 0  # the same row, unchanged
    (obs,) = h.obs()
    assert obs.state is S.REFUSED and obs.locator == "bob.md#^water"


def test_a_closed_task_keeps_its_row_and_is_forgotten(h: Harness) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.settle()
    task.closed = True
    report = h.tick()
    assert report.as_counts()["forgotten"] == 1
    assert task.row is not None  # bob refuses to touch a closed task
    assert h.obs() == []


def test_a_row_clear_that_bob_cannot_do_now_is_retried(h: Harness) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.settle()
    task.mode = None
    h.vault.fail_next["refuse"] = "stale_note"
    assert h.tick().as_counts()["deferred"] == 1
    assert [o.state for o in h.obs()] == [S.REFUSED]
    assert h.tick().as_counts()["forgotten"] == 1
    assert task.row is None


@pytest.mark.parametrize(
    ("task", "row"),
    [
        (
            Task("Blocked", lane="blocked", blocked_reason="dep"),
            "the task is blocked (dep) · unblock it, or remove the tag",
        ),
        (
            Task("Odd", lane="other"),
            "its checkbox is not open for dispatch · use an open checkbox, or "
            "remove the tag",
        ),
        (
            Task("Plan it", mode="agent_plan"),
            "#agent_plan is retired · replace it with #agent and add a bare "
            "sase block containing #plan",
        ),
        (
            Task("Again", flags={"recurring": True}),
            "recurring tasks never dispatch · remove the tag",
        ),
        (
            Task("Project", flags={"prj_line": True}),
            "project lines never dispatch · tag one of its tasks instead",
        ),
    ],
)
def test_task_refusals_write_their_rows(h: Harness, task: Task, row: str) -> None:
    h.start()
    h.vault.add("bob.md", task)
    h.settle()
    assert task.row == f"⚠️ AGENT: {row}"


@pytest.mark.parametrize("state", ["private", "public", "unknown"])
@pytest.mark.parametrize("recipe", [None, *RECIPES])
def test_an_email_task_reserves_only_on_a_private_project(
    h: Harness, monkeypatch: pytest.MonkeyPatch, recipe: str | None, state: Any
) -> None:
    _planning_capabilities(monkeypatch)
    h.block |= {
        "allow_public": True,
        "enforcement": {"enabled": True},
        "modes": {"plan": True, "research": True},
    }
    h.analyzer = recipe_analyzer()
    # A +project override is judged by the project it names, not the task's own.
    routed, other = ("sase", "bob-cli") if recipe == "override" else ("bob-cli", "sase")
    h.directory.stores[routed] = StoreVisibility("o/r", state, "gh")
    h.directory.stores[other] = StoreVisibility(
        "o/r", "public" if state == "private" else "private", "gh"
    )
    block = None if recipe is None else present_block(RECIPES[recipe])
    h.start()
    ordinary = tagged("Water", block_id="w1", sase_block=block)
    (email, _) = h.vault.add("bob.md", gmail_task("line", sase_block=block), ordinary)
    h.settle()

    reserved = {request.anchor: request for request in h.ledger.requests()}
    assert ("bob.md#^k7m2" in reserved) is (state == "private")
    assert ("bob.md#^w1" in reserved) is (state != "unknown")
    if state == "private":
        assert email.row is None
        request = reserved["bob.md#^k7m2"]
        assert request.destination.name == routed
        assert request.mode == (recipe if recipe in ("plan", "research") else "direct")
        return
    reason, _, fix = (email.row or "").removeprefix("⚠️ AGENT: ").partition(" · ")
    if state == "unknown":
        assert reason.startswith("bead store visibility unknown")
    else:
        assert reason == "an email task needs a private project"
        assert fix == (
            "route it to a 🔒 project, or write a normal task in your own words"
        )


@pytest.mark.parametrize("form", MAIL_WORDS)
def test_an_older_bob_refuses_an_email_task_until_it_is_updated(
    h: Harness, form: str
) -> None:
    h.vault.mail_read = False
    h.start()
    (task,) = h.vault.add("bob.md", gmail_task(form))
    h.settle()
    assert task.row == (
        "⚠️ AGENT: this machine's bob cannot read the task's email · update bob "
        "there, or remove the tag"
    )
    assert h.ledger.requests() == () and leaked(form, task.row) == []
    h.vault.mail_read = True
    h.tick()
    assert task.row is None and len(h.ledger.requests()) == 1


def test_route_refusals_write_their_rows(h: Harness) -> None:
    h.start()
    (nowhere,) = h.vault.add("x/nowhere.md", tagged("Lost"), project="no-such")
    h.settle()
    assert nowhere.row == (
        "⚠️ AGENT: its sase_project is not an enabled SASE project · fix "
        "sase_project in the note, or remove the tag"
    )


def test_refusal_row_copy() -> None:
    assert refusal_row(Refusal("no_route", "no SASE project for x · add aliases")) == (
        "no SASE project for x",
        "add aliases",
    )
    assert refusal_row(Refusal("mystery", "something odd")) == (
        "something odd",
        "remove the tag",
    )
    assert refusal_row(
        Refusal("route_unknown_project", "bob_sase.routes sends a to b")
    ) == (
        "its bob_sase.routes target is not an enabled SASE project",
        "fix the route in sase.yml, or remove the tag",
    )
    assert refusal_row(Refusal("blocked", "derived Blocked (unknown)")) == (
        "the task is blocked (unknown)",
        "unblock it, or remove the tag",
    )
    assert row_text(*refusal_row(retag_refusal())) == (
        "this request already ran · keep its 🤖 link or log the run, or remove the tag"
    )
    reason, fix = refusal_row(retag_refusal())
    assert "error" not in f"{reason} {fix}".lower()
    assert "#" not in f"{reason} {fix}"


# --------------------------------------------------------------------------- #
# Anchor
# --------------------------------------------------------------------------- #


def test_a_digest_race_at_anchor_drops_back_and_resettles(h: Harness) -> None:
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.tick()
    h.vault.fail_next["anchor"] = "digest_mismatch"
    report = h.tick()
    assert report.as_counts()["raced"] == 1
    assert [o.state for o in h.obs()] == [S.OBSERVED]
    assert task.block_id is None
    assert h.ledger.requests() == ()
    assert h.tick().as_counts()["reserved"] == 1  # re-settled 60 s later
    assert len(h.ledger.requests()) == 1


def test_identical_twins_anchor_by_occurrence(h: Harness) -> None:
    h.start()
    first, second = h.vault.add("bob.md", tagged("Twin"), tagged("Twin"))
    report = h.settle()
    assert report.as_counts()["reserved"] == 2
    anchors = calls_of(h.vault, "anchor")
    assert [call[4] for call in anchors] == ["0", "1"]
    assert anchors[1][1].endswith("~2")
    assert (first.block_id, second.block_id) == ("twin", "twin-2")
    requests = h.ledger.requests()
    assert {r.anchor for r in requests} == {"bob.md#^twin", "bob.md#^twin-2"}
    assert len({r.request_id for r in requests}) == 2


def test_transient_anchor_failures_defer_to_the_next_tick(h: Harness) -> None:
    h.start()
    h.vault.add("bob.md", tagged("Water"))
    h.tick()
    h.vault.fail_next["anchor"] = "stale_note"
    assert h.tick().as_counts()["deferred"] == 1
    assert [o.state for o in h.obs()] == [S.SETTLED]
    assert h.tick().as_counts()["reserved"] == 1


def test_not_writer_stops_intake_and_writes_nothing(h: Harness) -> None:
    h.start()
    h.vault.add("bob.md", tagged("Water"))
    h.vault.writer_ok = False
    h.tick()
    with pytest.raises(NotWriterError):
        h.tick()
    (task,) = h.vault.notes["bob.md"]
    assert task.block_id is None and task.row is None
    assert calls_of(h.vault, "refuse") == []
    assert h.ledger.requests() == ()


def test_not_writer_while_clearing_a_vanished_row_stops_intake(h: Harness) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.settle()
    task.mode = None
    h.vault.writer_ok = False
    with pytest.raises(NotWriterError):
        h.tick()
    assert [o.state for o in h.obs()] == [S.REFUSED]


# --------------------------------------------------------------------------- #
# No daily cap, no review hold
# --------------------------------------------------------------------------- #


def test_a_busy_day_with_returns_waiting_still_reserves_every_task(
    h: Harness,
) -> None:
    h.vault.agent_states = ["review", "review_thin"] * 5
    h.start()
    tasks = h.vault.add("bob.md", *(tagged(f"Task {n}") for n in range(15)))
    report = h.settle()
    assert report.as_counts()["reserved"] == 15
    assert report.as_counts()["rows_written"] == 0
    assert all(task.row is None for task in tasks)
    assert h.ledger.budget_used(new_york_day(h.clock.now)) == 15
    # Intake no longer even reads the agent notes.
    assert calls_of(h.vault, "list") == []


@pytest.mark.parametrize(
    ("code", "row"),
    [
        ("daily_cap", "daily cap of 12 reached · runs after midnight"),
        ("unreviewed_hold", "12 returns await review · review one to resume"),
    ],
)
def test_a_task_an_older_build_refused_clears_its_row_and_reserves(
    h: Harness, monkeypatch: pytest.MonkeyPatch, code: str, row: str
) -> None:
    h.vault.agent_states = ["review"] * 12
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    with monkeypatch.context() as older:
        older.setattr(Intake, "_qualify", lambda *_args: Refusal(code, row))
        h.settle()
    assert task.row == f"⚠️ AGENT: {row}"
    assert [o.state for o in h.obs()] == [S.REFUSED]
    # The upgraded build starts as a new process.
    h.restart()
    report = h.tick()
    assert report.as_counts()["rows_cleared"] == 1
    assert report.as_counts()["reserved"] == 1
    assert task.row is None
    assert len(h.ledger.requests()) == 1


# --------------------------------------------------------------------------- #
# Identity: joins, holds, restored tags, re-tags
# --------------------------------------------------------------------------- #


def _reserve_one(h: Harness, title: str = "Water") -> Task:
    h.start()
    (task,) = h.vault.add("bob.md", tagged(title))
    h.settle()
    assert len(h.ledger.requests()) == 1
    return task


def _finish(h: Harness, request_id: str, to: LedgerState = S.REVIEW) -> None:
    path = [
        (S.RESERVED, S.DRAFTED),
        (S.DRAFTED, S.CLAIMED),
        (S.CLAIMED, S.GATED),
        (S.GATED, S.LAUNCHING),
        (S.LAUNCHING, S.LAUNCHED),
        (S.LAUNCHED, to),
    ]
    for expect, target in path:
        h.ledger.transition(
            request_id,
            expect=expect,
            to=target,
            bead_id="sase-77" if target is S.DRAFTED else None,
            gate_request_id="bob-launch-sase-77" if target is S.GATED else None,
        )


def test_an_edit_to_a_reserved_line_waits_for_draft(h: Harness) -> None:
    task = _reserve_one(h)
    task.title = "Water the ferns too"
    report = h.tick()
    assert report.as_counts()["held"] == 0
    (request,) = h.ledger.requests()
    assert request.state is S.RESERVED and request.awaits_claim
    assert h.tick().as_counts()["held"] == 0


def test_a_line_that_returns_joins_its_live_generation_without_a_debit(
    h: Harness,
) -> None:
    task = _reserve_one(h)
    day = new_york_day(h.clock.now)
    task.mode = None
    assert h.tick().as_counts()["forgotten"] == 1
    task.mode = "agent"
    h.tick()
    report = h.tick()
    assert report.as_counts()["joined"] == 1
    assert report.as_counts()["reserved"] == 0
    assert h.ledger.budget_used(day) == 1
    assert len(h.ledger.requests()) == 1
    assert [o.state for o in h.obs()] == [S.RESERVED]


def test_a_refused_line_with_a_live_generation_joins_it(h: Harness) -> None:
    task = _reserve_one(h)
    task.mode = None
    h.tick()
    task.mode = "agent"
    task.row = "⚠️ AGENT: stale"  # a row left from an older pass
    h.directory.stores["bob-cli"] = UNKNOWN  # would refuse a new generation
    h.tick()
    report = h.tick()
    assert report.as_counts()["joined"] == 1
    assert task.row == "⚠️ AGENT: stale"  # joining never writes a row


def test_a_line_that_returns_edited_joins_until_draft_checks_it(
    h: Harness,
) -> None:
    task = _reserve_one(h)
    task.mode = None
    h.tick()
    task.mode = "agent"
    task.title = "Water the ferns"
    h.tick()
    report = h.tick()
    assert report.as_counts()["joined"] == 1
    assert report.as_counts()["held"] == 0
    (request,) = h.ledger.requests()
    assert request.state is S.RESERVED and request.awaits_claim


def test_a_refused_line_whose_block_gains_a_live_generation_joins_it(
    h: Harness,
) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.settle()
    (refused,) = h.obs()
    assert refused.state is S.REFUSED
    # Another observation of the same block reserved it (a crash, say).
    other = h.ledger.observe(
        ObservedLine("bob.md#^water", 9, "bob.md", refused.intent_digest)
    )
    h.ledger.transition_observation(other.id, expect=S.OBSERVED, to=S.SETTLED)
    h.ledger.transition_observation(
        other.id, expect=S.SETTLED, to=S.ANCHORED, block_id="water"
    )
    h.ledger.reserve(
        other.id,
        destination=Destination("gh_bobs-org__bob-cli", "bob-cli"),
        visibility="private",
        fingerprint="f" * 16,
    )
    report = h.tick()
    assert report.as_counts()["joined"] == 1
    assert report.as_counts()["rows_cleared"] == 1
    assert task.row is None


def test_a_new_twin_of_a_still_tagged_reserved_line_needs_no_probe(
    h: Harness,
) -> None:
    _reserve_one(h, "Twin")
    h.vault.add("bob.md", tagged("Twin"))
    h.tick()
    report = h.tick()
    assert report.as_counts()["reserved"] == 1
    assert calls_of(h.vault, "requests")[-1] == ("requests",)
    assert all(len(call) == 1 for call in calls_of(h.vault, "requests"))


def test_a_digest_race_while_anchoring_a_refused_line(h: Harness) -> None:
    h.directory.stores["bob-cli"] = UNKNOWN
    h.start()
    (task,) = h.vault.add("bob.md", tagged("Water"))
    h.tick()
    h.vault.fail_next["anchor"] = "digest_mismatch"
    assert h.tick().as_counts()["raced"] == 1
    assert task.row is None
    assert [o.state for o in h.obs()] == [S.OBSERVED]


def test_a_restored_older_copy_waits_for_the_live_request(h: Harness) -> None:
    task = _reserve_one(h)
    (request,) = h.ledger.requests()
    # A sync restores the line as it was before anchoring: no block ID.
    task.block_id = None
    h.tick()
    report = h.tick()
    assert report.as_counts()["held"] == 0
    assert report.as_counts()["reserved"] == 0
    held = h.ledger.request(request.request_id)
    assert held is not None and held.state is S.RESERVED and held.awaits_claim
    assert len(h.ledger.requests()) == 1
    assert task.block_id is None  # never re-anchored into a new generation


def test_an_identical_twin_of_a_claimed_task_is_its_own_request(h: Harness) -> None:
    task = _reserve_one(h, "Twin")
    strip_tag(task, link="agents/2026/sase-77")  # claimed: tag consumed
    h.vault.add("bob.md", tagged("Twin"))
    h.tick()
    report = h.tick()
    assert report.as_counts()["reserved"] == 1
    assert len(h.ledger.requests()) == 2
    assert ("requests", "--task", "bob.md#^twin") in h.vault.calls


def test_an_unreadable_owner_probe_defers(h: Harness) -> None:
    task = _reserve_one(h, "Twin")
    strip_tag(task)
    h.vault.add("bob.md", tagged("Twin"))
    original = h.vault.request_for_task

    def flaky(locator: str) -> AgentRequest:
        raise h.vault._error("requests", "lock_busy", "busy", exit=1)

    h.vault.request_for_task = flaky  # type: ignore[method-assign]
    h.tick()
    assert h.tick().as_counts()["deferred"] == 1
    h.vault.request_for_task = original  # type: ignore[method-assign]
    assert h.tick().as_counts()["reserved"] == 1


def test_an_explicit_retag_with_the_link_starts_the_next_generation(
    h: Harness,
) -> None:
    task = _reserve_one(h)
    (first,) = h.ledger.requests()
    _finish(h, first.request_id)
    strip_tag(task, link="agents/2026/sase-77")
    h.tick()  # the tag is consumed: the line is forgotten
    task.mode = "agent"  # Bryan re-tags, keeping the 🤖 link
    h.tick()
    report = h.tick()
    assert report.as_counts()["reserved"] == 1
    current = h.ledger.current_request("bob.md#^water")
    assert current is not None
    assert current.generation == 2
    assert current.request_id != first.request_id


def test_a_retag_without_the_link_is_refused_not_a_new_generation(
    h: Harness,
) -> None:
    task = _reserve_one(h)
    (first,) = h.ledger.requests()
    _finish(h, first.request_id, S.FAILED)
    strip_tag(task)
    h.tick()
    task.mode = "agent"
    h.tick()
    h.tick()
    assert len(h.ledger.requests()) == 1
    assert task.row is not None and "already ran" in task.row


def test_a_digest_collision_defers_the_reservation(
    tmp_path: Path, clock: Clock
) -> None:
    h = Harness(tmp_path / "d.sqlite", clock)
    h.ledger.close()
    ids = iter(["same-id", "same-id", "fresh-id"])
    h.ledger = Ledger.connect(
        h.path, clock=clock, new_request_id=lambda: next(ids), synchronous="OFF"
    )
    h.start()
    h.vault.add("bob.md", tagged("One"), tagged("Two"))
    report = h.settle()
    assert report.as_counts()["reserved"] == 1
    assert report.as_counts()["deferred"] == 1
    assert h.tick().as_counts()["reserved"] == 1
    h.ledger.close()


# --------------------------------------------------------------------------- #
# The real directory
# --------------------------------------------------------------------------- #


def test_sase_directory_reads_each_source_once() -> None:
    loads: list[str] = []
    project = SaseProject.from_json(PROJECTS[0], "p")

    def projects() -> list[SaseProject]:
        loads.append("projects")
        return [project]

    def visibility() -> Any:
        loads.append("visibility")
        return lambda p: PRIVATE

    directory = SaseDirectory(projects, visibility)
    assert directory.projects() == (project,)
    assert directory.projects() == (project,)
    assert directory.visibility(project) is PRIVATE
    assert directory.visibility(project) is PRIVATE
    assert loads == ["projects", "visibility"]


# --------------------------------------------------------------------------- #
# sase_block intake: analyzer hold, refusal rows, and derived qualification
# --------------------------------------------------------------------------- #


def test_unavailable_analyzer_defers_without_anchor_or_row(
    h: Harness,
) -> None:
    from bob_sase.sase_api import FakeSaseBlockAnalyzer

    h.analyzer = FakeSaseBlockAnalyzer(unavailable=True)
    h.start()
    (task,) = h.vault.add(
        "bob.md", tagged("Planned", sase_block=present_block("#plan\n"))
    )
    report = h.settle()
    assert report.as_counts()["deferred"] == 1
    assert task.row is None
    assert calls_of(h.vault, "anchor") == []
    assert h.ledger.requests() == ()


def test_invalid_block_writes_an_actionable_row(h: Harness) -> None:
    h.start()
    (task,) = h.vault.add(
        "bob.md", tagged("Broken", sase_block=invalid_block("unclosed_sase_block"))
    )
    report = h.settle()
    assert report.as_counts()["rows_written"] == 1
    assert task.row == (
        "⚠️ AGENT: its sase block is not closed "
        "· close the sase fence, or remove the sase block"
    )
    assert h.ledger.requests() == ()


def test_retired_tag_with_block_writes_an_actionable_preserving_row(h: Harness) -> None:
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"plan": True}
    h.start()
    (task,) = h.vault.add(
        "bob.md",
        tagged(
            "Doubled",
            mode="agent_plan",
            sase_block=present_block("#plan\n"),
        ),
    )
    report = h.settle()
    assert report.as_counts()["rows_written"] == 1
    assert task.row is not None and task.row.startswith(
        "⚠️ AGENT: #agent_plan is retired · remove it and review the existing "
        "sase block; the block was left unchanged"
    )


def test_plan_block_reserves_in_plan_mode(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bob_sase.enforcement as enforcement
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisFacts,
        SaseBlockMacroFacts,
    )

    text = "#plan\n"
    h.analyzer = FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"plan": True}
    monkeypatch.setattr(
        enforcement,
        "detect_mode_capabilities",
        lambda **_kwargs: ModeCapabilities(
            EnforcementSupport(True, True), PlanSupport(True)
        ),
    )
    h.start()
    h.vault.add("bob.md", tagged("Planned", sase_block=present_block(text)))
    report = h.settle()
    assert report.as_counts()["reserved"] == 1
    (request,) = h.ledger.requests()
    assert request.mode == "plan"


def test_qualify_carries_derived_flags(h: Harness) -> None:
    from bob_sase.models import sase_block_digest
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisFacts,
        SaseBlockMacroFacts,
    )

    text = "#plan $(echo hi)\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                linker_requested=True,
                has_command_substitution=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"plan": True}
    intake = Intake(
        ledger=h.ledger,
        bob=h.vault,
        directory=h.directory,
        config=h.config,
        analyzer=analyzer,
    )
    intake._capabilities = ModeCapabilities(
        EnforcementSupport(True, True), PlanSupport(True)
    )
    (task,) = h.vault.add("bob.md", tagged("Planned", sase_block=present_block(text)))
    line = h.vault.request_for_task(h.vault.locator("bob.md", task))
    decision = intake._qualify(line, None)
    assert isinstance(decision, Qualified)
    assert decision.mode == "plan"
    assert decision.size == "large"
    assert decision.sase_block_digest == sase_block_digest(text)
    assert decision.requires_cmdsub_gate is True
    assert decision.research_linker is True
    assert decision.output_stores == ("beads", "plans", "agents", "primary")


def test_present_block_probes_plan_and_research_without_legacy_tags(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bob_sase.enforcement as enforcement
    from bob_sase.sase_api import FakeSaseBlockAnalyzer

    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"plan": True, "research": True}
    calls: list[dict[str, Any]] = []
    real = enforcement.detect_mode_capabilities
    monkeypatch.setattr(
        enforcement,
        "detect_mode_capabilities",
        lambda **kwargs: (calls.append(kwargs), real(**kwargs))[1],
    )
    h.analyzer = FakeSaseBlockAnalyzer(unavailable=True)
    h.start()
    h.vault.add("bob.md", tagged("Planned", sase_block=present_block("#plan\n")))
    h.settle()
    assert calls
    assert calls[-1] == {"plan_enabled": True, "research_enabled": True}


# --------------------------------------------------------------------------- #
# Planning swarms: scan, intake, and the reservation agree
# --------------------------------------------------------------------------- #

PLANNING_SWARM = "#research_swarm(plan=true) Check docs\n"
PLANNING_STORES = ("beads", "research", "agents", "plans", "primary")


def _planning_swarm_analyzer() -> Any:
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisFacts,
        SaseBlockMacroFacts,
        SaseBlockTaskDispatchFacts,
    )

    macro = SaseBlockMacroFacts(
        name="#research_swarm",
        is_dispatch=True,
        plan_requested=True,
        linker_requested=False,
        resolved_name="#research_swarm",
        task_dispatch=SaseBlockTaskDispatchFacts(
            delivery_kind="research",
            output_stores=("beads", "research", "agents"),
        ),
    )
    return FakeSaseBlockAnalyzer(
        discovery={PLANNING_SWARM: SaseBlockAnalysisFacts()},
        results={
            PLANNING_SWARM: SaseBlockAnalysisFacts(
                macros=(macro,),
                plan_requested=True,
                linker_requested=False,
                output_stores=PLANNING_STORES,
            )
        },
    )


def _planning_capabilities(
    monkeypatch: pytest.MonkeyPatch, *, delegated_close: bool = True
) -> None:
    import bob_sase.enforcement as enforcement
    from bob_sase.enforcement import ResearchSupport

    monkeypatch.setattr(
        enforcement,
        "detect_mode_capabilities",
        lambda **_kwargs: ModeCapabilities(
            EnforcementSupport(True, True),
            PlanSupport(delegated_close),
            ResearchSupport(True, True),
            True,
        ),
    )


def test_planning_swarm_reserves_large_research_matching_scan(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bob_sase.models import sase_block_digest
    from bob_sase.scan import scan

    h.analyzer = _planning_swarm_analyzer()
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"plan": True, "research": True}
    _planning_capabilities(monkeypatch)
    h.start()
    (task,) = h.vault.add(
        "bob.md", tagged("Swarm", sase_block=present_block(PLANNING_SWARM))
    )
    line = h.vault.request_for_task(h.vault.locator("bob.md", task))
    (item,) = scan(
        [line],
        projects=h.directory.projects(),
        config=h.config,
        visibility=h.directory.visibility,
        analyzer=h.analyzer,
    ).items
    report = h.settle()
    assert report.as_counts()["reserved"] == 1
    (request,) = h.ledger.requests()
    assert item.launchable is True
    assert (item.effective_mode, item.size) == ("research", "large")
    assert item.output_stores == PLANNING_STORES
    assert request.mode == item.effective_mode
    assert request.bead_size == item.size
    assert request.effective_size == "large"
    assert request.sase_block_digest == item.sase_block_digest
    assert request.sase_block_digest == sase_block_digest(PLANNING_SWARM)
    assert request.research_linker is False


def test_planning_swarm_with_plan_mode_disabled_writes_a_row(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.analyzer = _planning_swarm_analyzer()
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"plan": False, "research": True}
    _planning_capabilities(monkeypatch)
    h.start()
    (task,) = h.vault.add(
        "bob.md", tagged("Swarm", sase_block=present_block(PLANNING_SWARM))
    )
    report = h.settle()
    assert report.as_counts()["rows_written"] == 1
    assert task.row is not None and "recipe mode is disabled" in task.row
    # A block task already uses the plain tag: the fix names the block step.
    assert "plain agent tag" not in task.row
    assert "enable the requested bob_sase.modes setting" in task.row
    assert "Check docs" not in task.row
    assert h.ledger.requests() == ()


def test_planning_swarm_without_delegated_close_defers(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.analyzer = _planning_swarm_analyzer()
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"plan": True, "research": True}
    _planning_capabilities(monkeypatch, delegated_close=False)
    h.start()
    (task,) = h.vault.add(
        "bob.md", tagged("Swarm", sase_block=present_block(PLANNING_SWARM))
    )
    report = h.settle()
    assert report.as_counts()["deferred"] == 1
    assert task.row is None
    assert calls_of(h.vault, "anchor") == []
    assert h.ledger.requests() == ()


@pytest.mark.parametrize("triage", [True, False])
@pytest.mark.parametrize("withdrawn", [True, False])
def test_a_run_still_needs_its_link_after_losing_its_note(
    h: Harness,
    triage: bool,
    withdrawn: bool,
) -> None:
    from fakes.reservation import reserve

    task = _reserve_one(h)
    (run,) = h.ledger.requests()
    if triage:
        h.ledger.transition(
            run.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id="sase-77"
        )
        h.ledger.transition(run.request_id, expect=S.DRAFTED, to=S.HELD, reason="wait")
        h.ledger.transition(
            run.request_id, expect=S.HELD, to=S.REVOKED, reason="handed to triage"
        )
        h.ledger.transition(run.request_id, expect=S.REVOKED, to=S.LAUNCHED)
        h.ledger.transition(run.request_id, expect=S.LAUNCHED, to=S.REVIEW)
    else:
        _finish(h, run.request_id)
        h.ledger.annotate(run.request_id, expect=S.REVIEW, note_state=None)
    strip_tag(task)
    h.tick()
    if withdrawn:
        unused = reserve(h.ledger, run.anchor)
        h.ledger.withdraw(unused.request_id, expect=S.RESERVED, reason="gone")
    task.mode = "agent"
    h.tick()
    h.tick()
    assert task.row and "already ran" in task.row
    task.links = ["agents/2026/sase-77"]
    h.tick()
    assert not task.row
    latest = h.ledger.current_request(run.anchor)
    assert latest and latest.generation == (3 if withdrawn else 2)


def test_a_withdrawal_never_hides_an_older_missing_link(h: Harness) -> None:
    task = _reserve_one(h)
    (first,) = h.ledger.requests()
    _finish(h, first.request_id)
    strip_tag(task, link="agents/2026/sase-77")
    h.tick()
    task.mode = "agent"
    h.settle()
    (second,) = h.ledger.requests(S.RESERVED)
    h.ledger.withdraw(second.request_id, expect=S.RESERVED, reason=CHANGED)
    task.links.clear()
    h.settle()
    assert "already ran" in (task.row or "")
    assert len(h.ledger.requests()) == 2


@pytest.mark.parametrize("note", [False, True])
def test_a_legacy_preclaim_drop_rechecks_the_vault(h: Harness, note: bool) -> None:
    from fakes.fake_beads import FakeBeads

    h.beads = FakeBeads()
    task = _reserve_one(h)
    (first,) = h.ledger.requests()
    h.ledger.transition(
        first.request_id, expect=S.RESERVED, to=S.DROPPED, reason="task closed"
    )
    if note:
        h.vault.claims["sase-1"] = {"request": first.request_id}
    h.tick()
    assert h.obs()[0].state is S.OBSERVED
    h.tick()
    assert bool(task.row and "already ran" in task.row) == note
    assert len(h.ledger.requests()) == (1 if note else 2)
