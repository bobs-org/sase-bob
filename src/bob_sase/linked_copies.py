"""Markdown copies of the linked tasks that have no bead of their own.

A linked task's row shows its title. When the task says more than that and no bead
tells the rest, its bead gets a copy as a file. This module only plans and renders those
files, free of IO. :mod:`bob_sase.store` uploads them just before the bead is created.

Only a task that the bead may show (:mod:`bob_sase.linked_tasks`) is copied. A copy that
cannot be made is left out, and the task's row says so.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Final

from bob_sase.linked_tasks import LinkedTask, LinkedTasks
from bob_sase.mirror import MirrorPolicy, leaks_links, render_task_mirror, unlinked
from bob_sase.models import TaskSnapshot

#: Copies one bead may carry, and the bytes one copy may hold.
COPY_LIMIT: Final = 8
COPY_BYTES: Final = 32 * 1024
#: How every copy opens.
COPY_INTRO: Final = (
    "Context only. This is a copy of another task and may be out of date."
)
#: Keeps a file's name well under sase's limit of 96 characters.
_NAME_CHARS: Final = 64


@dataclass(frozen=True)
class LinkedCopy:
    """One file: a linked task as its own bead would show it, without its media."""

    #: The linked task's locator, which ties the file to its row.
    locator: str = field(repr=False)
    name: str = field(repr=False)
    data: bytes = field(repr=False)

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def plan_copies(
    linked: LinkedTasks,
    *,
    private_sources: Iterable[str] = (),
    existing: Iterable[str] = (),
) -> tuple[LinkedCopy, ...]:
    """The files this bead should carry, in row order. Never raises.

    A copy that is too long, or would hold a raw link, is left out, and so is every one
    past :data:`COPY_LIMIT`. ``existing`` names the copies the bead has already. They
    count toward that limit, and no new file takes one of their names.
    """
    private = tuple(private_sources)
    copies: list[LinkedCopy] = []
    taken = {name.casefold() for name in existing}
    room = COPY_LIMIT - len(taken)
    for task in linked.tasks:
        locator = task.link.target.locator
        if not task.needs_copy or locator is None:
            continue
        if len(copies) >= room:
            break
        try:
            text = _copy_text(task, private)
            data = text.encode()
        except Exception:
            # A linked task never holds or fails its bead, whatever went wrong.
            continue
        if len(data) > COPY_BYTES or leaks_links(text):
            continue
        name = _file_name(task.request.block_id, taken)
        taken.add(name.casefold())
        copies.append(LinkedCopy(locator, name, data))
    return tuple(copies)


def _copy_text(task: LinkedTask, private_sources: Iterable[str]) -> str:
    """The task through the bead renderer, whose holds do not matter for a copy.

    Links read as Bob displays them: those tasks are a second step away, so nothing has
    checked whether this bead may name them.
    """
    render = render_task_mirror(
        task.request,
        MirrorPolicy.bead,
        private_sources=private_sources,
        attachment_labels=_media_labels(task.request.snapshot),
    )
    return f"{COPY_INTRO}\n\n{unlinked(render.text)}\n"


def _media_labels(snapshot: TaskSnapshot) -> dict[int, str]:
    """Each file by the name its own bead would give it, marked as not copied."""
    labels: dict[int, str] = {}
    counts: Counter[str] = Counter()
    for item in snapshot.attachments or ():
        counts[item.kind] += 1
        ext = f".{item.ext}" if re.fullmatch("[a-zA-Z0-9]+", item.ext) else ""
        labels[item.n] = f"{item.kind}-{counts[item.kind]}{ext} (not copied)"
    return labels


def _file_name(block_id: str | None, taken: set[str]) -> str:
    """``linked-<block-id>.md``, numbered when two tasks share an ID."""
    stem = re.sub("[^A-Za-z0-9]+", "-", block_id or "")[:_NAME_CHARS].strip("-")
    base = f"linked-{stem or 'task'}"
    name, number = f"{base}.md", 1
    while name.casefold() in taken:
        number += 1
        name = f"{base}-{number}.md"
    return name


__all__ = ["COPY_BYTES", "COPY_INTRO", "COPY_LIMIT", "LinkedCopy", "plan_copies"]
