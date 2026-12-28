"""One Bob task and the tasks it links to, read through the real gatherer.

Tests of linked tasks and of their bead links build both here, so they only ever see
what :class:`~bob_sase.linked_tasks.LinkedTaskFinder` and ``_draft_links`` produce.
"""

from __future__ import annotations

from typing import Any

from bob_sase.config import parse_config
from bob_sase.draft import _draft_links
from bob_sase.linked_copies import LinkedCopy
from bob_sase.linked_tasks import LinkedTaskFinder, LinkedTasks
from bob_sase.linked_walk import walk_copies
from bob_sase.models import AgentRequest
from bob_sase.sase_api import BeadDraftLink
from bob_sase.sase_client import SaseProject
from bob_sase.visibility import StoreVisibility
from fakes.fake_vault import FakeVault, Task, link_mirror, tagged
from fakes.sase_data import PROJECTS


class LinkWorld:
    """A vault with one task to dispatch, in a project whose bead store is private."""

    def __init__(self, project: str = "sase") -> None:
        self.project = project
        self.vault = FakeVault(project=project)
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]
        #: The projects whose bead store is public.
        self.public: set[str] = set()
        self.block: dict[str, Any] = {"allow_public": True}
        self.holder = tagged("Ship the notes", block_id="ship")
        self.vault.add("work.md", self.holder)

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        kind = "public" if project.name in self.public else "private"
        return StoreVisibility("o/r", kind, "gh")

    def peer(
        self,
        name: str = "peer",
        *,
        bead: str | None = None,
        audience: str = "private",
        path: str = "peers.md",
        project: str | None = None,
        **changes: Any,
    ) -> Task:
        """Another task, with an agent note that names ``bead`` if there is one."""
        links = [] if bead is None else [f"agents/2026/{bead}"]
        task = tagged(f"The {name} task", block_id=name, links=links, **changes)
        self.vault.add(path, task, project=project or self.project)
        if bead is not None:
            self.vault.claimed_elsewhere(bead, audience)
        return task

    def link(self, *relations: tuple[str, dict[str, Any]], text: Any = ()) -> None:
        """Set every link the task holds. Build the targets with ``vault.target``."""
        link_mirror(self.holder, *relations, text=text)

    def request(self) -> AgentRequest:
        return self.vault.request_for_task("work.md#^ship")

    def finder(self, **changes: Any) -> LinkedTaskFinder:
        values: dict[str, Any] = {
            "bob": self.vault,
            "directory": self,
            "config": parse_config(self.block, source="test"),
        }
        return LinkedTaskFinder(**(values | changes))

    def find(self, finder: LinkedTaskFinder | None = None) -> LinkedTasks:
        project = next(p for p in self.projects_list if p.name == self.project)
        return (finder or self.finder()).find(
            self.request(),
            project=project,
            visibility=self.visibility(project).visibility,
        )

    def copies(self, finder: LinkedTaskFinder | None = None) -> tuple[LinkedCopy, ...]:
        finder = finder or self.finder()
        project = next(p for p in self.projects_list if p.name == self.project)
        return walk_copies(
            self.find(finder),
            finder=finder,
            owner="work.md#^ship",
            project=project,
            visibility=self.visibility(project).visibility,
        )

    def bead_links(self) -> tuple[BeadDraftLink, ...]:
        """The links the drafted bead would carry."""
        return _draft_links(self.find())
