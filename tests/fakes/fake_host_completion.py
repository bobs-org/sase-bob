"""In-memory :class:`~bob_sase.sase_api.HostCompletionLookup` for harvest tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from bob_sase.sase_api import HostCompletionRecord


@dataclass
class FakeHostCompletion:
    """Seeded host-completion records, shaped like ``sase.agent.host_completion``."""

    records: dict[str, HostCompletionRecord | None] = field(default_factory=dict)

    def lookup(self, name: str) -> HostCompletionRecord | None:
        if name in self.records:
            return self.records[name]
        return HostCompletionRecord(verdict="unknown")

    def seed(self, name: str, verdict: str, **fields: Any) -> HostCompletionRecord:
        record = HostCompletionRecord(verdict=verdict, **fields)
        self.records[name] = record
        return record

    def miss(self, name: str) -> None:
        """No lookup available (``None``), not an ``unknown`` verdict."""
        self.records[name] = None
