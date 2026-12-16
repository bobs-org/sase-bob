"""In-memory named-agent lookup and notifier for harvest tests."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from bob_sase.sase_api import AgentLookup, NamedAgentRecord


@dataclass
class FakeAgents:
    """:class:`~bob_sase.sase_api.Agents` that returns seeded lookups."""

    by_name: dict[str, AgentLookup] = field(default_factory=dict)
    finds: list[str] = field(default_factory=list)
    #: Names the suite explicitly started as workers (never a launch submit).
    started: list[str] = field(default_factory=list)
    unavailable: bool = False

    def lookup(self, name: str) -> AgentLookup:
        self.finds.append(name)
        if self.unavailable:
            return AgentLookup(unavailable=True)
        return self.by_name.get(name, AgentLookup())

    def seed(
        self,
        name: str,
        *,
        artifacts_dir: Path | None = None,
        is_done: bool = False,
        outcome: str | None = None,
        is_live: bool = False,
        live_count: int | None = None,
        pending_gate: bool = False,
        unavailable: bool = False,
    ) -> NamedAgentRecord:
        record = NamedAgentRecord(
            name=name,
            artifacts_dir=artifacts_dir,
            is_done=is_done,
            outcome=outcome,
            is_live=is_live,
        )
        self.by_name[name] = AgentLookup(
            agent=None if unavailable else record,
            live_count=live_count if live_count is not None else (1 if is_live else 0),
            unavailable=unavailable,
            pending_gate=pending_gate,
        )
        return record


@dataclass
class FakeNotifier:
    """Records each notify call; tests never post a real notification."""

    posts: list[dict[str, object]] = field(default_factory=list)

    def notify(
        self, *, key: str, title: str, notes: Sequence[str], icon: str = "⚠"
    ) -> None:
        self.posts.append(
            {"key": key, "title": title, "notes": list(notes), "icon": icon}
        )
