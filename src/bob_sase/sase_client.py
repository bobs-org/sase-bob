"""``SaseClient``: the ``sase`` commands the bridge commands run on this host.

bob knows nothing about SASE, so routing and agent facts come from SASE's own
machine-readable CLI outputs, run as subprocesses:

- ``sase agent list -j -a``: every agent this host can see, including recently
  finished ones (SASE keeps the 50 most recent per project);
- ``sase project list --json``: the enabled SASE projects;
- ``sase repo list --all --json``: every project's repos, including the bead
  store (the ``beads`` sidecar).

``sase bob answer`` also runs ``sase bead return``, the only write here.

Like :class:`~bob_sase.bob_client.BobClient`, parsing is strict about the
fields sase-bob acts on and keeps everything else in ``raw``. The CLI is used
instead of sase's Python internals because its JSON is the stable surface.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

from bob_sase.errors import BobSaseError
from bob_sase.launch import project_label
from bob_sase.models import Json, require_mapping

DEFAULT_SASE_BIN: Final = "sase"
DEFAULT_TIMEOUT_SECONDS: Final = 60.0
#: Recording a return can wait for other writers of the same bead store.
RETURN_TIMEOUT_SECONDS: Final = 300.0

#: How an agent's run stands, from SASE's status bucket.
RunPhase = Literal["live", "done", "failed", "stopped"]

#: ``sase agent list`` status buckets (``sase.agent.status_buckets``).
_PHASES: Final[Mapping[str, RunPhase]] = {
    "Starting": "live",
    "Running": "live",
    "Queued": "live",
    "Waiting": "live",
    "Done": "done",
    "Failed": "failed",
    "Stopped": "stopped",
}


class SaseError(BobSaseError):
    """A ``sase`` command failed, or answered something sase-bob cannot read."""


class SaseNotFoundError(SaseError):
    """No ``sase`` executable on this host."""


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #


def _text(data: Json, key: str) -> str | None:
    value = data.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _int(data: Json, key: str) -> int | None:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


def _names(data: Json, key: str) -> tuple[str, ...]:
    value = data.get(key)
    if not isinstance(value, list):
        return ()
    return tuple(item.strip() for item in value if isinstance(item, str) and item)


@dataclass(frozen=True)
class SaseAgent:
    """One row of ``sase agent list -j -a``."""

    name: str
    status: str
    status_bucket: str | None
    project: str | None
    model: str | None
    started_at: str | None
    duration_seconds: int | None
    artifacts_dir: Path | None
    clan: str | None
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @property
    def run(self) -> str | None:
        """The run key bob records: the run's artifacts dir name."""
        if self.artifacts_dir is None:
            return None
        return self.artifacts_dir.name or None

    @property
    def project_label(self) -> str | None:
        """The project by its repo part (``gh_owner__repo`` reads ``repo``)."""
        return project_label(self.project) if self.project else None

    @property
    def phase(self) -> RunPhase:
        """``live`` until SASE files the run under Done, Failed, or Stopped."""
        bucket = _PHASES.get(self.status_bucket or "")
        if bucket is not None:
            return bucket
        status = self.status.upper()
        if status == "DONE":
            return "done"
        if status == "FAILED":
            return "failed"
        return "live"

    @classmethod
    def from_json(cls, value: object, context: str) -> SaseAgent:
        data = require_mapping(value, context)
        name = _text(data, "name")
        if name is None:
            raise SaseError(f"{context}: an agent row has no name")
        artifacts = _text(data, "artifacts_dir")
        return cls(
            name=name,
            status=_text(data, "status") or "",
            status_bucket=_text(data, "status_bucket"),
            project=_text(data, "project"),
            model=_text(data, "model"),
            started_at=_text(data, "started_at"),
            duration_seconds=_int(data, "duration_seconds"),
            artifacts_dir=Path(artifacts).expanduser() if artifacts else None,
            clan=_text(data, "agent_clan"),
            raw=data,
        )


@dataclass(frozen=True)
class SaseProject:
    """One enabled project from ``sase project list --json``."""

    key: str
    name: str
    aliases: tuple[str, ...]
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @property
    def names(self) -> tuple[str, ...]:
        """Every name this project answers to, the display name first."""
        names = [self.name, self.key]
        for key in ("display_name", "effective_project_name"):
            value = _text(self.raw, key)
            if value:
                names.append(value)
        names.extend(self.aliases)
        return tuple(dict.fromkeys(names))

    def answers_to(self, name: str) -> bool:
        wanted = name.strip().casefold()
        return any(known.casefold() == wanted for known in self.names)

    @classmethod
    def from_json(cls, value: object, context: str) -> SaseProject:
        data = require_mapping(value, context)
        key = _text(data, "project_name")
        if key is None:
            raise SaseError(f"{context}: a project row has no project_name")
        name = (
            _text(data, "display_name")
            or _text(data, "effective_project_name")
            or project_label(key)
        )
        return cls(key=key, name=name, aliases=_names(data, "aliases"), raw=data)


@dataclass(frozen=True)
class SaseRepo:
    """One repo from ``sase repo list --all --json``."""

    project: str | None
    project_key: str | None
    name: str
    kind: str | None
    remote_url: str | None
    raw: Json = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, value: object, context: str) -> SaseRepo:
        data = require_mapping(value, context)
        name = _text(data, "name")
        if name is None:
            raise SaseError(f"{context}: a repo row has no name")
        return cls(
            project=_text(data, "project"),
            project_key=_text(data, "project_key"),
            name=name,
            kind=_text(data, "kind"),
            remote_url=_text(data, "remote_url"),
            raw=data,
        )


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


def _refused_option(proc: subprocess.CompletedProcess[str], option: str) -> bool:
    """Whether sase does not know ``option``, so it did nothing at all."""
    return proc.returncode == 2 and f"unrecognized arguments: {option}" in proc.stderr


class SaseClient:
    """Runs ``sase`` commands. All but :meth:`record_return` are read-only."""

    def __init__(
        self,
        sase_bin: str = DEFAULT_SASE_BIN,
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.sase_bin = sase_bin
        self.env = dict(os.environ if env is None else env)
        self.timeout = timeout

    def executable(self) -> str:
        """``sase`` on PATH, else the one next to this Python (same install)."""
        found = shutil.which(self.sase_bin, path=self.env.get("PATH"))
        if found:
            return found
        sibling = Path(sys.executable).parent / self.sase_bin
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return str(sibling)
        raise SaseNotFoundError(
            f"`{self.sase_bin}` is not on PATH",
            hint="run this as `sase bob …` from the environment sase is installed in",
        )

    def agents(self) -> tuple[SaseAgent, ...]:
        """``sase agent list -j -a``: live and recently finished agents."""
        data = self._run_json(("agent", "list", "-j", "-a"))
        if not isinstance(data, list):
            raise SaseError("`sase agent list -j -a` did not print a JSON array")
        return tuple(
            SaseAgent.from_json(item, f"agents[{i}]") for i, item in enumerate(data)
        )

    def projects(self) -> tuple[SaseProject, ...]:
        """``sase project list --json``: the enabled SASE projects."""
        data = self._run_json(("project", "list", "--json"))
        if not isinstance(data, list):
            raise SaseError("`sase project list --json` did not print a JSON array")
        return tuple(
            SaseProject.from_json(item, f"projects[{i}]") for i, item in enumerate(data)
        )

    def repos(self) -> tuple[SaseRepo, ...]:
        """``sase repo list --all --json``: every project's repos."""
        data = require_mapping(
            self._run_json(("repo", "list", "--all", "--json")),
            "`sase repo list --all --json`",
        )
        items = data.get("repos")
        if not isinstance(items, list):
            raise SaseError("`sase repo list --all --json` has no `repos` list")
        return tuple(
            SaseRepo.from_json(item, f"repos[{i}]") for i, item in enumerate(items)
        )

    def resolve_evidence(
        self,
        project_key: str,
        items: Sequence[str],
        *,
        timeout: float = 10.0,
    ) -> Mapping[str, Any] | None:
        """``sase artifact resolve``: host-verify evidence strings, or ``None``.

        Read-only batch call: it checks each item against the project's
        recorded remotes and existing local clones, never creates clones,
        and never reads artifact bodies. Any failure fails open to ``None``
        (the caller keeps today's plain strings): a missing ``sase``, an
        unknown project, a timeout, a missing subcommand (old sase), bad
        JSON, or any ``schema_version`` but ``1``.
        """
        key = project_key.strip() if isinstance(project_key, str) else ""
        strings = [item for item in items if isinstance(item, str)]
        if not key or not strings:
            return None
        try:
            executable = self.executable()
        except SaseNotFoundError:
            return None
        resolve_timeout = max(float(timeout) - 3.0, 1.0)
        argv = [
            executable,
            "artifact",
            "resolve",
            "-p",
            key,
            "-t",
            f"{resolve_timeout:g}",
            "-j",
            "--",
            *strings,
        ]
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=max(float(timeout), 0.1),
                env=self.env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None
        if proc.returncode != 0:
            return None
        try:
            data = json.loads(proc.stdout)
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(data, Mapping):
            return None
        version = data.get("schema_version")
        if isinstance(version, bool) or version != 1:
            return None
        if not isinstance(data.get("items"), list):
            return None
        return data

    def record_return(
        self,
        bead_id: str,
        *,
        summary: str,
        verify: str,
        evidence: Sequence[str] = (),
        no_evidence: str = "",
        answer_digest: str | None = None,
    ) -> None:
        """``sase bead return``: record this agent's ``done`` return on its bead.

        Runs in the caller's directory and environment, which is where sase
        finds the bead's store and the agent's name. Without ``evidence``,
        ``no_evidence`` says why. Recording again on an open bead replaces the
        return. Errors carry sase's own message.

        ``answer_digest`` is the receipt a question bead needs before it closes.
        An older sase has no option for it and needs none, so the return is
        recorded without it there.
        """
        args = ["bead", "return", bead_id, "-o", "done"]
        args += [f"--summary={summary}", f"--verify={verify}"]
        if evidence:
            args += [f"--evidence={item}" for item in evidence]
        else:
            args.append(f"--no-evidence={no_evidence}")
        receipt = [] if answer_digest is None else [f"--answer-digest={answer_digest}"]
        command = f"sase bead return {bead_id}"
        timeout = max(self.timeout, RETURN_TIMEOUT_SECONDS)
        proc = self._run([*args, *receipt], command=command, timeout=timeout)
        if receipt and _refused_option(proc, receipt[0]):
            proc = self._run(args, command=command, timeout=timeout)
        if proc.returncode != 0:
            detail = proc.stderr.strip().removeprefix("Error:").strip()
            raise SaseError(
                f"`sase bead return {bead_id}` failed (exit {proc.returncode}): "
                f"{detail or 'no error output'}"
            )

    def _run(
        self, args: Sequence[str], *, command: str, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        argv = [self.executable(), *args]
        try:
            return subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=self.env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except FileNotFoundError as exc:
            raise SaseNotFoundError(f"could not run `{argv[0]}`: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise SaseError(
                f"`{command}` timed out after {timeout:g}s",
                hint="rerun it by hand to see where sase stalls",
            ) from exc

    def _run_json(self, args: Sequence[str]) -> Any:
        command = f"sase {' '.join(args)}"
        proc = self._run(args, command=command, timeout=self.timeout)
        if proc.returncode != 0:
            lines = [line for line in proc.stderr.splitlines() if line.strip()]
            detail = lines[-1].strip() if lines else "no error output"
            raise SaseError(
                f"`{command}` failed (exit {proc.returncode}): {detail}",
                hint="rerun it by hand to see the whole error",
            )
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise SaseError(f"`{command}` printed invalid JSON: {exc}") from exc


__all__ = [
    "DEFAULT_SASE_BIN",
    "RunPhase",
    "SaseAgent",
    "SaseClient",
    "SaseError",
    "SaseNotFoundError",
    "SaseProject",
    "SaseRepo",
]
