"""Follow outgoing links for frozen copies only, never for the bead's own links.

Each file starts at a direct link. Its walk shares reads and the remaining allowance
with the other files on this bead. Only the finder outlives the bead, so a read can
serve two beads without sharing their privacy decisions.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import replace

from bob_sase.linked_copies import COPY_LIMIT, LinkedCopy, expand_copy, plan_copies
from bob_sase.linked_tasks import (
    LINKED_TASK_LIMIT,
    LinkedNote,
    LinkedTask,
    LinkedTaskFinder,
    LinkedTasks,
    linked_notes,
    task_links,
)
from bob_sase.mirror import leaks_links
from bob_sase.sase_client import SaseProject


def walk_copies(
    linked: LinkedTasks,
    *,
    finder: LinkedTaskFinder,
    owner: str,
    project: SaseProject,
    visibility: str | None,
    existing: Iterable[str] = (),
    direct_reads: int | None = None,
) -> LinkedTasks:
    """Plan the files for one bead after all its direct reads have finished."""
    taken = {name.casefold() for name in existing}
    # A result belongs to its destination, but the label belongs to each edge.
    known = {task.link.key: LinkedTasks((task,)) for task in linked.tasks}
    known.update(
        {
            note.link.key: LinkedTasks(notes=(note,))
            for note in linked.notes
            if note.link.target.report
        }
    )
    # Late checks may have read additional tasks that no longer need a row.
    if direct_reads is None:
        direct_reads = len(known) + linked.private + linked.unreadable
    remaining = LINKED_TASK_LIMIT - direct_reads
    outgoing: dict[str, LinkedTasks] = {}

    def follow(source: LinkedTask) -> LinkedTasks:
        nonlocal remaining
        if source.link.target.report:
            return LinkedTasks()
        tasks = []
        report_notes: list[LinkedNote] = []
        private = unreadable = over_limit = 0
        for link in task_links(source.request, held_only=True, authors=linked.authors):
            locator = link.key
            if link.target.locator == owner:
                continue
            if not locator or leaks_links(link.label):
                unreadable += 1
                continue
            if locator not in known:
                if remaining <= 0:
                    over_limit += 1
                    continue
                remaining -= 1
                # Label descriptions only appear on the bead.
                known[locator] = finder.read(
                    [replace(link, sentence="")],
                    project=project,
                    visibility=visibility,
                    further=True,
                )
            found = known[locator]
            private += found.private
            unreadable += found.unreadable
            report_notes.extend(replace(n, link=link) for n in found.notes)
            for task in found.tasks:
                if task.title:
                    tasks.append(replace(task, link=link))
                else:
                    unreadable += 1
        notes = linked_notes(source.request, finder.private_sources, held_only=True)
        return LinkedTasks(
            tuple(tasks),
            (*report_notes, *notes),
            private,
            unreadable,
            over_limit,
            public=visibility != "private",
        )

    # Reserve names and places for the files the bead would get without the walk.
    originals = {
        copy.locator: copy
        for copy in plan_copies(
            linked, private_sources=finder.private_sources, existing=taken
        )
    }

    # Finish each file breadth first. A previously expanded task has the same
    # outgoing links in every file on this bead, even if reached by another label.
    roots: list[LinkedTask] = []
    for root in sorted(linked.tasks, key=lambda task: not task.needs_copy):
        if len(taken) + len(roots) >= COPY_LIMIT:
            break
        original = originals.get(root.link.target.locator or "")
        if root.bead_id or not root.title or (root.needs_copy and original is None):
            continue
        queue = deque([root])
        while queue:
            source = queue.popleft()
            locator = source.request.locator
            if locator in outgoing:
                continue
            try:
                links = follow(source)
            except Exception:
                # Preserve the original copy even if a new link cannot be processed.
                links = LinkedTasks(unreadable=1, public=linked.public)
            outgoing[locator] = links
            queue.extend(
                task
                for task in links.tasks
                if not task.bead_id
                and not task.link.target.report
                and task.link.label != "recurred from"
            )
        edges = outgoing[root.request.locator]
        if original or edges.has_copy_links:
            roots.append(root)

    # Direct rows and every file share one resolver batch and one deadline.
    finder.reports.confirm(
        project,
        (
            item.address
            for group in (linked, *outgoing.values())
            for item in group.items
            if item.address
        ),
    )
    outgoing = {key: group.confirmed(finder.reports) for key, group in outgoing.items()}
    copies: list[LinkedCopy] = []
    for root in roots:
        copy = expand_copy(
            root,
            originals.get(root.link.target.locator or ""),
            outgoing,
            private_sources=finder.private_sources,
            taken=taken,
        )
        if copy is not None:
            copies.append(copy)
            taken.add(copy.name.casefold())
    return replace(linked.confirmed(finder.reports), copies=tuple(copies))
