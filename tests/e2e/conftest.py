"""Collect ``e2e`` tests only against an explicit debug ``bob``.

Default pytest skips these tests when ``BOB_E2E_BIN`` is unset, so ordinary
``just test`` / ``just check`` stay fake-bob-only. ``just e2e`` requires the
variable and never falls back to PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from e2e.harness import Suite

import pytest

from bob_sase.bob_client import parse_agents_verbs

REQUIRED_VERBS = frozenset(
    {"bind", "list", "requests", "show", "update", "anchor", "refuse", "redo"}
)

_SETUP = (
    "just e2e needs BOB_E2E_BIN set to an absolute debug bob executable. "
    "From the bob-cli checkout: cargo build --locked --bin bob && "
    'BOB_E2E_BIN="$(pwd)/target/debug/bob" just e2e '
    "(run just e2e from the sase-bob checkout). "
    "If CARGO_TARGET_DIR is set, use $CARGO_TARGET_DIR/debug/bob. "
    "It never falls back to PATH."
)

_SOURCE_SETUP = (
    "just e2e needs this checkout's source SASE and matching sase-core installed. "
    "Open sase and sase-core with /sase_repo, then run from the sase-bob checkout: "
    "SASE_PYTHON_PATH=<sase-source> SASE_RUST_CORE_PATH=<sase-core> "
    "just install-venv; rebuild bob-cli with `cargo build --locked --bin bob`; "
    "then set BOB_E2E_BIN to its absolute target/debug/bob path and run `just e2e`."
)


def _explicit_gateway(config: pytest.Config) -> bool:
    return any(
        Path(arg.split("::", 1)[0]).name == "test_real_sase_gateway.py"
        for arg in config.args
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if os.environ.get("BOB_E2E_BIN"):
        return
    skip = pytest.mark.skip(reason="BOB_E2E_BIN unset; e2e needs a debug bob")
    for item in items:
        if item.path.name == "test_real_sase_gateway.py" and _explicit_gateway(config):
            continue
        if item.get_closest_marker("e2e"):
            item.add_marker(skip)


def _fail_setup(detail: str) -> None:
    pytest.fail(f"{detail}\n{_SETUP}")


def _fail_source_setup(detail: str) -> None:
    pytest.fail(f"{detail}\n{_SOURCE_SETUP}")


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
        cargo_dir = os.environ.get("CARGO_TARGET_DIR", "").strip()
        if cargo_dir:
            extra += (
                f" CARGO_TARGET_DIR is {cargo_dir}; debug bob lands at "
                f"{Path(cargo_dir) / 'debug' / 'bob'}."
            )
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


@pytest.fixture(scope="session")
def source_sase_runtime(
    bob_e2e_bin: Path, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Path]:
    """Require the e2e venv to load source SASE, this plugin, and a live binding."""
    del bob_e2e_bin
    sase_source = _source_path("SASE_PYTHON_PATH")
    core_source = _source_path("SASE_RUST_CORE_PATH")
    bob_source = Path(__file__).resolve().parents[2]
    python = Path(os.path.abspath(sys.executable))
    cli = python.parent / "sase"
    if not cli.is_file() or not os.access(cli, os.X_OK):
        _fail_source_setup(f"the e2e venv has no executable SASE CLI beside {python}.")

    probe = r"""
import json
from pathlib import Path
import sys

import bob_sase
import sase
import sase_core_rs
from sase.core.rust import require_rust_binding

binding = require_rust_binding("validate_task_type_field_values")
print(json.dumps({
    "python": str(Path(sys.executable).resolve()),
    "sase": str(Path(sase.__file__).resolve()),
    "bob_sase": str(Path(bob_sase.__file__).resolve()),
    "binding": str(Path(sase_core_rs.__file__).resolve()),
    "binding_callable": callable(binding),
}))
"""
    probe_home = tmp_path_factory.mktemp("e2e-source-probe")
    env = {
        "PATH": os.pathsep.join((str(python.parent), "/usr/bin", "/bin")),
        "HOME": str(probe_home),
        "SASE_HOME": str(probe_home / ".sase"),
        "XDG_CONFIG_HOME": str(probe_home / ".config"),
        "XDG_CACHE_HOME": str(probe_home / ".cache"),
        "XDG_STATE_HOME": str(probe_home / ".state"),
        "SASE_PYTHON_PATH": str(sase_source),
        "SASE_RUST_CORE_PATH": str(core_source),
    }
    proc = subprocess.run(
        [str(python), "-I", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=30,
    )
    if proc.returncode != 0:
        _fail_source_setup(
            "the e2e venv could not load its SASE Rust binding: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        report = json.loads(proc.stdout)
        loaded_sase = Path(report["sase"]).resolve()
        loaded_bob = Path(report["bob_sase"]).resolve()
        binding = Path(report["binding"]).resolve()
    except (KeyError, json.JSONDecodeError, TypeError) as exc:
        _fail_source_setup(f"the e2e source probe returned an invalid report: {exc}")
    if not loaded_sase.is_relative_to((sase_source / "src").resolve()):
        _fail_source_setup(
            f"the e2e venv loaded SASE from {loaded_sase}, not {sase_source}."
        )
    if not loaded_bob.is_relative_to((bob_source / "src").resolve()):
        _fail_source_setup(
            f"the e2e venv loaded sase-bob from {loaded_bob}, not {bob_source}."
        )
    if not report.get("binding_callable") or not binding.is_file():
        _fail_source_setup("the e2e venv has no usable sase_core_rs binding.")

    version = subprocess.run(
        [str(cli), "version"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=30,
    )
    if version.returncode != 0:
        _fail_source_setup(f"the e2e venv SASE CLI failed: {version.stderr.strip()}")
    return {
        "python": python,
        "cli": cli,
        "sase_source": sase_source,
        "core_source": core_source,
        "bob_source": bob_source,
        "binding": binding,
    }


def _source_path(name: str) -> Path:
    raw = os.environ.get(name, "").strip()
    if not raw:
        _fail_source_setup(f"{name} is unset.")
    path = Path(raw)
    if not path.is_absolute() or not path.is_dir():
        _fail_source_setup(
            f"{name} must name an existing absolute checkout, got {raw!r}."
        )
    return path.resolve()


@pytest.fixture
def e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bob_e2e_bin: Path
) -> Iterator[Suite]:
    from e2e.harness import Suite

    suite = Suite(tmp_path, monkeypatch, bob_e2e_bin)
    suite.setup()
    yield suite


@pytest.fixture(scope="session")
def sase_gateway_bin(pytestconfig: pytest.Config) -> Path:
    """Keep ordinary debug-bob runs independent of the gateway checkout."""
    raw = os.environ.get("SASE_GATEWAY_BIN", "").strip()
    if not raw:
        if _explicit_gateway(pytestconfig):
            pytest.fail("explicit gateway tests require SASE_GATEWAY_BIN")
        pytest.skip("SASE_GATEWAY_BIN unset")
    path = Path(raw)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        pytest.fail("SASE_GATEWAY_BIN must be an absolute executable path")
    return path.resolve()


@pytest.fixture(scope="session")
def bob_plugins_source(sase_gateway_bin: Path) -> Path:
    root = _source_path("BOB_PLUGINS_SOURCE")
    for name in (
        "scripts/e2e-epic5-gateway-driver.cjs",
        "plugins/bob-ledger-tools/main.js",
    ):
        if not (root / name).is_file():
            pytest.fail(f"BOB_PLUGINS_SOURCE missing {name}")
    return root
