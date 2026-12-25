"""How fast tags became launches: what counts, the numbers, and the doctor's warning."""

from __future__ import annotations

import itertools
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bob_sase.health import _start_times_check
from bob_sase.ledger import Ledger, LedgerState, ObservedLine, Request
from bob_sase.scan import Destination
from bob_sase.start_times import ENOUGH, Start, StartTimes, load_start_times

S = LedgerState
NOON = datetime(2026, 12, 24, 17, 0, tzinfo=UTC)


class Starts:
    """A ledger of launches that each took so long."""

    def __init__(self, path: Path) -> None:
        self.now = NOON
        self.ledger = Ledger.connect(path, clock=lambda: self.now, synchronous="OFF")
        self.names = (f"task-{n}" for n in itertools.count())

    def launch(
        self, taken: float, granted: float, admitted: float, *, days_ago: float = 0
    ) -> Request:
        """One tag, and the seconds that each step took."""
        ledger, name = self.ledger, next(self.names)
        self.now = came = NOON - timedelta(days=days_ago, minutes=30)
        obs = ledger.observe(ObservedLine(f"bob.md@{name}", 0, "bob.md", name))
        ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
        ledger.transition_observation(
            obs.id,
            expect=S.SETTLED,
            to=S.ANCHORED,
            locator=f"bob.md#^{name}",
            block_id=name,
        )
        self.now = came + timedelta(seconds=taken)
        request = ledger.reserve(
            obs.id,
            destination=Destination("gh_bobs-org__bob-cli", "bob-cli"),
            visibility="private",
            fingerprint=name,
        ).request
        ledger._conn.execute(
            "UPDATE requests SET granted_at = ?, admitted_at = ? WHERE request_id = ?",
            (
                (self.now + timedelta(seconds=granted)).isoformat(),
                (self.now + timedelta(seconds=granted + admitted)).isoformat(),
                request.request_id,
            ),
        )
        self.now = NOON
        found = ledger.request(request.request_id)
        assert found is not None
        return found

    @property
    def times(self) -> StartTimes:
        return load_start_times(self.ledger)


@pytest.fixture
def starts(tmp_path: Path) -> Iterator[Starts]:
    made = Starts(tmp_path / "dispatch.sqlite")
    yield made
    made.ledger.close()


def test_a_start_is_the_time_of_its_three_steps(starts: Starts) -> None:
    start = Start.of(starts.launch(20, 5, 12))
    assert start == Start((20, 5, 12))
    assert start is not None and start.seconds == 37


def test_a_step_never_takes_less_than_no_time(starts: Starts) -> None:
    """SASE keeps whole seconds, so its admission can read as before the grant."""
    assert Start.of(starts.launch(20, 5, -0.6)) == Start((20, 5, 0))


@pytest.mark.parametrize(
    "column", ["tag_arrived_at", "granted_at", "admitted_at"], ids=str
)
def test_a_launch_without_all_its_times_does_not_count(
    starts: Starts, column: str
) -> None:
    """A redo has no tag, and a launch that a person approved has no grant."""
    starts.launch(20, 5, 12)
    assert starts.times.starts == 1
    starts.ledger._conn.execute(f"UPDATE requests SET {column} = NULL")
    assert starts.times == StartTimes()


def test_only_the_last_seven_days_count(starts: Starts) -> None:
    starts.launch(20, 5, 12, days_ago=8)
    assert starts.times == StartTimes()
    starts.launch(20, 5, 12, days_ago=6)
    assert starts.times.starts == 1


def test_the_median_and_the_slowest_tenth(starts: Starts) -> None:
    for seconds in range(10, 110, 10):  # 10, 20, … 100
        starts.launch(seconds, 0, 0)
    times = starts.times
    assert (times.starts, times.median, times.slowest_tenth) == (10, 50, 90)
    assert times.steps == {"taken": 50, "granted": 0, "admitted": 0}
    assert times.to_json() == {
        "days": 7,
        "starts": 10,
        "median_seconds": 50,
        "slowest_tenth_seconds": 90,
        "step_seconds": {"taken": 50, "granted": 0, "admitted": 0},
        "slowest_step": "taken",
    }


def _of(*steps: tuple[float, float, float]) -> StartTimes:
    return StartTimes.of([Start(row) for row in steps])


def test_the_target_needs_enough_starts() -> None:
    slow = (10.0, 10.0, 200.0)
    assert not _of(*[slow] * (ENOUGH - 1)).misses_target
    assert _of(*[slow] * ENOUGH).misses_target


@pytest.mark.parametrize(
    ("seconds", "missed"),
    [
        ([90] * 10, False),
        ([91] * 10, True),
        ([30] * 9 + [900], False),  # one in ten may take any time
        ([30] * 8 + [900] * 2, True),
    ],
)
def test_the_target_is_90_seconds_and_two_minutes_for_nine_in_ten(
    seconds: Sequence[float], missed: bool
) -> None:
    assert _of(*[(each, 0, 0) for each in seconds]).misses_target is missed


def test_the_slowest_step_is_that_of_the_starts_that_were_too_slow() -> None:
    fast, slow = (40.0, 5.0, 10.0), (20.0, 5.0, 300.0)
    assert _of(*[fast] * 8, *[slow] * 2).slowest_step == "admitted"
    assert _of(fast).slowest_step is None


def test_doctor_warns_when_the_target_is_missed() -> None:
    assert _start_times_check(StartTimes()).status == "ok"
    fine = _start_times_check(_of(*[(20, 5, 12)] * 10))
    assert (fine.id, fine.status) == ("dispatch.start_times", "ok")
    assert "10 starts from a tag in 7 days: half within 37s" in fine.summary
    few = _start_times_check(_of((20, 5, 900)))
    assert few.status == "ok" and "1 start from a tag" in few.summary
    late = _start_times_check(_of(*[(20, 5, 900)] * 10))
    assert late.status == "warn"
    assert late.summary.endswith("the slowest step is SASE's admission")
    assert late.hint is not None and "90s and 120s" in late.hint
