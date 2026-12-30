"""Who can read a SASE project's bead store: public, private, or unknown.

A dispatched Bob task would become a bead, and a bead's text lands in the
project's bead store. ``sase bob scan`` refuses to route a task to a public
store unless ``bob_sase.allow_public`` is explicitly true, and it **fails
closed**: an unknown visibility holds every task, whatever the switch says.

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

import inspect
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any, Final, Literal, cast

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
#: Required output stores per dispatch mode (every store must be private for 🔒).
MODE_STORES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "direct": ("beads", "agents", "primary"),
        "plan": ("beads", "plans", "agents", "primary"),
        "research": ("beads", "research", "agents"),
    }
)
_REQUEST_TO_DISPATCH_MODE: Final[Mapping[str, str]] = MappingProxyType(
    {
        "agent": "direct",
        "direct": "direct",
        "plan": "plan",
        "research": "research",
    }
)


def dispatch_mode(mode: str | None) -> str:
    """Normalize an active Bob tag or internal mode into ``direct|plan|research``."""
    if mode is None:
        return "direct"
    return _REQUEST_TO_DISPATCH_MODE.get(mode, mode)


_GITHUB_REMOTE = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|https?://github\.com/)"
    r"(?P<slug>[\w.-]+/[\w.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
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
        self._canonical: dict[str, str] = {}
        self._cache = self._load_cache()
        self._resolved: dict[str, StoreVisibility] = {}
        self._resolved_stores: dict[tuple[str, str], StoreVisibility] = {}
        self._resolved_modes: dict[tuple[str, str], StoreVisibility] = {}
        self._resolved_tuples: dict[tuple[str, tuple[str, ...]], StoreVisibility] = {}

    def for_project(self, project: SaseProject) -> StoreVisibility:
        if project.key not in self._resolved:
            self._resolved[project.key] = self._resolve(project)
        return self._resolved[project.key]

    def for_store(
        self,
        project: SaseProject,
        store: str,
        *,
        fresh: bool = False,
        timeout: float = GH_TIMEOUT_SECONDS,
    ) -> StoreVisibility:
        """Resolve one output store (beads, plans, research, agents, primary)."""
        key = (project.key, store)
        if not fresh and key in self._resolved_stores:
            return self._resolved_stores[key]
        resolved = self._resolve_store(project, store, fresh=fresh, timeout=timeout)
        self._resolved_stores[key] = resolved
        return resolved

    def for_stores(
        self, project: SaseProject, stores: Sequence[str]
    ) -> StoreVisibility:
        """Fail-closed visibility across an explicit tuple of output stores.

        - ``private`` ONLY when every required store is proven ``private``.
        - ``unknown`` when ANY required store is ``unknown`` (naming which store
          failed in ``detail``).
        - ``public`` when none is ``unknown`` and at least one is ``public``
          (naming every public store in ``detail``).
        """
        names = tuple(stores)
        if not names:
            return StoreVisibility(None, "unknown", "none", "no output stores to check")
        key = (project.key, names)
        if key in self._resolved_tuples:
            return self._resolved_tuples[key]
        resolved = [(name, self.for_store(project, name)) for name in names]
        unknowns = [
            (name, vis) for name, vis in resolved if vis.visibility == "unknown"
        ]
        if unknowns:
            detail = "; ".join(
                f"{name}: {vis.detail}" if vis.detail else f"{name} visibility unknown"
                for name, vis in unknowns
            )
            result = StoreVisibility(
                unknowns[0][1].repo, "unknown", unknowns[0][1].source, detail
            )
        else:
            publics = [
                (name, vis) for name, vis in resolved if vis.visibility == "public"
            ]
            if publics:
                public_names = ", ".join(name for name, _ in publics)
                prefix = "public store" if len(publics) == 1 else "public stores"
                source = _aggregate_source(vis.source for _, vis in publics)
                result = StoreVisibility(
                    publics[0][1].repo,
                    "public",
                    source,
                    f"{prefix}: {public_names}",
                )
            else:
                source = _aggregate_source(vis.source for _, vis in resolved)
                result = StoreVisibility(resolved[0][1].repo, "private", source, None)
        self._resolved_tuples[key] = result
        return result

    def for_project_mode(
        self, project: SaseProject, mode: str = "direct"
    ) -> StoreVisibility:
        """Fail-closed visibility across every output store required by ``mode``."""
        canonical = dispatch_mode(mode)
        stores = MODE_STORES.get(canonical)
        if stores is None:
            return StoreVisibility(None, "unknown", "none", f"unknown mode {mode!r}")
        key = (project.key, canonical)
        if key in self._resolved_modes:
            return self._resolved_modes[key]
        result = self.for_stores(project, stores)
        self._resolved_modes[key] = result
        return result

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

    def _resolve_store(
        self, project: SaseProject, store: str, *, fresh: bool, timeout: float
    ) -> StoreVisibility:
        mine = [repo for repo in self.repos if repo.project_key == project.key]
        if store == "primary":
            primary = next((repo for repo in mine if repo.kind == "primary"), None)
            if primary is not None:
                declared = _declared(primary.raw)
                slug = github_slug(primary.remote_url) or _slug_from_key(project.key)
                if declared is not None:
                    return StoreVisibility(slug or primary.name, declared, "metadata")
                if slug is not None:
                    return self._lookup(slug, fresh=fresh, timeout=timeout)
                return StoreVisibility(
                    primary.name,
                    "unknown",
                    "none",
                    "primary has no GitHub remote",
                )
            slug = _slug_from_key(project.key)
            if slug is None:
                return StoreVisibility(
                    None, "unknown", "none", "no GitHub remote for primary"
                )
            return self._lookup(slug, fresh=fresh, timeout=timeout)

        sidecar = next(
            (repo for repo in mine if repo.kind == "sidecar" and repo.name == store),
            None,
        )
        if sidecar is not None:
            declared = _declared(sidecar.raw)
            slug = github_slug(sidecar.remote_url)
            if declared is not None:
                return StoreVisibility(slug or sidecar.name, declared, "metadata")
            if slug is not None:
                return self._lookup(slug, fresh=fresh, timeout=timeout)
            return StoreVisibility(
                sidecar.name,
                "unknown",
                "none",
                f"the {store} store has no GitHub remote",
            )
        # No dedicated sidecar: in-tree storage lives in the primary repo.
        return self.for_store(project, "primary", fresh=fresh, timeout=timeout)

    def _store_repo(self, project: SaseProject) -> SaseRepo | None:
        mine = [repo for repo in self.repos if repo.project_key == project.key]
        for repo in mine:
            if repo.name == BEADS_REPO and repo.kind == "sidecar":
                return repo
        for repo in mine:
            if repo.kind == "primary":
                return repo
        return None

    def report_repo(
        self, slug: str, *, public_bead: bool, timeout: float
    ) -> tuple[SaseRepo | None, Visibility]:
        """Match only a research sidecar. Retry a missing name after a rename."""

        def matches(name: str) -> list[SaseRepo]:
            return [
                repo
                for repo in self.repos
                if repo.kind == "sidecar"
                and repo.name == "research"
                and (github_slug(repo.remote_url) or "").casefold() == name.casefold()
            ]

        found = matches(slug)
        visibility: Visibility = "unknown"
        if not found:
            # Old cache entries know visibility alone.
            visibility = self._lookup(
                slug,
                fresh=slug not in self._canonical,
                timeout=timeout,
                resolve_name=True,
            ).visibility
            if slug in self._canonical:
                found = matches(self._canonical[slug])
        elif public_bead:
            visibility = (
                _declared(found[0].raw) if len(found) == 1 else None
            ) or self._lookup(slug, timeout=timeout).visibility
        return (found[0] if len(found) == 1 else None), visibility

    def _lookup(
        self,
        slug: str,
        *,
        fresh: bool = False,
        timeout: float = GH_TIMEOUT_SECONDS,
        resolve_name: bool = False,
    ) -> StoreVisibility:
        cached = None if fresh else self._cache.get(slug)
        if cached is not None:
            return StoreVisibility(slug, cached, "cache")
        gh = shutil.which(self.gh_bin, path=self.env.get("PATH"))
        if gh is None:
            return StoreVisibility(slug, "unknown", "none", "`gh` is not installed")
        fields = "visibility,nameWithOwner" if resolve_name else "visibility"
        try:
            proc = subprocess.run(
                [gh, "repo", "view", slug, "--json", fields],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=self.env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return StoreVisibility(
                slug, "unknown", "gh", f"`gh repo view` failed: {exc}"
            )
        visibility, canonical = (
            _from_gh(proc.stdout) if proc.returncode == 0 else (None, None)
        )
        if visibility is None:
            lines = [line for line in proc.stderr.splitlines() if line.strip()]
            detail = lines[-1].strip() if lines else "no visibility in its answer"
            why = "`gh repo view`"
            if slug in self._expired:
                why = "the cached answer expired and `gh repo view` failed"
            return StoreVisibility(slug, "unknown", "gh", f"{why}: {detail}")
        self._canonical.pop(slug, None)
        if canonical:
            self._canonical[slug] = canonical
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
                canonical = entry.get("nameWithOwner")
                if isinstance(canonical, str) and canonical:
                    self._canonical[str(slug)] = canonical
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
        if slug in self._canonical:
            entries[slug]["nameWithOwner"] = self._canonical[slug]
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


def _from_gh(stdout: str) -> tuple[Visibility | None, str | None]:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None, None
    if not isinstance(data, Mapping):
        return None, None
    canonical = data.get("nameWithOwner")
    return _declared(data), canonical if isinstance(canonical, str) else None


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


def _aggregate_source(sources: Iterable[VisibilitySource]) -> VisibilitySource:
    seen = set(sources)
    for candidate in ("gh", "cache", "metadata"):
        if candidate in seen:
            return cast(VisibilitySource, candidate)
    return "none"


def _accepts_mode(fn: Callable[..., StoreVisibility]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    positional = 0
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
        elif param.kind is inspect.Parameter.KEYWORD_ONLY and param.name == "mode":
            return True
    return positional >= 2


def _accepts_stores(fn: Callable[..., StoreVisibility]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "stores":
            return True
    return False


type VisibilityLookup = (
    Callable[[SaseProject], StoreVisibility]
    | Callable[[SaseProject, str], StoreVisibility]
    | VisibilityResolver
)


def resolve_store_visibility(
    visibility: VisibilityLookup,
    project: SaseProject,
    mode: str | None = None,
    *,
    stores: Sequence[str] | None = None,
) -> StoreVisibility:
    """Call a resolver or callable with ``stores``/``mode`` when supported."""
    canonical = dispatch_mode(mode)
    if isinstance(visibility, VisibilityResolver):
        if stores is not None:
            return visibility.for_stores(project, stores)
        return visibility.for_project_mode(project, canonical)
    if stores is not None and _accepts_stores(visibility):
        resolved_with_stores: StoreVisibility = cast(Any, visibility)(
            project, canonical, stores=stores
        )
        return resolved_with_stores
    if _accepts_mode(visibility):
        return cast(Callable[[SaseProject, str], StoreVisibility], visibility)(
            project, canonical
        )
    return cast(Callable[[SaseProject], StoreVisibility], visibility)(project)


__all__ = [
    "CACHE_FILE",
    "CACHE_TTL",
    "MODE_STORES",
    "StoreVisibility",
    "Visibility",
    "VisibilityLookup",
    "VisibilityResolver",
    "dispatch_mode",
    "github_slug",
    "resolve_store_visibility",
]
