"""Builders for the SASE JSON the fake ``sase`` answers with.

The shapes follow ``sase agent list -j -a``, ``sase project list --json``,
and ``sase repo list --all --json`` (sase 0.18/0.19), trimmed to the fields
bob-sase reads plus a few it ignores.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

BUCKETS = {
    "RUNNING": "Running",
    "WAITING": "Waiting",
    "QUEUED": "Queued",
    "DONE": "Done",
    "FAILED": "Failed",
    "STOPPED": "Stopped",
}

#: 2026-12-14 18:40:00 UTC
FINISHED_AT = 1797273600.0


def agent_row(
    name: str,
    artifacts_dir: Path | None,
    *,
    status: str = "RUNNING",
    bucket: str | None = None,
    project: str = "gh_bobs-org__bob-cli",
    model: str | None = "opus",
    clan: str | None = None,
    started_at: str = "2026-12-14T18:33:00+00:00",
) -> dict[str, Any]:
    return {
        "name": name,
        "project": project,
        "pid": 4242,
        "model": model,
        "provider": "claude",
        "workspace_num": 3,
        "status": status,
        "status_bucket": bucket or BUCKETS.get(status),
        "duration_seconds": 420 if status in ("DONE", "FAILED") else None,
        "started_at": started_at,
        "artifacts_dir": str(artifacts_dir) if artifacts_dir else None,
        "agent_clan": clan,
        "tribe": None,
        "waiting_for": [],
    }


def write_done(
    artifacts_dir: Path,
    *,
    outcome: str = "completed",
    response: str | None = None,
    response_path: Path | None = None,
    error: str | None = None,
    commits: int = 0,
    finished_at: float | None = FINISHED_AT,
) -> Path:
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    done: dict[str, Any] = {
        "outcome": outcome,
        "name": artifacts_dir.name,
        "artifacts_timestamp": artifacts_dir.name,
    }
    if finished_at is not None:
        done["finished_at"] = finished_at
    if error is not None:
        done["error"] = error
    if response_path is not None:
        done["response_path"] = str(response_path)
    output: dict[str, Any] = {}
    if response is not None:
        output["_raw"] = response
    if commits:
        output["meta_commits"] = [{"sha": f"{n:040x}"} for n in range(commits)]
    if output:
        done["step_output"] = output
    path = artifacts_dir / "done.json"
    path.write_text(json.dumps(done), encoding="utf-8")
    return path


def project_row(
    key: str, name: str, aliases: Sequence[str] = (), state: str = "enabled"
) -> dict[str, Any]:
    return {
        "project_name": key,
        "display_name": name,
        "effective_project_name": name,
        "aliases": list(aliases),
        "state": state,
        "tag": f"+{name}",
        "vcs_kind": "gh",
        "schema_version": 3,
    }


def repo_row(
    project: str,
    key: str,
    *,
    name: str = "beads",
    kind: str = "sidecar",
    remote_url: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "project": project,
        "project_key": key,
        "name": name,
        "kind": kind,
        "remote_url": remote_url,
        "exists": True,
        "clones": [],
        **extra,
    }


#: Enabled projects: bob-cli, sase, sase-spotify (alias ``spotify``), dev.
PROJECTS = [
    project_row("gh_bobs-org__bob-cli", "bob-cli"),
    project_row("gh_sase-org__sase", "sase"),
    project_row("gh_sase-org__sase-spotify", "sase-spotify", ["spotify"]),
    project_row("gh_bbugyi200__dev", "dev"),
]

#: Each project's bead store sidecar.
REPOS = {
    "all_projects": True,
    "issues": [],
    "repos": [
        repo_row(
            "bob-cli",
            "gh_bobs-org__bob-cli",
            name="bob-cli",
            kind="primary",
        ),
        repo_row(
            "bob-cli",
            "gh_bobs-org__bob-cli",
            remote_url="git@github.com:bobs-org/bob-cli--beads.git",
        ),
        repo_row(
            "sase",
            "gh_sase-org__sase",
            remote_url="git@github.com:sase-org/sase--beads.git",
        ),
        repo_row(
            "sase-spotify",
            "gh_sase-org__sase-spotify",
            remote_url="https://github.com/sase-org/sase-spotify--beads",
        ),
        repo_row(
            "dev",
            "gh_bbugyi200__dev",
            remote_url="git@github.com:bbugyi200/dev--beads.git",
        ),
    ],
}
