"""How long a tag waits for its agent, from the ledger's own times.

Each launch that began with a tag has four of them: when the tag came to this machine,
when intake took it as a request, when the launch was granted, and when SASE admitted
it. What happens on the Mac before that, and SASE's own launch after it, are not in
here. A launch that a person had to approve has no grant, and a redo has no tag, so
neither counts.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Self

from bob_sase.ledger import Ledger, Request

#: The launches that count, by when they were admitted.
WINDOW: Final = timedelta(days=7)
#: Half of all launches are admitted this fast, and nine in ten.
TARGET_MEDIAN: Final = 90.0
TARGET_SLOWEST_TENTH: Final = 120.0
#: Fewer launches than this say nothing about the target.
ENOUGH: Final = 10
#: What happens to a tag, in order: each step ends when this is done.
STEPS: Final = ("taken", "granted", "admitted")


@dataclass(frozen=True)
class Start:
    """The seconds one tag spent on each of :data:`STEPS`."""

    steps: tuple[float, float, float]

    @property
    def seconds(self) -> float:
        return sum(self.steps)

    @classmethod
    def of(cls, request: Request) -> Self | None:
        times = (
            request.tag_arrived_at,
            request.created_at,
            request.granted_at,
            request.admitted_at,
        )
        if any(at is None for at in times):
            return None
        reached: list[datetime] = []
        for at in times:
            assert at is not None
            # SASE keeps whole seconds, so a step can seem to end before it began.
            reached.append(max(at, reached[-1]) if reached else at)
        arrived, taken, granted, admitted = reached
        return cls(
            (
                (taken - arrived).total_seconds(),
                (granted - taken).total_seconds(),
                (admitted - granted).total_seconds(),
            )
        )


@dataclass(frozen=True)
class StartTimes:
    """How fast tags became launches over the last :data:`WINDOW`."""

    starts: int = 0
    #: Half of the launches were admitted within this many seconds, and nine in ten.
    #: The slowest tenth took longer.
    median: float | None = None
    slowest_tenth: float | None = None
    #: The median seconds of each step.
    steps: Mapping[str, float] = field(default_factory=dict)
    #: The step that took the most time in the launches that were too slow.
    slowest_step: str | None = None

    @property
    def misses_target(self) -> bool:
        """Whether there are enough launches to say that they are too slow."""
        if self.median is None or self.slowest_tenth is None or self.starts < ENOUGH:
            return False
        return self.median > TARGET_MEDIAN or self.slowest_tenth > TARGET_SLOWEST_TENTH

    @classmethod
    def of(cls, starts: Sequence[Start]) -> Self:
        if not starts:
            return cls()
        totals = [start.seconds for start in starts]
        slow = [start for start in starts if start.seconds > TARGET_MEDIAN]
        lost = [sum(start.steps[index] for start in slow) for index in range(3)]
        return cls(
            starts=len(starts),
            median=_within(totals, 0.5),
            slowest_tenth=_within(totals, 0.9),
            steps={
                name: _within([start.steps[index] for start in starts], 0.5)
                for index, name in enumerate(STEPS)
            },
            slowest_step=STEPS[lost.index(max(lost))] if slow else None,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "days": WINDOW.days,
            "starts": self.starts,
            "median_seconds": self.median,
            "slowest_tenth_seconds": self.slowest_tenth,
            "step_seconds": dict(self.steps),
            "slowest_step": self.slowest_step,
        }


def load_start_times(ledger: Ledger) -> StartTimes:
    since = ledger.now() - WINDOW
    recent = (
        request
        for request in ledger.requests()
        if request.admitted_at is not None and request.admitted_at >= since
    )
    return StartTimes.of(
        [start for request in recent if (start := Start.of(request)) is not None]
    )


def _within(seconds: Sequence[float], share: float) -> float:
    """The shortest time in which at least ``share`` of ``seconds`` were done."""
    ordered = sorted(seconds)
    return round(ordered[math.ceil(share * len(ordered)) - 1], 1)


__all__ = [
    "ENOUGH",
    "STEPS",
    "TARGET_MEDIAN",
    "TARGET_SLOWEST_TENTH",
    "WINDOW",
    "Start",
    "StartTimes",
    "load_start_times",
]
