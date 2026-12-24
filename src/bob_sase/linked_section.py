"""A bead's Linked Tasks section: one row per task its Bob task links to.

Rendering is free of IO. :mod:`bob_sase.linked_tasks` has already read the tasks and
decided which ones the bead may show. The rest are counted here and never named.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final

from bob_sase.linked_tasks import (
    LINKED_TASK_LIMIT,
    LinkedNote,
    LinkedTask,
    LinkedTasks,
    TaskLink,
)
from bob_sase.mirror import leaks_links
from bob_sase.prompt import quote
from bob_sase.sase_api import LATE_LINKS_LEAD

#: How the section opens when it names any task.
LINKED_INTRO: Final = "Other tasks, for context. They are not part of this one."


@dataclass(frozen=True)
class LinkedSection:
    """The section's text, ``None`` when it has nothing to say, and what it left out."""

    text: str | None = field(default=None, repr=False)
    private: int = 0
    unreadable: int = 0
    over_limit: int = 0


def render_linked_tasks(
    linked: LinkedTasks, files: Mapping[str, str] | None = None
) -> LinkedSection:
    """Every row a bead may show, then how many linked tasks it leaves out.

    ``files`` maps a task's locator to the file on the bead that copies it. A task that
    needs a copy and has none there says so in its row.

    A task without a usable title, and a row that would put a raw link on the bead, are
    left out and counted as unreadable.
    """
    rows = [task_row(task, files) for task in linked.tasks]
    rows += [_note_row(note) for note in linked.notes]
    shown = [row for row in rows if row is not None]
    unreadable = linked.unreadable + len(rows) - len(shown)
    left_out = [
        _left_out(count, one, many, more=bool(shown))
        for count, one, many in (
            (
                linked.private,
                "is private and is not shown",
                "are private and not shown",
            ),
            (unreadable, "could not be read", "could not be read"),
            (
                linked.over_limit,
                f"is past the limit of {LINKED_TASK_LIMIT} and is not shown",
                f"are past the limit of {LINKED_TASK_LIMIT} and not shown",
            ),
        )
        if count
    ]
    blocks = [LINKED_INTRO, *shown] if shown else []
    if left_out:
        blocks.append("\n".join(left_out))
    return LinkedSection(
        "\n\n".join(blocks) or None, linked.private, unreadable, linked.over_limit
    )


def late_note(tasks: Iterable[LinkedTask], files: Mapping[str, str]) -> str:
    """The note that adds ``tasks`` to a bead after its dispatch, or nothing to add.

    Its rows read as the section's do. They stand in a fence, so words in a title that
    look like a macro or an attachment stay words.
    """
    rows = [row for task in tasks if (row := task_row(task, files)) is not None]
    if not rows:
        return ""
    names = "\n".join(f"@attachment:{name}" for name in files.values())
    text = "\n".join([LATE_LINKS_LEAD, "", *quote("\n\n".join([LINKED_INTRO, *rows]))])
    return f"{text}\n\n{names}" if names else text


def task_row(task: LinkedTask, files: Mapping[str, str] | None = None) -> str | None:
    """One task's row, or ``None`` when it has no title that is safe to show."""
    if not task.title:
        return None
    files = files or {}
    lines = [_reads(task.link, f"“{task.title}”")]
    if task.link.sentence:
        lines.append(task.link.sentence)
    facts = [task.request.lane.replace("_", " ")]
    if task.bead_id is not None:
        facts.append(f"bead:{task.bead_id}")
    elif task.needs_copy:
        file = files.get(task.link.target.locator or "")
        facts.append("not copied" if file is None else f"snapshot: {file}")
    lines.append(" · ".join(facts))
    return _safe("\n  ".join(lines))


def _note_row(note: LinkedNote) -> str | None:
    return _safe(_reads(note.link, f"{note.name} (note)"))


def _safe(row: str) -> str | None:
    return None if leaks_links(row) else row


def _reads(link: TaskLink, other: str) -> str:
    """The link in words, with the side that holds it on the left."""
    left, right = (other, "this task") if link.incoming else ("this task", other)
    return f"{left} — {link.label} → {right}"


def _left_out(count: int, one: str, many: str, *, more: bool) -> str:
    noun = "linked task" if count == 1 else "linked tasks"
    return f"{count} {'more ' if more else ''}{noun} {one if count == 1 else many}."


__all__ = [
    "LINKED_INTRO",
    "LinkedSection",
    "late_note",
    "render_linked_tasks",
    "task_row",
]
