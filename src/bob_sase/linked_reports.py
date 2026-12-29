"""Recognize a bead's authors and verify Bob's saved report addresses.

Only a saved remote can pick the project. Visibility controls whether a public
bead may name the report at all, even when file verification is unavailable.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from bob_sase.models import Report
from bob_sase.sase_client import SaseClient, SaseProject, SaseRepo
from bob_sase.visibility import VisibilityResolver, github_slug

if TYPE_CHECKING:
    from bob_sase.intake import Directory
    from bob_sase.ledger import Request
    from bob_sase.linked_tasks import TimeBudget
    from bob_sase.sase_api import BeadRecord


def report_key(report: Report, fallback: str) -> str:
    """One ledger key for both links, without storing any report text."""
    parts: tuple[str, ...]
    if report.remote and report.path:
        slug = github_slug(report.remote) or report.remote
        parts = (slug.casefold(), report.path)
    elif report.title and (report.agent or report.captured):
        parts = (report.title, report.agent or "", report.captured or "")
    else:
        return fallback
    return (
        "report:"
        + hashlib.sha256("\0".join(parts).encode(errors="surrogatepass")).hexdigest()
    )


@dataclass(frozen=True)
class Authors:
    """Agent names that belong to a single dispatch generation."""

    names: frozenset[str] = frozenset()
    dispatched: datetime | None = None

    @classmethod
    def for_request(cls, request: Request, bead: BeadRecord | None = None) -> Authors:
        from bob_sase.swarm_owner import research_clan_names

        if not request.bead_id:
            return cls()
        names = {request.bead_id, request.worker_agent, request.lead_agent}
        if bead:
            names.add(bead.assignee)
        if request.mode == "research":
            names.update(research_clan_names(request, bead))
        return cls(
            frozenset(n.strip() for n in names if n and n.strip()), request.created_at
        )

    def includes(self, agent: str) -> bool:
        return any(
            re.search(rf"(?:^|\.|--){re.escape(name)}(?:$|\.|--)", agent)
            for name in self.names
        )

    def wrote(self, report: Report, *, incoming_unlabelled: bool) -> bool:
        if report.agent:
            return self.includes(report.agent)
        if not incoming_unlabelled or not self.dispatched or not report.captured:
            return False
        try:
            captured = datetime.fromisoformat(report.captured)
            if not captured.tzinfo:
                captured = captured.replace(tzinfo=UTC)
            return captured > self.dispatched
        except (TypeError, ValueError):
            return False


NO_AUTHORS = Authors()


@dataclass(frozen=True, repr=False)
class ReportAddress:
    project: str
    key: str
    ref: str


class ReportLookup:
    """One pass's repository and file answers, shared by drafts and copies."""

    def __init__(self, directory: Directory, budget: TimeBudget) -> None:
        self.directory = directory
        self.budget = budget
        self._repos: dict[tuple[str, bool], tuple[SaseRepo | None, str]] = {}
        self._confirmed: dict[ReportAddress, str] = {}
        self._client: SaseClient | None = None
        self._supported: bool | None = None

    def _repo(self, slug: str, public: bool) -> tuple[SaseRepo | None, str]:
        key = slug, public
        if key not in self._repos and not self.budget.spent:
            with self.budget.step():
                load = getattr(self.directory, "report_stores", None)
                stores: VisibilityResolver | None = load() if load else None
                if stores is not None and not self.budget.spent:
                    self._client = self._client or SaseClient(env=stores.env)
                    self._repos[key] = stores.report_repo(
                        slug, public_bead=public, timeout=min(10, self.budget.remaining)
                    )
        return self._repos.get(key, (None, "unknown"))

    def locate(
        self, report: Report, *, public: bool
    ) -> tuple[bool, ReportAddress | None]:
        """Can the row be shown, and is there a unique address to verify?"""
        if not report.remote:
            return True, None
        slug = github_slug(report.remote)
        if not slug:
            return not public, None
        try:
            repo, visibility = self._repo(slug.casefold(), public)
        except Exception:
            return not public, None
        if public and visibility != "public":
            return False, None
        path = report.path
        if (
            not repo
            or not repo.project_key
            or not repo.project
            or not path
            or not re.fullmatch(r"[\w./-]+", path)
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            return True, None
        return True, ReportAddress(repo.project, repo.project_key, f"research:{path}")

    def confirm(
        self, project: SaseProject, candidates: Iterable[ReportAddress]
    ) -> None:
        """One optional batch. Never echo resolver input, output, or exceptions."""
        from bob_sase.enforcement import detect_project_read

        pending = list(dict.fromkeys(a for a in candidates if a not in self._confirmed))
        if not pending or not self._client or self.budget.spent:
            return
        try:
            with self.budget.step():
                if self._supported is None:
                    self._supported = detect_project_read()
                if not self._supported or self.budget.spent:
                    return
                answer = self._client.resolve_evidence(
                    project.key,
                    [f"{a.project} {a.ref}" for a in pending],
                    timeout=min(10.0, self.budget.remaining),
                )
            if not answer or answer.get("project", project.key) != project.key:
                return
            for item in answer.get("items", ()):
                if not isinstance(item, Mapping) or item.get("status") != "linked":
                    continue
                index = item.get("index")
                if type(index) is not int or not 0 <= index < len(pending):
                    continue
                address = pending[index]
                if (
                    item.get("project") == address.key
                    and item.get("ref") == address.ref
                ):
                    self._confirmed[address] = (
                        f"report in {address.project} · {item['ref']}"
                    )
        except Exception:
            return

    def facts(self, address: ReportAddress | None) -> str | None:
        return self._confirmed.get(address) if address else None
