"""The ``bob_sase:`` config block.

Defaults ship in ``default_config.yml`` (the ``sase_config`` entry point), and
sase merges them under the user's own ``sase.yml``. This module reads the
merged block and validates it. It never raises on bad config: every problem
becomes an ``issues`` line that ``sase bob doctor`` reports, and the offending
key falls back to its default.

``sase`` is imported lazily, inside :func:`load_config`, so importing this
module (and the ``sase bob`` command module) stays cheap.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib import resources
from types import MappingProxyType
from typing import Any

import yaml

CONFIG_KEY = "bob_sase"
DEFAULT_BOB_BIN = "bob"
KNOWN_KEYS = ("bob_bin", "public_ok", "routes")


def _empty_routes() -> Mapping[str, str]:
    return MappingProxyType({})


@dataclass(frozen=True)
class BobSaseConfig:
    """Effective ``bob_sase:`` settings plus any problems found reading them."""

    bob_bin: str = DEFAULT_BOB_BIN
    public_ok: tuple[str, ...] = ()
    routes: Mapping[str, str] = field(default_factory=_empty_routes)
    source: str = "defaults"
    issues: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        """A JSON-safe summary for ``status`` and ``doctor``."""
        return {
            "source": self.source,
            "bob_bin": self.bob_bin,
            "public_ok": list(self.public_ok),
            "routes": dict(self.routes),
            "issues": list(self.issues),
        }


def parse_config(block: object, *, source: str) -> BobSaseConfig:
    """Validate one raw ``bob_sase:`` block into a :class:`BobSaseConfig`."""
    issues: list[str] = []
    if block is None:
        block = {}
    if not isinstance(block, Mapping):
        return BobSaseConfig(
            source=source,
            issues=(f"{CONFIG_KEY}: expected a mapping, got {_type_name(block)}",),
        )

    for key in block:
        if key not in KNOWN_KEYS:
            issues.append(_unknown_key_issue(str(key)))

    bob_bin = _read(block, "bob_bin", DEFAULT_BOB_BIN, _as_bob_bin, issues)
    no_projects: tuple[str, ...] = ()
    public_ok = _read(block, "public_ok", no_projects, _as_project_list, issues)
    routes = _read(block, "routes", _empty_routes(), _as_routes, issues)
    return BobSaseConfig(
        bob_bin=bob_bin,
        public_ok=public_ok,
        routes=routes,
        source=source,
        issues=tuple(issues),
    )


def load_config(root: Mapping[str, Any] | None = None) -> BobSaseConfig:
    """Return the effective config.

    With ``root`` (a whole merged sase config), read its ``bob_sase:`` block.
    Without it, ask the installed sase for its merged config, falling back to
    this package's own defaults when sase cannot load one.
    """
    if root is not None:
        return parse_config(root.get(CONFIG_KEY), source="sase config")
    try:
        from sase.config import load_merged_config

        merged = load_merged_config()
    except Exception as exc:  # sase missing or its config unreadable
        defaults = load_packaged_defaults()
        return BobSaseConfig(
            bob_bin=defaults.bob_bin,
            public_ok=defaults.public_ok,
            routes=defaults.routes,
            source="packaged defaults",
            issues=(
                *defaults.issues,
                f"could not load the merged sase config ({exc}); "
                "using bob-sase's packaged defaults",
            ),
        )
    if not isinstance(merged, Mapping):
        return parse_config(None, source="sase config")
    return parse_config(merged.get(CONFIG_KEY), source="sase config")


def load_packaged_defaults() -> BobSaseConfig:
    """Parse this package's ``default_config.yml``."""
    text = resources.files("bob_sase").joinpath("default_config.yml").read_text()
    raw = yaml.safe_load(text) or {}
    block = raw.get(CONFIG_KEY) if isinstance(raw, Mapping) else None
    return parse_config(block, source="packaged defaults")


# --------------------------------------------------------------------------- #
# Coercers: each returns the typed value or raises ValueError with a reason.
# --------------------------------------------------------------------------- #


def _read[T](
    block: Mapping[Any, Any],
    key: str,
    default: T,
    coerce: Callable[[object], T],
    issues: list[str],
) -> T:
    if key not in block or block[key] is None:
        return default
    try:
        return coerce(block[key])
    except ValueError as exc:
        issues.append(f"{CONFIG_KEY}.{key}: {exc}; using the default")
        return default


def _as_bob_bin(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected a non-empty string (an executable name or path)")
    return value.strip()


def _as_project_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ValueError("expected a list of SASE project names")
    return tuple(dict.fromkeys(item.strip() for item in value))


def _as_routes(value: object) -> Mapping[str, str]:
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
        for k, v in value.items()
    ):
        raise ValueError("expected a mapping of Bob note stem -> SASE project name")
    return MappingProxyType({k.strip(): v.strip() for k, v in value.items()})


def _unknown_key_issue(key: str) -> str:
    close = difflib.get_close_matches(key, KNOWN_KEYS, n=1)
    hint = f" (did you mean `{close[0]}`?)" if close else ""
    return f"{CONFIG_KEY}.{key}: unknown key{hint}; it is ignored"


def _type_name(value: object) -> str:
    return type(value).__name__


__all__ = [
    "CONFIG_KEY",
    "DEFAULT_BOB_BIN",
    "KNOWN_KEYS",
    "BobSaseConfig",
    "load_config",
    "load_packaged_defaults",
    "parse_config",
]
