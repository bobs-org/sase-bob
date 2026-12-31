"""``sase bob stats``: the ``bob`` beads opened and closed on local days.

This module only counts and prints; :mod:`bob_sase.sase_api` reads the stores.
A day runs from midnight to midnight in sase's configured time zone, as it does
for ``sase stats project``. A project that cannot be read is named and left out,
and the result then says ``partial``, so a caller never takes a low count for a
whole one.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from typing import Any, Final, Literal

from bob_sase.errors import BobSaseError

STATS_SCHEMA_VERSION: Final = 1
#: sase's close resolutions, plus ``unknown`` for a close that stored none of them.
RESOLUTIONS: Final = ("done", "canceled", "superseded", "unknown")


@dataclass(frozen=True)
class BeadClose:
    """One time a bead was closed, whether or not it was reopened since."""

    closed_at: str
    resolution: str | None = None


@dataclass(frozen=True)
class BobBead:
    """When one ``bob`` bead was created and closed."""

    created_at: str
    closes: tuple[BeadClose, ...] = ()


class StoreUnreadable(BobSaseError):
    """One project's beads could not be read.

    The message says why in words that are safe to print: it never quotes sase,
    whose messages can quote vault text.
    """


@dataclass(frozen=True)
class UnreadableProject:
    """A project that the counts leave out."""

    project: str
    reason: str


@dataclass(frozen=True)
class BeadStats:
    """The counts for ``start`` through ``end``, both included."""

    start: date
    end: date
    opened: int
    closed_by_resolution: Mapping[str, int]
    projects_read: int
    unreadable: tuple[UnreadableProject, ...] = ()

    @property
    def closed(self) -> int:
        """Every close counts, whatever its resolution."""
        return sum(self.closed_by_resolution.values())

    @property
    def status(self) -> Literal["complete", "partial"]:
        return "partial" if self.unreadable else "complete"

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": STATS_SCHEMA_VERSION,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "status": self.status,
            "opened": self.opened,
            "closed": self.closed,
            "closed_by_resolution": dict(self.closed_by_resolution),
            "projects_read": self.projects_read,
            "unreadable": [
                {"project": item.project, "reason": item.reason}
                for item in self.unreadable
            ],
        }


def _instant(text: str) -> datetime:
    """A stored bead time. One with no offset is UTC, as sase writes them."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise StoreUnreadable("a bead has a time that cannot be read") from None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _count(
    beads: Iterable[BobBead], start: date, end: date, zone: tzinfo
) -> tuple[int, Counter[str]]:
    """Beads opened in the range, and beads closed in it by resolution.

    A bead closed more than once in the range counts once, under its last close.
    """

    def within(moment: datetime) -> bool:
        return start <= moment.astimezone(zone).date() <= end

    opened = 0
    closed: Counter[str] = Counter()
    for bead in beads:
        if within(_instant(bead.created_at)):
            opened += 1
        closes = [
            (moment, close.resolution)
            for close in bead.closes
            if within(moment := _instant(close.closed_at))
        ]
        if closes:
            _, resolution = max(closes, key=lambda item: item[0])
            closed[resolution if resolution in RESOLUTIONS else "unknown"] += 1
    return opened, closed


def collect_stats(
    projects: Sequence[tuple[str, str]],
    start: date,
    end: date,
    *,
    zone: tzinfo,
    read: Callable[[str], Iterable[BobBead]],
) -> BeadStats:
    """Count every ``(key, name)`` project; ``read`` takes the key.

    A project that fails adds nothing to any count and never stops the rest.
    """
    opened = 0
    closed: Counter[str] = Counter()
    unreadable: list[UnreadableProject] = []
    for key, name in sorted(projects, key=lambda item: item[1]):
        try:
            project_opened, project_closed = _count(read(key), start, end, zone)
        except StoreUnreadable as exc:
            unreadable.append(UnreadableProject(name, exc.message))
        except Exception as exc:
            reason = f"its beads could not be read ({type(exc).__name__})"
            unreadable.append(UnreadableProject(name, reason))
        else:
            opened += project_opened
            closed += project_closed
    return BeadStats(
        start=start,
        end=end,
        opened=opened,
        closed_by_resolution={name: closed[name] for name in RESOLUTIONS},
        projects_read=len(projects) - len(unreadable),
        unreadable=tuple(unreadable),
    )


def stats_text(stats: BeadStats) -> str:
    """One line per figure, then a warning for each project left out."""
    days = stats.start.isoformat()
    if stats.end != stats.start:
        days += f"..{stats.end.isoformat()}"
    resolutions = ", ".join(
        f"{count} {name}" for name, count in stats.closed_by_resolution.items() if count
    )
    closed = f"{stats.closed} ({resolutions})" if resolutions else str(stats.closed)
    lines = [
        f"Bob beads on {days}",
        f"opened: {stats.opened}",
        f"closed: {closed}",
        f"projects read: {stats.projects_read}",
    ]
    lines += [
        f"⚠ partial: {item.project} is not counted: {item.reason}"
        for item in stats.unreadable
    ]
    return "\n".join(lines) + "\n"


__all__ = [
    "RESOLUTIONS",
    "STATS_SCHEMA_VERSION",
    "BeadClose",
    "BeadStats",
    "BobBead",
    "StoreUnreadable",
    "UnreadableProject",
    "collect_stats",
    "stats_text",
]
