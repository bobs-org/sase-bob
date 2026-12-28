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
    project: SaseProject | None,
    visibility: str | None,
    existing: Iterable[str] = (),
    direct_reads: int | None = None,
) -> tuple[LinkedCopy, ...]:
    """Plan the files for one bead after all its direct reads have finished."""
    taken = {name.casefold() for name in existing}
    if not linked.tasks or project is None or len(taken) >= COPY_LIMIT:
        return ()
    # A result belongs to its destination, but the label belongs to each edge.
    known = {task.request.locator: LinkedTasks((task,)) for task in linked.tasks}
    # Late checks may have read additional tasks that no longer need a row.
    if direct_reads is None:
        direct_reads = len(linked.tasks) + linked.private + linked.unreadable
    remaining = LINKED_TASK_LIMIT - direct_reads
    outgoing: dict[str, LinkedTasks] = {}

    def follow(source: LinkedTask) -> LinkedTasks:
        nonlocal remaining
        tasks = []
        private = unreadable = over_limit = 0
        for link in task_links(source.request, held_only=True):
            locator = link.target.locator
            if locator == owner:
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
            for task in found.tasks:
                if task.title:
                    tasks.append(replace(task, link=link))
                else:
                    unreadable += 1
        notes = linked_notes(source.request, finder.private_sources, held_only=True)
        return LinkedTasks(tuple(tasks), notes, private, unreadable, over_limit)

    # Reserve names and places for the files the bead would get without the walk.
    originals = {
        copy.locator: copy
        for copy in plan_copies(
            linked, private_sources=finder.private_sources, existing=taken
        )
    }

    # Finish each file breadth first. A previously expanded task has the same
    # outgoing links in every file on this bead, even if reached by another label.
    copies: list[LinkedCopy] = []
    for root in sorted(linked.tasks, key=lambda task: not task.needs_copy):
        if len(taken) >= COPY_LIMIT:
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
                links = LinkedTasks(unreadable=1)
            outgoing[locator] = links
            queue.extend(
                task
                for task in links.tasks
                if not task.bead_id and task.link.label != "recurred from"
            )
        copy = expand_copy(
            root,
            original,
            outgoing,
            private_sources=finder.private_sources,
            taken=taken,
        )
        if copy is not None:
            copies.append(copy)
            taken.add(copy.name.casefold())
    return tuple(copies)
