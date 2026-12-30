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
    has_report: bool = False
    has_bead: bool = False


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
    has_bead = any(
        row and task.bead_id for row, task in zip(rows, linked.tasks, strict=True)
    )
    rows += [note_row(note) for note in linked.notes]
    has_report = any(
        row and item.report_facts for row, item in zip(rows, linked.items, strict=True)
    )
    shown = [row for row in rows if row is not None]
    unreadable = linked.unreadable + len(rows) - len(shown)
    left_out = omission_counts(linked, unreadable, shown=bool(shown))
    blocks = [LINKED_INTRO, *shown] if shown else []
    if left_out:
        blocks.append("\n".join(left_out))
    return LinkedSection(
        "\n\n".join(blocks) or None,
        linked.private,
        unreadable,
        linked.over_limit,
        has_report,
        has_bead,
    )


def omission_counts(linked: LinkedTasks, unreadable: int, *, shown: bool) -> list[str]:
    """The counts after the rows of one bead section or one copied task."""
    return [
        _left_out(count, one, many, more=shown)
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


REPORT_RULE: Final = (
    "Some linked tasks name a research report. Read one when it bears on the work: "
    '`sase artifact read -p <project> <research ref> "<why>"`. '
    "If you write a plan, name the reports its workers need."
)

PLAN_RULE: Final = (
    "Before you recommend or plan anything that touches a linked task, check for its "
    'approved plans and research with `sase bead read <bead> -r "<why>"`. A row omits '
    "a bead's research and may omit a plan or predate its approval. Open a plan or "
    'report with `sase artifact read -p <project> <ref> "<why>"`.'
)


def late_note(
    tasks: Iterable[LinkedTask],
    files: Mapping[str, str],
    *,
    notes: Iterable[LinkedNote] = (),
    reading_rule: bool = False,
) -> str:
    """The note that adds ``tasks`` to a bead after its dispatch, or nothing to add.

    Its rows read as the section's do. They stand in a fence, so words in a title that
    look like a macro or an attachment stay words.
    """
    rows = [row for task in tasks if (row := task_row(task, files)) is not None]
    rows.extend(row for note in notes if (row := note_row(note)) is not None)
    if not rows:
        return ""
    names = "\n".join(f"@attachment:{name}" for name in files.values())
    text = "\n".join([LATE_LINKS_LEAD, "", *quote("\n\n".join([LINKED_INTRO, *rows]))])
    if names:
        text += f"\n\n{names}"
    return f"{text}\n\n{REPORT_RULE}" if reading_rule else text


def task_row(task: LinkedTask, files: Mapping[str, str] | None = None) -> str | None:
    """One task's row, or ``None`` when it has no title that is safe to show."""
    if not task.title:
        return None
    files = files or {}
    lines = [_reads(task.link, f"“{task.title}”")]
    if task.link.sentence:
        lines.append(task.link.sentence)
    file = files.get(task.link.target.locator or "")
    ending = f"snapshot: {file}" if file else "not copied" if task.needs_copy else ""
    lines.append(task_facts(task, ending))
    row = _safe("\n  ".join(lines))
    if not row or not task.bead_id or not task.approved_plans:
        return row
    label = "approved"
    if task.plan_project is not None:
        if not task.plan_project or not task.plan_project.isprintable():
            return row
        label += f" plan in {task.plan_project} ·"
    refs = task.approved_plans
    shown = ", ".join(refs[:3])
    if len(refs) > 3:
        shown += f", +{len(refs) - 3} more"
    return _safe(f"{row} · {label} {shown}") or row


def task_facts(task: LinkedTask, ending: str = "") -> str:
    """The lane and bead of a task, or its copy information without a bead."""
    facts = [task.report_facts or task.request.lane.replace("_", " ")]
    if task.bead_id is not None:
        facts.append(f"bead:{task.bead_id}")
    elif ending:
        facts.append(ending)
    return " · ".join(facts)


def note_row(note: LinkedNote) -> str | None:
    if not note.name:
        return None
    if note.report_facts:
        lines = [_reads(note.link, f"“{note.name}”")]
        if note.link.sentence:
            lines.append(note.link.sentence)
        return _safe("\n  ".join([*lines, note.report_facts]))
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
    "PLAN_RULE",
    "REPORT_RULE",
    "LinkedSection",
    "late_note",
    "note_row",
    "omission_counts",
    "render_linked_tasks",
    "task_facts",
    "task_row",
]
