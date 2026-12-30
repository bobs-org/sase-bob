"""Tests for the Justfile ``install-venv`` source, wheel, and provider setup."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
JUSTFILE = REPO_ROOT / "Justfile"
RESEARCH_PROVIDER_GIT_URL = "git+https://github.com/sase-org/sase-research-artifacts"

_SETUP_ENV_VARS = (
    "SASE_PYTHON_PATH",
    "SASE_RUST_CORE_PATH",
    "SASE_CORE_WHEEL",
    "SASE_RESEARCH_ARTIFACTS_PATH",
)

_FAKE_UV_BODY = """
import json
import os
import pathlib
import stat
import sys

args = sys.argv[1:]
uv_log = pathlib.Path(os.environ["FAKE_UV_LOG"])
with uv_log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

def _write_exec(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

if args[:1] == ["venv"] and len(args) >= 2:
    venv_dir = pathlib.Path(args[-1])
    _write_exec(
        venv_dir / "bin" / "python",
        f"#!{sys.executable}\\n"
        "import json, os, pathlib, sys\\n"
        "log_file = pathlib.Path(os.environ['FAKE_PYTHON_LOG'])\\n"
        "with log_file.open('a', encoding='utf-8') as fh:\\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\\\n')\\n"
        "if sys.argv[1:] == ['-c', 'import sase_core_rs']:\\n"
        "    rc = int(os.environ.get('FAKE_IMPORT_CORE_RC', '0'))\\n"
        "    if rc != 0:\\n"
        "        sys.stderr.write('ImportError: wrong platform wheel\\\\n')\\n"
        "    raise SystemExit(rc)\\n"
        "raise SystemExit(0)\\n",
    )
    raise SystemExit(0)

if args[:2] == ["pip", "install"]:
    if "maturin" in args:
        if os.environ.get("FAKE_ALLOW_MATURIN") != "1":
            sys.stderr.write("error: maturin must not be installed in this mode\\n")
            raise SystemExit(99)
        py_idx = args.index("--python") + 1
        venv_dir = pathlib.Path(args[py_idx]).parent.parent
        _write_exec(
            venv_dir / "bin" / "maturin",
            f"#!{sys.executable}\\n"
            "import json, os, pathlib, sys\\n"
            "entry = {\\n"
            "    'argv': sys.argv[1:],\\n"
            "    'cwd': os.getcwd(),\\n"
            "    'virtual_env': os.environ.get('VIRTUAL_ENV'),\\n"
            "    'abi3': os.environ.get('PYO3_USE_ABI3_FORWARD_COMPATIBILITY'),\\n"
            "}\\n"
            "log_file = pathlib.Path(os.environ['FAKE_MATURIN_LOG'])\\n"
            "with log_file.open('a', encoding='utf-8') as fh:\\n"
            "    fh.write(json.dumps(entry) + '\\\\n')\\n"
            "allowed = os.environ.get('FAKE_ALLOW_MATURIN') == '1'\\n"
            "if not allowed or sys.argv[1:] != ['develop', '--release']:\\n"
            "    sys.stderr.write(f'error: bad maturin call: {sys.argv[1:]}\\\\n')\\n"
            "    raise SystemExit(98)\\n"
            "raise SystemExit(0)\\n",
        )
    git_prefix = "git+https://github.com/sase-org/sase-research-artifacts"
    if (
        os.environ.get("FAKE_FAIL_GIT_INSTALL") == "1"
        and any(arg.startswith(git_prefix) for arg in args)
    ):
        sys.stderr.write("error: simulated git install failure\\n")
        raise SystemExit(1)
    raise SystemExit(0)

sys.stderr.write(f"error: unexpected fake uv invocation: {args}\\n")
raise SystemExit(97)
"""

_FAILING_COMPILER_BODY = """
import json
import os
import pathlib
import sys

name = pathlib.Path(sys.argv[0]).name
log_path = os.environ.get("FAKE_COMPILER_LOG")
if log_path:
    with pathlib.Path(log_path).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"tool": name, "argv": sys.argv[1:]}) + "\\n")
sys.stderr.write(f"error: {name} must not be invoked: {sys.argv[1:]}\\n")
raise SystemExit(96)
"""

_TINY_PEP517_BACKEND = """
import pathlib
import zipfile

def _build(wheel_directory: str) -> str:
    dist = NAME.replace("-", "_")
    whl = pathlib.Path(wheel_directory) / f"{dist}-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr(f"{MOD}/__init__.py", "OK = True\\n")
        zf.writestr(
            f"{dist}-0.1.0.dist-info/METADATA",
            f"Metadata-Version: 2.1\\nName: {NAME}\\nVersion: 0.1.0\\n" + DEPS,
        )
        zf.writestr(
            f"{dist}-0.1.0.dist-info/WHEEL",
            (
                "Wheel-Version: 1.0\\nGenerator: tiny\\n"
                "Root-Is-Purelib: true\\nTag: py3-none-any\\n"
            ),
        )
        zf.writestr(f"{dist}-0.1.0.dist-info/RECORD", "")
    return whl.name

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    return _build(wheel_directory)

def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    return _build(wheel_directory)
"""


def _write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body.lstrip()}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _read_jsonl(path: Path) -> list[Any]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _make_sase_checkout(dest: Path, *, revision: str | None = None) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "pyproject.toml").write_text("[project]\nname = 'sase'\n", encoding="utf-8")
    if revision is not None:
        (dest / "sase-core-revision.txt").write_text(f"{revision}\n", encoding="utf-8")
    return dest


def _make_core_checkout(dest: Path) -> Path:
    (dest / "crates" / "sase_core_py").mkdir(parents=True, exist_ok=True)
    return dest


def _make_provider_checkout(dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "pyproject.toml").write_text(
        "[project]\nname = 'sase-research-artifacts'\n", encoding="utf-8"
    )
    return dest


def _make_fake_wheel(dest: Path, *, sha: str | None = None) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"fake-wheel-bytes")
    if sha is not None:
        (dest.parent / "sase-core-sha.txt").write_text(f"{sha}\n", encoding="utf-8")
    return dest


def _make_real_tiny_pkg(
    dest: Path, name: str, module: str, requires: tuple[str, ...] = ()
) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    deps_meta = "".join(f"Requires-Dist: {req}\n" for req in requires)
    deps_toml = ", ".join(f'"{req}"' for req in requires)
    (dest / "tiny_backend.py").write_text(
        f"NAME = {name!r}\nMOD = {module!r}\nDEPS = {deps_meta!r}\n"
        + _TINY_PEP517_BACKEND.lstrip(),
        encoding="utf-8",
    )
    dev_extra = (
        "[project.optional-dependencies]\ndev = []\n" if name == "sase-bob" else ""
    )
    (dest / "pyproject.toml").write_text(
        "[build-system]\n"
        "requires = []\n"
        'build-backend = "tiny_backend"\n'
        'backend-path = ["."]\n'
        "[project]\n"
        f'name = "{name}"\n'
        'version = "0.1.0"\n'
        f"dependencies = [{deps_toml}]\n" + dev_extra,
        encoding="utf-8",
    )
    return dest


def _make_real_core_wheel(
    dest: Path,
    *,
    init_py: str,
    version: str = "0.47.4",
    sha: str | None = None,
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("sase_core_rs/__init__.py", init_py)
        zf.writestr(
            f"sase_core_rs-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: sase-core-rs\nVersion: {version}\n",
        )
        zf.writestr(
            f"sase_core_rs-{version}.dist-info/WHEEL",
            (
                "Wheel-Version: 1.0\nGenerator: test\n"
                "Root-Is-Purelib: true\nTag: py3-none-any\n"
            ),
        )
        zf.writestr(f"sase_core_rs-{version}.dist-info/RECORD", "")
    if sha is not None:
        (dest.parent / "sase-core-sha.txt").write_text(f"{sha}\n", encoding="utf-8")
    return dest


@dataclass
class InstallHarness:
    repo_dir: Path
    bin_dir: Path
    uv_log: Path
    maturin_log: Path
    python_log: Path
    compiler_log: Path

    def run(
        self,
        env_overrides: Mapping[str, str] | None = None,
        *,
        allow_maturin: bool = False,
        fail_git_install: bool = False,
        import_core_rc: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        for key in _SETUP_ENV_VARS:
            env.pop(key, None)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["FAKE_UV_LOG"] = str(self.uv_log)
        env["FAKE_MATURIN_LOG"] = str(self.maturin_log)
        env["FAKE_PYTHON_LOG"] = str(self.python_log)
        env["FAKE_COMPILER_LOG"] = str(self.compiler_log)
        env["FAKE_ALLOW_MATURIN"] = "1" if allow_maturin else "0"
        env["FAKE_FAIL_GIT_INSTALL"] = "1" if fail_git_install else "0"
        env["FAKE_IMPORT_CORE_RC"] = str(import_core_rc)
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            ["just", "install-venv"],
            cwd=self.repo_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    @property
    def uv_calls(self) -> list[list[str]]:
        return _read_jsonl(self.uv_log)

    @property
    def maturin_calls(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.maturin_log)

    @property
    def python_calls(self) -> list[list[str]]:
        return _read_jsonl(self.python_log)

    @property
    def compiler_calls(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.compiler_log)


def _make_harness(tmp_path: Path, *, repo_name: str = "repo") -> InstallHarness:
    if shutil.which("just") is None:
        pytest.skip("just is not on PATH")
    repo_dir = tmp_path / repo_name
    repo_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(JUSTFILE, repo_dir / "Justfile")
    bin_dir = tmp_path / "fake-bin"
    _write_executable(bin_dir / "uv", _FAKE_UV_BODY)
    for tool in ("cargo", "rustc", "maturin"):
        _write_executable(bin_dir / tool, _FAILING_COMPILER_BODY)
    return InstallHarness(
        repo_dir=repo_dir,
        bin_dir=bin_dir,
        uv_log=tmp_path / "uv.jsonl",
        maturin_log=tmp_path / "maturin.jsonl",
        python_log=tmp_path / "python.jsonl",
        compiler_log=tmp_path / "compiler.jsonl",
    )


def test_pypi_default_leaves_pypi_setup_alone(tmp_path: Path) -> None:
    harness = _make_harness(tmp_path)
    stale_overrides = harness.repo_dir / ".venv" / "sase-overrides.txt"
    stale_overrides.parent.mkdir(parents=True)
    stale_overrides.write_text("-e /old/sase\n", encoding="utf-8")

    result = harness.run()

    assert result.returncode == 0, result.stderr
    assert not stale_overrides.exists()
    assert harness.uv_calls == [
        ["venv", ".venv"],
        ["pip", "install", "--python", ".venv/bin/python", "-e", ".[dev]"],
    ]
    assert harness.maturin_calls == []
    assert harness.compiler_calls == []
    assert harness.python_calls == []


def test_source_build_compiles_core_and_installs_git_provider(tmp_path: Path) -> None:
    harness = _make_harness(tmp_path)
    sase_dir = _make_sase_checkout(tmp_path / "sase")
    core_dir = _make_core_checkout(tmp_path / "sase-core")

    result = harness.run(
        {
            "SASE_PYTHON_PATH": str(sase_dir),
            "SASE_RUST_CORE_PATH": str(core_dir),
        },
        allow_maturin=True,
    )

    assert result.returncode == 0, result.stderr
    venv_path = (harness.repo_dir / ".venv").resolve()
    py = str(venv_path / "bin" / "python")
    overrides = (venv_path / "sase-overrides.txt").read_text(encoding="utf-8")
    assert overrides == f"-e {sase_dir.resolve()}\n"
    assert harness.uv_calls == [
        ["venv", ".venv"],
        [
            "pip",
            "install",
            "--python",
            py,
            "--overrides",
            str(venv_path / "sase-overrides.txt"),
            "-e",
            ".[dev]",
        ],
        ["pip", "install", "--python", py, "-e", str(sase_dir.resolve())],
        ["pip", "install", "--python", py, "maturin"],
        ["pip", "install", "--python", py, "--no-deps", "-e", str(sase_dir.resolve())],
        ["pip", "install", "--python", py, "--no-deps", RESEARCH_PROVIDER_GIT_URL],
    ]
    assert harness.maturin_calls == [
        {
            "argv": ["develop", "--release"],
            "cwd": str((core_dir / "crates" / "sase_core_py").resolve()),
            "virtual_env": str(venv_path),
            "abi3": "1",
        }
    ]
    assert harness.compiler_calls == []
    assert harness.python_calls == [["-c", "import sase_core_rs"]]
    assert str(core_dir.resolve()) in result.stdout


def test_source_build_uses_local_research_provider_path(tmp_path: Path) -> None:
    harness = _make_harness(tmp_path)
    sase_dir = _make_sase_checkout(tmp_path / "sase")
    core_dir = _make_core_checkout(tmp_path / "sase-core")
    provider_dir = _make_provider_checkout(tmp_path / "sase-research-artifacts")

    result = harness.run(
        {
            "SASE_PYTHON_PATH": str(sase_dir),
            "SASE_RUST_CORE_PATH": str(core_dir),
            "SASE_RESEARCH_ARTIFACTS_PATH": str(provider_dir),
        },
        allow_maturin=True,
    )

    assert result.returncode == 0, result.stderr
    venv_path = (harness.repo_dir / ".venv").resolve()
    py = str(venv_path / "bin" / "python")
    assert harness.uv_calls[-1] == [
        "pip",
        "install",
        "--python",
        py,
        "--no-deps",
        "-e",
        str(provider_dir.resolve()),
    ]
    assert all(RESEARCH_PROVIDER_GIT_URL not in call for call in harness.uv_calls)


@pytest.mark.parametrize("with_rust_core_path", [False, True])
def test_wheel_installs_in_one_pass_without_compiler(
    tmp_path: Path, with_rust_core_path: bool
) -> None:
    harness = _make_harness(tmp_path)
    sha = "5307ec6b6e25d865977fad8a887bc683807b4a26"
    sase_dir = _make_sase_checkout(tmp_path / "sase", revision=sha)
    wheel = _make_fake_wheel(
        tmp_path
        / "wheel-dir"
        / "sase_core_rs-0.47.4-cp312-abi3-manylinux_2_39_x86_64.whl",
        sha=sha,
    )
    env: dict[str, str] = {
        "SASE_PYTHON_PATH": str(sase_dir),
        "SASE_CORE_WHEEL": str(wheel),
    }
    if with_rust_core_path:
        env["SASE_RUST_CORE_PATH"] = str(_make_core_checkout(tmp_path / "sase-core"))

    result = harness.run(env, allow_maturin=False)

    assert result.returncode == 0, result.stderr
    venv_path = (harness.repo_dir / ".venv").resolve()
    py = str(venv_path / "bin" / "python")
    overrides = (venv_path / "sase-overrides.txt").read_text(encoding="utf-8")
    assert overrides == (
        f"-e {sase_dir.resolve()}\nsase-core-rs @ file://{wheel.resolve()}\n"
    )
    assert harness.uv_calls == [
        ["venv", ".venv"],
        [
            "pip",
            "install",
            "--python",
            py,
            "--overrides",
            str(venv_path / "sase-overrides.txt"),
            "--reinstall-package",
            "sase-core-rs",
            "-e",
            ".[dev]",
        ],
        ["pip", "install", "--python", py, "--no-deps", RESEARCH_PROVIDER_GIT_URL],
    ]
    assert harness.maturin_calls == []
    assert harness.compiler_calls == []
    assert harness.python_calls == [["-c", "import sase_core_rs"]]
    assert str(wheel.resolve()) in result.stdout
    assert "matches" in result.stdout
    assert sha in result.stdout
    assert result.stderr == ""


def test_wheel_uses_local_research_provider_path(tmp_path: Path) -> None:
    harness = _make_harness(tmp_path)
    sase_dir = _make_sase_checkout(tmp_path / "sase", revision="aaa111")
    wheel = _make_fake_wheel(
        tmp_path / "wheels" / "sase_core_rs-0.47.4.whl", sha="aaa111"
    )
    provider_dir = _make_provider_checkout(tmp_path / "provider")

    result = harness.run(
        {
            "SASE_PYTHON_PATH": str(sase_dir),
            "SASE_CORE_WHEEL": str(wheel),
            "SASE_RESEARCH_ARTIFACTS_PATH": str(provider_dir),
        }
    )

    assert result.returncode == 0, result.stderr
    venv_path = (harness.repo_dir / ".venv").resolve()
    py = str(venv_path / "bin" / "python")
    assert harness.uv_calls[-1] == [
        "pip",
        "install",
        "--python",
        py,
        "--no-deps",
        "-e",
        str(provider_dir.resolve()),
    ]


@pytest.mark.parametrize(
    ("case", "expected_tokens"),
    [
        ("wheel_only", ("SASE_CORE_WHEEL", "SASE_PYTHON_PATH")),
        ("wheel_and_core_no_python", ("SASE_CORE_WHEEL", "SASE_PYTHON_PATH")),
        ("python_only", ("SASE_PYTHON_PATH", "SASE_RUST_CORE_PATH", "SASE_CORE_WHEEL")),
        ("core_only", ("SASE_PYTHON_PATH", "SASE_RUST_CORE_PATH")),
    ],
)
def test_invalid_env_var_combinations_exit_2_before_install(
    tmp_path: Path, case: str, expected_tokens: tuple[str, ...]
) -> None:
    harness = _make_harness(tmp_path)
    sase_dir = _make_sase_checkout(tmp_path / "sase")
    core_dir = _make_core_checkout(tmp_path / "sase-core")
    wheel = _make_fake_wheel(tmp_path / "wheels" / "sase_core_rs-0.47.4.whl")

    envs: dict[str, dict[str, str]] = {
        "wheel_only": {"SASE_CORE_WHEEL": str(wheel)},
        "wheel_and_core_no_python": {
            "SASE_RUST_CORE_PATH": str(core_dir),
            "SASE_CORE_WHEEL": str(wheel),
        },
        "python_only": {"SASE_PYTHON_PATH": str(sase_dir)},
        "core_only": {"SASE_RUST_CORE_PATH": str(core_dir)},
    }

    result = harness.run(envs[case])

    assert result.returncode == 2
    for token in expected_tokens:
        assert token in result.stderr
    assert harness.uv_calls == []
    assert not (harness.repo_dir / ".venv").exists()


@pytest.mark.parametrize("kind", ["missing", "non_wheel_file", "directory_named_whl"])
def test_invalid_wheel_path_exits_2_before_install(tmp_path: Path, kind: str) -> None:
    harness = _make_harness(tmp_path)
    sase_dir = _make_sase_checkout(tmp_path / "sase")

    if kind == "missing":
        bad_wheel = tmp_path / "does-not-exist.whl"
    elif kind == "non_wheel_file":
        bad_wheel = tmp_path / "sase_core_rs-0.47.4.tar.gz"
        bad_wheel.write_text("not a wheel", encoding="utf-8")
    else:
        bad_wheel = tmp_path / "dir.whl"
        bad_wheel.mkdir()

    result = harness.run(
        {
            "SASE_PYTHON_PATH": str(sase_dir),
            "SASE_CORE_WHEEL": str(bad_wheel),
        }
    )

    assert result.returncode == 2
    assert str(bad_wheel) in result.stderr
    assert harness.uv_calls == []
    assert not (harness.repo_dir / ".venv").exists()


@pytest.mark.parametrize("kind", ["missing", "regular_file", "dir_without_pyproject"])
@pytest.mark.parametrize("use_wheel", [True, False])
def test_invalid_provider_path_exits_2_before_install(
    tmp_path: Path, kind: str, use_wheel: bool
) -> None:
    harness = _make_harness(tmp_path)
    sase_dir = _make_sase_checkout(tmp_path / "sase")
    core_dir = _make_core_checkout(tmp_path / "sase-core")
    wheel = _make_fake_wheel(tmp_path / "wheels" / "sase_core_rs-0.47.4.whl")

    if kind == "missing":
        bad_provider = tmp_path / "missing-provider"
    elif kind == "regular_file":
        bad_provider = tmp_path / "provider.txt"
        bad_provider.write_text("nope", encoding="utf-8")
    else:
        bad_provider = tmp_path / "empty-dir"
        bad_provider.mkdir()

    env: dict[str, str] = {
        "SASE_PYTHON_PATH": str(sase_dir),
        "SASE_RESEARCH_ARTIFACTS_PATH": str(bad_provider),
    }
    if use_wheel:
        env["SASE_CORE_WHEEL"] = str(wheel)
    else:
        env["SASE_RUST_CORE_PATH"] = str(core_dir)

    result = harness.run(env, allow_maturin=not use_wheel)

    assert result.returncode == 2
    assert str(bad_provider) in result.stderr
    assert harness.uv_calls == []
    assert not (harness.repo_dir / ".venv").exists()


def test_invalid_sase_and_core_paths_exit_2_before_install(tmp_path: Path) -> None:
    harness = _make_harness(tmp_path)
    bad_sase = tmp_path / "not-sase"
    bad_sase.mkdir()
    wheel = _make_fake_wheel(tmp_path / "wheels" / "sase_core_rs-0.47.4.whl")

    r_sase = harness.run(
        {"SASE_PYTHON_PATH": str(bad_sase), "SASE_CORE_WHEEL": str(wheel)}
    )
    assert r_sase.returncode == 2
    assert str(bad_sase) in r_sase.stderr
    assert harness.uv_calls == []

    good_sase = _make_sase_checkout(tmp_path / "sase")
    bad_core = tmp_path / "not-core"
    bad_core.mkdir()

    r_core = harness.run(
        {"SASE_PYTHON_PATH": str(good_sase), "SASE_RUST_CORE_PATH": str(bad_core)},
        allow_maturin=True,
    )
    assert r_core.returncode == 2
    assert str(bad_core) in r_core.stderr
    assert harness.uv_calls == []


def test_git_provider_failure_names_env_variable(tmp_path: Path) -> None:
    harness = _make_harness(tmp_path)
    sase_dir = _make_sase_checkout(tmp_path / "sase", revision="aaa111")
    wheel = _make_fake_wheel(
        tmp_path / "wheels" / "sase_core_rs-0.47.4.whl", sha="aaa111"
    )

    result = harness.run(
        {
            "SASE_PYTHON_PATH": str(sase_dir),
            "SASE_CORE_WHEEL": str(wheel),
        },
        fail_git_install=True,
    )

    assert result.returncode != 0
    assert "SASE_RESEARCH_ARTIFACTS_PATH" in result.stderr


def test_wheel_revision_comparison_messages(tmp_path: Path) -> None:
    # 1. Matching
    h_match = _make_harness(tmp_path / "match")
    sase_m = _make_sase_checkout(tmp_path / "match" / "sase", revision="1111aaaa")
    wheel_m = _make_fake_wheel(
        tmp_path / "match" / "w" / "sase_core_rs-0.47.4.whl", sha="1111aaaa"
    )
    r_match = h_match.run(
        {"SASE_PYTHON_PATH": str(sase_m), "SASE_CORE_WHEEL": str(wheel_m)}
    )
    assert r_match.returncode == 0, r_match.stderr
    assert "matches" in r_match.stdout
    assert "1111aaaa" in r_match.stdout
    assert "WARNING" not in r_match.stderr

    # 2. Differing (warns with both revisions, does not fail)
    h_diff = _make_harness(tmp_path / "diff")
    sase_d = _make_sase_checkout(tmp_path / "diff" / "sase", revision="2222bbbb")
    wheel_d = _make_fake_wheel(
        tmp_path / "diff" / "w" / "sase_core_rs-0.47.4.whl", sha="3333cccc"
    )
    r_diff = h_diff.run(
        {"SASE_PYTHON_PATH": str(sase_d), "SASE_CORE_WHEEL": str(wheel_d)}
    )
    assert r_diff.returncode == 0
    assert "WARNING" in r_diff.stderr
    assert "3333cccc" in r_diff.stderr
    assert "2222bbbb" in r_diff.stderr

    # 3a. Unknown (missing sase-core-sha.txt beside wheel)
    h_no_sha = _make_harness(tmp_path / "no-sha")
    sase_ns = _make_sase_checkout(tmp_path / "no-sha" / "sase", revision="4444dddd")
    wheel_ns = _make_fake_wheel(
        tmp_path / "no-sha" / "w" / "sase_core_rs-0.47.4.whl", sha=None
    )
    r_no_sha = h_no_sha.run(
        {"SASE_PYTHON_PATH": str(sase_ns), "SASE_CORE_WHEEL": str(wheel_ns)}
    )
    assert r_no_sha.returncode == 0, r_no_sha.stderr
    assert "unknown" in r_no_sha.stdout
    assert "sase-core-sha.txt" in r_no_sha.stdout

    # 3b. Unknown (missing sase-core-revision.txt in sase checkout)
    h_no_rev = _make_harness(tmp_path / "no-rev")
    sase_nr = _make_sase_checkout(tmp_path / "no-rev" / "sase", revision=None)
    wheel_nr = _make_fake_wheel(
        tmp_path / "no-rev" / "w" / "sase_core_rs-0.47.4.whl", sha="5555eeee"
    )
    r_no_rev = h_no_rev.run(
        {"SASE_PYTHON_PATH": str(sase_nr), "SASE_CORE_WHEEL": str(wheel_nr)}
    )
    assert r_no_rev.returncode == 0, r_no_rev.stderr
    assert "unknown" in r_no_rev.stdout
    assert "sase-core-revision.txt" in r_no_rev.stdout


def test_import_check_failure_fails_install(tmp_path: Path) -> None:
    harness = _make_harness(tmp_path)
    sase_dir = _make_sase_checkout(tmp_path / "sase", revision="abc123")
    wheel = _make_fake_wheel(tmp_path / "w" / "sase_core_rs-0.47.4.whl", sha="abc123")

    result = harness.run(
        {"SASE_PYTHON_PATH": str(sase_dir), "SASE_CORE_WHEEL": str(wheel)},
        import_core_rc=1,
    )

    assert result.returncode != 0
    assert "sase_core_rs" in result.stderr
    assert harness.python_calls == [["-c", "import sase_core_rs"]]


def test_paths_with_spaces_in_wheel_and_source_modes(tmp_path: Path) -> None:
    # Wheel mode with spaces in every path
    h_wheel = _make_harness(tmp_path / "wheel case", repo_name="sase bob repo")
    sase_w = _make_sase_checkout(
        tmp_path / "wheel case" / "my sase", revision="deadbeef"
    )
    wheel_w = _make_fake_wheel(
        tmp_path / "wheel case" / "my wheels" / "sase_core_rs-0.47.4.whl",
        sha="deadbeef",
    )
    prov_w = _make_provider_checkout(tmp_path / "wheel case" / "my provider")

    r_wheel = h_wheel.run(
        {
            "SASE_PYTHON_PATH": str(sase_w),
            "SASE_CORE_WHEEL": str(wheel_w),
            "SASE_RESEARCH_ARTIFACTS_PATH": str(prov_w),
        }
    )

    assert r_wheel.returncode == 0, r_wheel.stderr
    venv_w = (h_wheel.repo_dir / ".venv").resolve()
    overrides = (venv_w / "sase-overrides.txt").read_text(encoding="utf-8")
    assert overrides == (
        f"-e {sase_w.resolve()}\nsase-core-rs @ file://{wheel_w.resolve()}\n"
    )
    assert h_wheel.uv_calls[-1] == [
        "pip",
        "install",
        "--python",
        str(venv_w / "bin" / "python"),
        "--no-deps",
        "-e",
        str(prov_w.resolve()),
    ]
    assert "matches" in r_wheel.stdout
    assert h_wheel.compiler_calls == []

    # Source-build mode with spaces in every path
    h_src = _make_harness(tmp_path / "src case", repo_name="sase bob repo")
    sase_s = _make_sase_checkout(tmp_path / "src case" / "my sase")
    core_s = _make_core_checkout(tmp_path / "src case" / "my sase core")
    prov_s = _make_provider_checkout(tmp_path / "src case" / "my provider")

    r_src = h_src.run(
        {
            "SASE_PYTHON_PATH": str(sase_s),
            "SASE_RUST_CORE_PATH": str(core_s),
            "SASE_RESEARCH_ARTIFACTS_PATH": str(prov_s),
        },
        allow_maturin=True,
    )

    assert r_src.returncode == 0, r_src.stderr
    assert h_src.maturin_calls == [
        {
            "argv": ["develop", "--release"],
            "cwd": str((core_s / "crates" / "sase_core_py").resolve()),
            "virtual_env": str((h_src.repo_dir / ".venv").resolve()),
            "abi3": "1",
        }
    ]


def test_real_uv_replaces_same_version_wheel_and_checks_import(tmp_path: Path) -> None:
    """Real offline ``uv`` test proving same-version wheel replacement and spaces."""
    if shutil.which("just") is None or shutil.which("uv") is None:
        pytest.skip("just and uv are required")

    repo_dir = _make_real_tiny_pkg(
        tmp_path / "sase bob repo", "sase-bob", "bob_sase", ("sase>=0.1.0",)
    )
    shutil.copy2(JUSTFILE, repo_dir / "Justfile")
    sase_dir = _make_real_tiny_pkg(
        tmp_path / "sase checkout", "sase", "sase", ("sase-core-rs==0.47.0",)
    )
    (sase_dir / "sase-core-revision.txt").write_text("rev1111\n", encoding="utf-8")
    provider_dir = _make_real_tiny_pkg(
        tmp_path / "research provider",
        "sase-research-artifacts",
        "sase_research_artifacts",
        ("sase>=99.0.0",),  # proves --no-deps
    )

    w1 = _make_real_core_wheel(
        tmp_path / "wheel one" / "sase_core_rs-0.47.4-py3-none-any.whl",
        init_py="MARKER = 'first'\n",
        version="0.47.4",
        sha="rev1111",
    )
    w2 = _make_real_core_wheel(
        tmp_path / "wheel two" / "sase_core_rs-0.47.4-py3-none-any.whl",
        init_py="MARKER = 'second'\n",
        version="0.47.4",
        sha="rev2222",
    )
    w_bad = _make_real_core_wheel(
        tmp_path / "wheel bad" / "sase_core_rs-0.47.4-py3-none-any.whl",
        init_py="raise ImportError('wrong platform')\n",
        version="0.47.4",
        sha="rev1111",
    )

    # Put failing compiler shims ahead of PATH while keeping real uv and just.
    shim_bin = tmp_path / "compiler-shims"
    compiler_log = tmp_path / "compiler.jsonl"
    for tool in ("cargo", "rustc", "maturin"):
        _write_executable(shim_bin / tool, _FAILING_COMPILER_BODY)

    def run_install(wheel: Path) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        for key in _SETUP_ENV_VARS:
            env.pop(key, None)
        env["PATH"] = f"{shim_bin}{os.pathsep}{env.get('PATH', '')}"
        env["FAKE_COMPILER_LOG"] = str(compiler_log)
        env["UV_OFFLINE"] = "1"
        env["UV_PYTHON"] = sys.executable
        env["SASE_PYTHON_PATH"] = str(sase_dir)
        env["SASE_CORE_WHEEL"] = str(wheel)
        env["SASE_RESEARCH_ARTIFACTS_PATH"] = str(provider_dir)
        return subprocess.run(
            ["just", "install-venv"],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    venv_py = repo_dir / ".venv" / "bin" / "python"

    # Run 1: install first wheel + research provider (all paths contain spaces).
    r1 = run_install(w1)
    assert r1.returncode == 0, r1.stderr
    assert "matches" in r1.stdout
    out1 = subprocess.check_output(
        [
            str(venv_py),
            "-c",
            "import sase_core_rs, sase_research_artifacts; "
            "print(sase_core_rs.MARKER, sase_research_artifacts.OK)",
        ],
        text=True,
    ).strip()
    assert out1 == "first True"

    # Run 2: different wheel of the same version replaces the first.
    r2 = run_install(w2)
    assert r2.returncode == 0, r2.stderr
    assert "WARNING" in r2.stderr
    assert "rev2222" in r2.stderr
    assert "rev1111" in r2.stderr
    out2 = subprocess.check_output(
        [str(venv_py), "-c", "import sase_core_rs; print(sase_core_rs.MARKER)"],
        text=True,
    ).strip()
    assert out2 == "second"

    # Run 3: overwriting the same wheel path with preserved mtime still replaces it.
    st = w2.stat()
    _make_real_core_wheel(
        w2, init_py="MARKER = 'third!'\n", version="0.47.4", sha="rev1111"
    )
    os.utime(w2, (st.st_atime, st.st_mtime))
    r3 = run_install(w2)
    assert r3.returncode == 0, r3.stderr
    out3 = subprocess.check_output(
        [str(venv_py), "-c", "import sase_core_rs; print(sase_core_rs.MARKER)"],
        text=True,
    ).strip()
    assert out3 == "third!"

    # Run 4: wheel whose import fails stops install-venv immediately.
    r4 = run_install(w_bad)
    assert r4.returncode != 0
    assert "wrong platform" in r4.stderr

    assert _read_jsonl(compiler_log) == []
