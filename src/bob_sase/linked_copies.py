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
from collections import Counter, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Final

from bob_sase.linked_section import omission_counts, task_facts
from bob_sase.linked_tasks import LinkedTask, LinkedTasks, task_links
from bob_sase.mirror import (
    MirrorPolicy,
    drawer_key,
    free_heading,
    leaks_links,
    render_task_mirror,
    unlinked,
)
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
    #: The original, safe task alone, for a refusal during preparation.
    fallback: bytes | None = field(default=None, repr=False)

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
    """Reserve the original files in row order before adding any links.

    A copy that is too long, or would hold a raw link, is left out, and so is every one
    past :data:`COPY_LIMIT`. ``existing`` names the copies the bead has already. They
    count toward that limit, and no new file takes one of their names.
    """
    private = frozenset(private_sources)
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
            body = _body(task, private, LinkedTasks(public=linked.public))
            text = f"{COPY_INTRO}\n\n{body.text}\n"
            data = _safe_bytes(text)
        except Exception:
            # A linked task never holds or fails its bead, whatever went wrong.
            continue
        if data is None:
            continue
        name = _file_name(task.request.block_id, taken)
        taken.add(name.casefold())
        copies.append(LinkedCopy(locator, name, data))
    return tuple(copies)


def expand_copy(
    task: LinkedTask,
    original: LinkedCopy | None,
    graph: Mapping[str, LinkedTasks],
    *,
    private_sources: frozenset[str],
    taken: set[str],
) -> LinkedCopy | None:
    """Add links and sections where possible, keeping the original as a fallback.

    A title-only task has no original. Its file must name a further task.
    """
    links = graph[task.request.locator]
    if links == LinkedTasks() or (original is None and not links.has_copy_links):
        return original
    try:
        data = _expanded(task, private_sources, graph)
        if data is None or (original is not None and data == original.data):
            return original
        if original is not None:
            return replace(original, data=data, fallback=original.data)
        name = _file_name(task.request.block_id, taken)
        return LinkedCopy(task.request.locator, name, data)
    except Exception:
        return original


def _safe_bytes(text: str) -> bytes | None:
    data = text.encode()
    return data if len(data) <= COPY_BYTES and not leaks_links(text) else None


@dataclass(frozen=True, repr=False)
class _Block:
    text: str
    heading: str
    links: LinkedTasks


def _body(task: LinkedTask, private: Iterable[str], links: LinkedTasks) -> _Block:
    """Render the task as its own bead would, with only this block's shown links."""
    render = render_task_mirror(
        task.request,
        MirrorPolicy.bead,
        private_sources=private,
        attachment_labels=_media_labels(task.request.snapshot),
        bound_beads=links.bound_beads,
        linked_titles=links.titles,
        public_reports=links.public_reports,
    )
    taken = {drawer_key(part.heading) for part in render.parts if part.heading}
    return _Block(unlinked(render.text), free_heading("Links", taken), links)


def _expanded(
    root: LinkedTask,
    private: Iterable[str],
    graph: Mapping[str, LinkedTasks],
) -> bytes | None:
    """Keep only reachable, safe sections, then trim the last sections first."""
    top = root.request.locator
    blocks: dict[str, _Block] = {}
    queue = deque([root])
    seen = {top}
    while queue:
        task = queue.popleft()
        locator = task.request.locator
        links = graph[locator]
        try:
            block = _body(task, private, links)
            if leaks_links(block.text):
                continue
            block.text.encode()
        except Exception:
            continue
        blocks[locator] = block
        for other in links.tasks:
            target = other.request.locator
            if (
                target not in seen
                and not other.link.target.report
                and other.link.label != "recurred from"
                and target in graph
                and (other.needs_copy or graph[target].has_copy_links)
            ):
                seen.add(target)
                queue.append(other)

    while blocks:
        sections = {key: n for n, key in enumerate(blocks)}
        named: set[str] = set()
        intro = COPY_INTRO
        if len(blocks) > 1:
            intro += "\nTasks it links to are copied below, marked §."
        parts = []
        for key, block in blocks.items():
            prefix = f"§{sections[key]} · " if key != top else ""
            parts.append(prefix + block.text + _rows(block, sections, named, graph))
        text = "\n\n---\n\n".join(parts)
        data = _safe_bytes(f"{intro}\n\n{text}\n")
        if data is not None:
            return data
        blocks.popitem()
    return None


def _rows(
    block: _Block,
    sections: Mapping[str, int],
    named: set[str],
    graph: Mapping[str, LinkedTasks],
) -> str:
    """Number references only after the surviving sections are known."""
    links = block.links
    rows = []
    unreadable = links.unreadable
    for task in links.tasks:
        target = task.request.locator
        ending = ""
        if target in sections:
            number = sections[target]
            if not number:
                ending = "see top of this file"
            elif target in named:
                ending = f"see §{number}"
            else:
                ending = f"copied below as §{number}"
                named.add(target)
        elif (
            task.needs_copy
            or (target in graph and graph[target].has_copy_links)
            or (
                task.link.label == "recurred from"
                and task_links(task.request, held_only=True)
            )
        ):
            ending = "not copied"
        rows.append(
            f"- {task.link.label} → “{task.title}”\n  {task_facts(task, ending)}"
        )
    for note in links.notes:
        row = f"- {note.link.label} → {note.name} (note)"
        if note.report_facts:
            row = f"- {note.link.label} → “{note.name}”\n  {note.report_facts}"
        if leaks_links(row):
            unreadable += 1
        else:
            rows.append(row)
    counts = omission_counts(links, unreadable, shown=bool(rows))
    if not rows and not counts:
        return ""
    body = "\n".join(rows)
    if counts:
        body += ("\n\n" if rows else "") + "\n".join(counts)
    return f"\n\n{block.heading}:\n{body}"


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


__all__ = [
    "COPY_BYTES",
    "COPY_INTRO",
    "COPY_LIMIT",
    "LinkedCopy",
    "expand_copy",
    "plan_copies",
]
