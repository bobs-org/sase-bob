"""Invented report addresses and SASE's answer for the matching file."""

from __future__ import annotations

from typing import Any

import pytest

from bob_sase.sase_client import SaseClient, SaseRepo
from bob_sase.visibility import VisibilityResolver

PATH = "202611/cache_age/cache_age.md"
TITLE = "Where the cache goes stale"
FACTS = f"report in atlas · research:{PATH}"


def report(project: str = "atlas", **changes: Any) -> dict[str, Any]:
    return {
        "title": TITLE,
        "captured": "2026-11-14T09:12-0500",
        "agent": "atlas-42",
        "repo": {
            "remote": f"git@github.com:Example/{project}--research.git",
            "path": PATH,
            "commit": "0123abc",
        },
        **changes,
    }


def note(project: str = "atlas", **changes: Any) -> dict[str, Any]:
    return {
        "kind": "note",
        "path": f"ref/chat/{project}.md",
        "stem": "cache",
        "display": "the study",
        "report": report(project, **changes),
    }


def repo(project: str = "atlas", visibility: str | None = "public") -> SaseRepo:
    return SaseRepo(
        project,
        f"gh_example__{project}",
        "research",
        "sidecar",
        f"https://github.com/example/{project}--research",
        {"visibility": visibility},
    )


def linked(items: list[str]) -> dict[str, Any]:
    rows = []
    for i, item in enumerate(items):
        project, ref = item.split(" ", 1)
        rows.append(
            {
                "index": i,
                "status": "linked",
                "ref": ref,
                "project": f"gh_example__{project}",
            }
        )
    return {"schema_version": 1, "items": rows}


def resolver(
    monkeypatch: pytest.MonkeyPatch,
    directory: object,
    *repos: SaseRepo,
) -> list[list[str]]:
    calls: list[list[str]] = []

    def resolve(self: SaseClient, key: str, items: list[str], *, timeout: float) -> Any:
        assert 0 < timeout <= 10
        calls.append(items)
        return linked(items)

    stores = VisibilityResolver(repos or (repo(),))
    monkeypatch.setattr(directory, "report_stores", lambda: stores, raising=False)
    monkeypatch.setattr("bob_sase.enforcement.detect_project_read", lambda: True)
    monkeypatch.setattr(SaseClient, "resolve_evidence", resolve)
    return calls
