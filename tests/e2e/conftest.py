"""Collect ``e2e`` tests only against an explicit debug ``bob``.

Default pytest skips these tests when ``BOB_E2E_BIN`` is unset, so ordinary
``just test`` / ``just check`` stay fake-bob-only. ``just e2e`` requires the
variable and never falls back to PATH.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from e2e.harness import Suite

import pytest

from bob_sase.bob_client import parse_agents_verbs

REQUIRED_VERBS = frozenset(
    {"bind", "list", "requests", "show", "update", "anchor", "refuse"}
)

_SETUP = (
    "just e2e needs BOB_E2E_BIN set to an absolute debug bob executable. "
    "From the bob-cli checkout: cargo build --locked --bin bob && "
    'BOB_E2E_BIN="$(pwd)/target/debug/bob" just e2e '
    "(run just e2e from the sase-bob checkout). It never falls back to PATH."
)


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if os.environ.get("BOB_E2E_BIN"):
        return
    skip = pytest.mark.skip(reason="BOB_E2E_BIN unset; e2e needs a debug bob")
    for item in items:
        if item.get_closest_marker("e2e"):
            item.add_marker(skip)


def _fail_setup(detail: str) -> None:
    pytest.fail(f"{detail}\n{_SETUP}")


@pytest.fixture(scope="session")
def bob_e2e_bin() -> Path:
    """The configured debug bob; verbs checked via ``agents --help``."""
    raw = os.environ.get("BOB_E2E_BIN", "").strip()
    if not raw:
        _fail_setup("BOB_E2E_BIN is unset.")
    path = Path(raw)
    if not path.is_absolute():
        _fail_setup(f"BOB_E2E_BIN must be an absolute path, got {raw!r}.")
    if not path.is_file() or not os.access(path, os.X_OK):
        which = shutil.which("bob")
        extra = f" (PATH has {which})" if which else ""
        _fail_setup(f"BOB_E2E_BIN is not an executable file: {path}{extra}.")
    help_proc = subprocess.run(
        [str(path), "agents", "--help"],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin", "NO_COLOR": "1"},
        timeout=30,
    )
    if help_proc.returncode != 0:
        _fail_setup(
            f"`{path} agents --help` failed (exit {help_proc.returncode}): "
            f"{help_proc.stderr.strip() or help_proc.stdout.strip() or 'no output'}"
        )
    verbs = parse_agents_verbs(help_proc.stdout)
    missing = sorted(REQUIRED_VERBS - verbs)
    if missing:
        _fail_setup(
            f"`{path} agents --help` is missing {missing}; this suite needs "
            "a bob-cli with the dispatch verbs (bind, anchor, refuse, …)."
        )
    return path


@pytest.fixture
def e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bob_e2e_bin: Path
) -> Iterator[Suite]:
    from e2e.harness import Suite

    suite = Suite(tmp_path, monkeypatch, bob_e2e_bin)
    suite.setup()
    yield suite
