"""Facts about the SASE launch a ``#bob`` macro step runs inside.

Macro steps are host-side workflow steps: they run on the launching host, in
the agent's own process tree, before and after the model. SASE exports the
agent's identity to them through the environment and records the rest in the
run's ``agent_meta.json``:

- **agent name:** ``$SASE_AGENT_NAME``, else ``agent_meta.json`` ``name``;
- **run key:** the run's artifacts dir name (``$SASE_ARTIFACTS_DIR``, a
  ``YYYYMMDDhhmmss`` timestamp unique to one run on this host), else
  ``$SASE_AGENT_TIMESTAMP``;
- **model:** ``agent_meta.json`` ``model``;
- **project:** the SASE project key (``$SASE_AGENT_PROJECT_FILE``'s stem), shown
  by its repo part (``gh_bbugyi200__dev`` reads ``dev``);
- **clan:** ``agent_meta.json`` ``agent_clan``, the launch's SASE agent clan;
- **clan tribe:** the clan's kind (``research``, ``epic``, ``chop``, …), which
  decides whether the clan is a fan-out swarm (:mod:`bob_sase.fanout`). It is
  ``agent_meta.json`` ``agent_clan_tribe``, the tribe this launch declared, on
  every member. Older SASE records only ``clan_tribe``, which a launch may have
  inherited and which most members lack;
- **clan members:** ``agent_meta.json`` ``agent_clan_members``, every member the
  swarm launched. Empty when SASE did not record it, which means unknown.

The host is left to bob, which stamps its own hostname slug: the macro's
``bob`` calls run on the launching host.
"""

from __future__ import annotations

import json
import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

AGENT_META: Final = "agent_meta.json"


@dataclass(frozen=True)
class LaunchFacts:
    """Who is running, in which run, project, and clan."""

    agent: str | None
    run: str | None
    model: str | None
    project: str | None
    clan: str | None
    artifacts_dir: Path | None
    clan_tribe: str | None = None
    agent_source: str | None = None
    meta: Mapping[str, Any] = field(default_factory=dict, repr=False)
    project_key: str | None = None
    clan_members: tuple[str, ...] = ()


def resolve_launch(env: Mapping[str, str] | None = None) -> LaunchFacts:
    """Read the launch facts from ``env`` (default: ``os.environ``)."""
    source = os.environ if env is None else env
    artifacts_dir = _path(source.get("SASE_ARTIFACTS_DIR"))
    meta = read_agent_meta(artifacts_dir) if artifacts_dir is not None else {}

    agent = _text(source.get("SASE_AGENT_NAME"))
    agent_source = "env" if agent else None
    if agent is None:
        agent = _text(meta.get("name"))
        agent_source = AGENT_META if agent else None

    run = run_key_for(artifacts_dir) if artifacts_dir is not None else None
    run = run or _text(source.get("SASE_AGENT_TIMESTAMP"))

    project_file = _text(source.get("SASE_AGENT_PROJECT_FILE")) or _text(
        meta.get("project_file")
    )
    project_key = Path(project_file).stem if project_file else None

    return LaunchFacts(
        agent=agent,
        run=run,
        model=_text(meta.get("model")),
        project=project_label(project_key) if project_key else None,
        project_key=project_key,
        clan=_text(meta.get("agent_clan")),
        artifacts_dir=artifacts_dir,
        clan_tribe=_text(meta.get("agent_clan_tribe")) or _text(meta.get("clan_tribe")),
        clan_members=_names(meta.get("agent_clan_members")),
        agent_source=agent_source,
        meta=meta,
    )


def read_agent_meta(artifacts_dir: Path) -> Mapping[str, Any]:
    """``agent_meta.json`` as a mapping; empty when missing or unreadable."""
    try:
        data = json.loads((artifacts_dir / AGENT_META).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, Mapping) else {}


def run_key_for(artifacts_dir: Path) -> str | None:
    """The run key bob records: the run's artifacts dir name."""
    name = artifacts_dir.name.strip()
    return name or None


def project_label(key: str) -> str:
    """Show a SASE project key by its repo part (``gh_owner__repo`` -> ``repo``)."""
    key = key.strip()
    if "__" in key:
        repo = key.rsplit("__", 1)[1]
        if repo:
            return repo
    return key


def host_slug(env: Mapping[str, str] | None = None) -> str:
    """This host as bob stamps it: ``$HOSTNAME``, else the hostname, slugged.

    Mirrors bob-cli's ``hostname_slug``: lowercase ASCII letters, digits,
    ``-`` and ``_``, every other character a ``-``, edges trimmed.
    """
    source = os.environ if env is None else env
    raw = source.get("HOSTNAME", "").strip() or socket.gethostname().strip()
    slug = re.sub(r"[^a-z0-9_-]", "-", raw.lower()).strip("-")
    return slug or "unknown"


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _names(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        return ()
    return tuple(name for name in value if name)


def _path(value: str | None) -> Path | None:
    text = _text(value)
    return Path(text).expanduser() if text else None


__all__ = [
    "AGENT_META",
    "LaunchFacts",
    "host_slug",
    "project_label",
    "read_agent_meta",
    "resolve_launch",
    "run_key_for",
]
