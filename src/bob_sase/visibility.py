"""Who can read a SASE project's bead store: public, private, or unknown.

A dispatched Bob task would become a bead, and a bead's text lands in the
project's bead store. ``sase bob scan`` refuses to route a task to a public
store unless the project is in ``bob_sase.public_ok``, and it **fails
closed**: an unknown visibility holds every task, ``public_ok`` or not.

Where the answer comes from, in order:

1. **SASE repo metadata** (``sase repo list --all --json``): the store is the
   project's ``beads`` sidecar, else (an in-tree store) its primary repo. A
   ``visibility`` or ``private`` field there is used as-is.
2. **A local cache** of earlier ``gh`` answers, under sase-bob's state dir
   (never the vault), fresh for :data:`CACHE_TTL`.
3. **``gh repo view <owner/repo> --json visibility``**, whose answer is cached.

Anything else (no GitHub remote, no ``gh``, a ``gh`` error) is ``unknown``,
including an expired cached answer whose refresh failed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from bob_sase.journal import state_dir
from bob_sase.sase_client import SaseProject, SaseRepo

Visibility = Literal["public", "private", "unknown"]
VisibilitySource = Literal["metadata", "cache", "gh", "none"]

CACHE_FILE: Final = "store_visibility.json"
CACHE_SCHEMA_VERSION: Final = 1
CACHE_TTL: Final = timedelta(days=1)
GH_TIMEOUT_SECONDS: Final = 20.0
#: The bead store sidecar's name in ``sase repo list``.
BEADS_REPO: Final = "beads"

_GITHUB_REMOTE = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|https?://github\.com/)"
    r"(?P<slug>[\w.-]+/[\w.-]+?)(?:\.git)?/?$"
)
_GH_PROJECT_KEY = re.compile(r"^gh_(?P<owner>[\w.-]+?)__(?P<repo>[\w.-]+)$")


@dataclass(frozen=True)
class StoreVisibility:
    """One project's bead store and who can read it."""

    repo: str | None
    visibility: Visibility
    source: VisibilitySource
    detail: str | None = None

    @property
    def treated_public(self) -> bool:
        """Fail closed: unknown might be public (🌐), so it is never private."""
        return self.visibility != "private"

    @property
    def glyph(self) -> str:
        return "🔒" if self.visibility == "private" else "🌐"

    def to_json(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "visibility": self.visibility,
            "source": self.source,
            "detail": self.detail,
        }


def github_slug(remote: str | None) -> str | None:
    """``owner/repo`` for a GitHub remote URL; ``None`` for anything else."""
    if not remote:
        return None
    match = _GITHUB_REMOTE.match(remote.strip())
    return match.group("slug") if match else None


class VisibilityResolver:
    """Resolve bead-store visibility per project, memoized for one scan."""

    def __init__(
        self,
        repos: Iterable[SaseRepo],
        *,
        env: Mapping[str, str] | None = None,
        gh_bin: str = "gh",
        now: datetime | None = None,
        ttl: timedelta = CACHE_TTL,
    ) -> None:
        self.repos = tuple(repos)
        self.env = dict(os.environ if env is None else env)
        self.gh_bin = gh_bin
        self.now = now or datetime.now(UTC)
        self.ttl = ttl
        self.cache_path = state_dir(self.env) / CACHE_FILE
        self._expired: set[str] = set()
        self._cache = self._load_cache()
        self._resolved: dict[str, StoreVisibility] = {}

    def for_project(self, project: SaseProject) -> StoreVisibility:
        if project.key not in self._resolved:
            self._resolved[project.key] = self._resolve(project)
        return self._resolved[project.key]

    def _resolve(self, project: SaseProject) -> StoreVisibility:
        store = self._store_repo(project)
        if store is not None:
            declared = _declared(store.raw)
            slug = github_slug(store.remote_url)
            if declared is not None:
                return StoreVisibility(slug or store.name, declared, "metadata")
            if slug is not None:
                return self._lookup(slug)
            if store.kind != "primary":
                return StoreVisibility(
                    store.name, "unknown", "none", "the bead store has no GitHub remote"
                )
        # No sidecar: the store lives in the primary repo, named by the key.
        slug = _slug_from_key(project.key)
        if slug is None:
            return StoreVisibility(
                None, "unknown", "none", "no GitHub remote for the bead store"
            )
        return self._lookup(slug)

    def _store_repo(self, project: SaseProject) -> SaseRepo | None:
        mine = [repo for repo in self.repos if repo.project_key == project.key]
        for repo in mine:
            if repo.name == BEADS_REPO and repo.kind == "sidecar":
                return repo
        for repo in mine:
            if repo.kind == "primary":
                return repo
        return None

    def _lookup(self, slug: str) -> StoreVisibility:
        cached = self._cache.get(slug)
        if cached is not None:
            return StoreVisibility(slug, cached, "cache")
        gh = shutil.which(self.gh_bin, path=self.env.get("PATH"))
        if gh is None:
            return StoreVisibility(slug, "unknown", "none", "`gh` is not installed")
        try:
            proc = subprocess.run(
                [gh, "repo", "view", slug, "--json", "visibility"],
                capture_output=True,
                text=True,
                timeout=GH_TIMEOUT_SECONDS,
                env=self.env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return StoreVisibility(
                slug, "unknown", "gh", f"`gh repo view` failed: {exc}"
            )
        visibility = _from_gh(proc.stdout) if proc.returncode == 0 else None
        if visibility is None:
            lines = [line for line in proc.stderr.splitlines() if line.strip()]
            detail = lines[-1].strip() if lines else "no visibility in its answer"
            why = "`gh repo view`"
            if slug in self._expired:
                why = "the cached answer expired and `gh repo view` failed"
            return StoreVisibility(slug, "unknown", "gh", f"{why}: {detail}")
        self._remember(slug, visibility)
        return StoreVisibility(slug, visibility, "gh")

    # ------------------------------------------------------------------ #
    # Cache (best-effort: a cache that cannot be read or written is ignored)
    # ------------------------------------------------------------------ #

    def _load_cache(self) -> dict[str, Visibility]:
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        repos = data.get("repos") if isinstance(data, Mapping) else None
        if not isinstance(repos, Mapping):
            return {}
        fresh: dict[str, Visibility] = {}
        for slug, entry in repos.items():
            if not isinstance(entry, Mapping):
                continue
            visibility = entry.get("visibility")
            checked = _when(entry.get("checked_at"))
            if visibility not in ("public", "private") or checked is None:
                continue
            if self.now - checked <= self.ttl:
                fresh[str(slug)] = visibility
            else:
                self._expired.add(str(slug))
        return fresh

    def _remember(self, slug: str, visibility: Visibility) -> None:
        self._cache[slug] = visibility
        try:
            current = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            current = {}
        repos = current.get("repos") if isinstance(current, Mapping) else None
        entries = dict(repos) if isinstance(repos, Mapping) else {}
        entries[slug] = {
            "visibility": visibility,
            "checked_at": self.now.isoformat(timespec="seconds"),
        }
        payload = {"schema_version": CACHE_SCHEMA_VERSION, "repos": entries}
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            tmp.replace(self.cache_path)
        except OSError:
            return


def _declared(raw: Mapping[str, Any]) -> Visibility | None:
    visibility = raw.get("visibility")
    if isinstance(visibility, str):
        word = visibility.strip().lower()
        if word == "public":
            return "public"
        if word in ("private", "internal"):
            return "private"
    private = raw.get("private")
    if isinstance(private, bool):
        return "private" if private else "public"
    return None


def _from_gh(stdout: str) -> Visibility | None:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, Mapping):
        return None
    return _declared({"visibility": data.get("visibility")})


def _slug_from_key(key: str) -> str | None:
    match = _GH_PROJECT_KEY.match(key)
    if match is None:
        return None
    return f"{match.group('owner')}/{match.group('repo')}"


def _when(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


__all__ = [
    "CACHE_FILE",
    "CACHE_TTL",
    "StoreVisibility",
    "Visibility",
    "VisibilityResolver",
    "github_slug",
]
