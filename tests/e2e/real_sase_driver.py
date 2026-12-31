"""Bootstrap one isolated process before importing source SASE or sase-bob."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any


def _configure_environment() -> tuple[Path, Path, Path, Path, Path, list[str], str]:
    source_env = dict(os.environ)
    mode = source_env.get("E2E_DRIVER_MODE", "gate")
    if mode not in {
        "gate",
        "record",
        "reopen",
        "authority",
        "close",
        "completion",
        "redo",
        "privacy",
        "privacy_mirror",
        "mirror_proofs",
        "sandbox",
        "sandbox-reopen",
        "research",
        "claim",
        "instructions",
        "capture",
        "plans",
        "routes",
        "sase_blocks",
        "works_on",
        "gateway",
        "live",
        "agent_log",
        "takeover",
        "swarms",
    }:
        raise ValueError(f"unsupported e2e driver mode: {mode!r}")
    if mode == "gateway":
        os.umask(0o077)
    world = Path(source_env["E2E_WORLD_ROOT"]).resolve()
    bob_bin = Path(source_env["E2E_BOB_BIN"]).resolve()
    sase_source = Path(source_env["E2E_SASE_SOURCE"]).resolve()
    core_source = Path(source_env["E2E_CORE_SOURCE"]).resolve()
    bob_source = Path(source_env["E2E_BOB_SOURCE"]).resolve()
    world.mkdir(parents=True, exist_ok=True)
    (world / "tmp").mkdir(exist_ok=True)
    tools_bin = world / "tools-bin"
    tools_bin.mkdir(exist_ok=True)
    git_bin = shutil.which("git", path="/usr/bin:/bin")
    if git_bin is None:
        raise AssertionError(
            "the isolated e2e driver requires the system git executable"
        )
    git_link = tools_bin / "git"
    if git_link.is_symlink():
        if git_link.resolve() != Path(git_bin).resolve():
            raise AssertionError("the isolated git shim points to a different binary")
    elif git_link.exists():
        raise AssertionError("the isolated git shim is not a symlink")
    else:
        git_link.symlink_to(git_bin)
    # A prior run in this world (any mode: the source fixture's setup also
    # installs one) leaves its sandbox ``gh`` responder behind. Drop it before
    # the ambient check; every setup and reopen reinstalls its own.
    (tools_bin / "gh").unlink(missing_ok=True)
    python_path = Path(os.path.abspath(sys.executable))
    private_path = os.pathsep.join((str(python_path.parent), str(tools_bin)))
    if shutil.which("gh", path=private_path) is not None:
        raise AssertionError(
            "the isolated e2e PATH unexpectedly exposes the gh service client"
        )
    dropped = sorted(
        key
        for key in source_env
        if key.startswith("SASE_")
        or key.startswith("BOB_")
        or key.startswith("GIT_")
        or key.startswith("XDG_")
    )
    env = {
        "PATH": private_path,
        "HOME": str(world / "home"),
        "TMPDIR": str(world / "tmp"),
        "TMP": str(world / "tmp"),
        "TEMP": str(world / "tmp"),
        "SASE_HOME": str(world / "sase-home"),
        "SASE_DISABLE_APPROVED_PLAN_WORKER": "1",
        # The runners that a case starts stay in the test's own systemd scope. One
        # that ends must not sweep that scope: it would stop the whole test run.
        "SASE_DETACH_SCOPE_DISABLE": "1",
        "SASE_PYTEST_SANDBOX_DIR": str(world),
        "SASE_PYTHON_PATH": str(sase_source),
        "SASE_RUST_CORE_PATH": str(core_source),
        "BOB_DIR": str(world / "vault"),
        "BOB_E2E_BIN": str(bob_bin),
        "BOB_CONFIG_FILE": str(world / "bob-config.yml"),
        "BOB_NOW": "2026-12-15 17:00",
        "HOSTNAME": "athena",
        "TZ": "UTC",
        "LANG": "C.UTF-8",
        "NO_COLOR": "1",
        "PYTEST_CURRENT_TEST": "e2e/real_sase_driver.py::isolated_driver",
        "XDG_CONFIG_HOME": str(world / "config"),
        "XDG_STATE_HOME": str(world / "state"),
        "XDG_CACHE_HOME": str(world / "cache"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(world / "gitconfig"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "sase-bob e2e",
        "GIT_AUTHOR_EMAIL": "e2e@example.invalid",
        "GIT_COMMITTER_NAME": "sase-bob e2e",
        "GIT_COMMITTER_EMAIL": "e2e@example.invalid",
    }
    if mode == "mirror_proofs":
        env["E2E_MIRROR_SECRET"] = source_env["E2E_MIRROR_SECRET"]
    scenario = source_env.get("E2E_AUTHORITY_SCENARIO", "").strip()
    if scenario:
        env["E2E_AUTHORITY_SCENARIO"] = scenario
    completion_scenario = source_env.get("E2E_COMPLETION_SCENARIO", "").strip()
    if completion_scenario:
        env["E2E_COMPLETION_SCENARIO"] = completion_scenario
    for key in (
        "E2E_SANDBOX_VISIBILITY_JSON",
        "E2E_SANDBOX_SCENARIO",
        "E2E_RESEARCH_SCENARIO",
        "E2E_RESEARCH_LINKER",
        "E2E_CAPTURE_URL_RESULT",
        "E2E_PLANS_SCENARIO",
        "E2E_ROUTES_SCENARIO",
        "E2E_LIVE_SCENARIO",
        "E2E_AGENT_LOG_SCENARIO",
        "E2E_TAKEOVER_SCENARIO",
        "E2E_SWARMS_SCENARIO",
        "E2E_WORKS_ON",
        "BOB_E2E_RESEARCH_CAPTURE",
    ):
        value = source_env.get(key, "").strip()
        if value:
            env[key] = value
    if mode == "gateway":
        for key in (
            "E2E_GATEWAY_SCENARIO",
            "E2E_NODE_BIN",
            "SASE_GATEWAY_BIN",
            "BOB_PLUGINS_SOURCE",
        ):
            env[key] = source_env[key]
    os.environ.clear()
    os.environ.update(env)
    return world, bob_bin, sase_source, core_source, bob_source, dropped, mode


def _check_loaded_sources(
    bob_bin: Path, sase_source: Path, core_source: Path, bob_source: Path
) -> dict[str, Any]:
    import sase
    import sase_core_rs
    from sase.core.rust import require_rust_binding

    import bob_sase

    python = Path(os.path.abspath(sys.executable))
    cli = python.parent / "sase"
    loaded_sase = Path(sase.__file__).resolve()
    loaded_bob = Path(bob_sase.__file__).resolve()
    binding_path = Path(sase_core_rs.__file__).resolve()
    if not loaded_sase.is_relative_to((sase_source / "src").resolve()):
        raise AssertionError(f"source SASE mismatch: {loaded_sase}")
    if not loaded_bob.is_relative_to((bob_source / "src").resolve()):
        raise AssertionError(f"source sase-bob mismatch: {loaded_bob}")
    if not cli.is_file() or not os.access(cli, os.X_OK):
        raise AssertionError(f"missing venv SASE CLI: {cli}")
    if not binding_path.is_file():
        raise AssertionError(f"missing loaded sase_core_rs module: {binding_path}")
    if not callable(require_rust_binding("validate_task_type_field_values")):
        raise AssertionError("the loaded SASE binding is stale")
    version = subprocess_run_version(cli)
    return {
        "python": str(python),
        "sase": str(loaded_sase),
        "bob_sase": str(loaded_bob),
        "binding": str(binding_path),
        "sase_cli": str(cli),
        "sase_cli_version": version,
        "sase_source": str(sase_source),
        "bob_source": str(bob_source),
        "bob_cli": str(bob_bin),
        "core_source": str(core_source),
    }


def subprocess_run_version(cli: Path) -> str:
    import subprocess

    proc = subprocess.run(
        [str(cli), "version"],
        capture_output=True,
        text=True,
        env=dict(os.environ),
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(f"the source venv CLI failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def main() -> int:
    world, bob_bin, sase_source, core_source, bob_source, dropped, mode = (
        _configure_environment()
    )
    script_dir = Path(__file__).resolve().parent
    tests_dir = script_dir.parent
    sys.path.insert(0, str(tests_dir))
    loaded = _check_loaded_sources(bob_bin, sase_source, core_source, bob_source)
    loaded["tools_bin"] = os.environ["PATH"].split(os.pathsep)[1]
    loaded["gh_available"] = shutil.which("gh", path=os.environ["PATH"]) is not None
    from e2e.real_sase_harness import RealSaseWorld

    suite = RealSaseWorld(world, bob_bin)
    try:
        if mode == "reopen":
            suite.reopen()
            suite.assert_paths_isolated()
            report: dict[str, Any] = {
                "project_key": suite.project.key,
                "submit_attempts": suite.submit_attempts,
            }
        elif mode == "authority":
            scenario = os.environ.get("E2E_AUTHORITY_SCENARIO", "")
            from e2e.real_sase_authority import run_authority_scenario

            if scenario.endswith("_continue") or scenario.startswith("reopen_"):
                suite.reopen()
            else:
                suite.setup(run_baseline=False)
            report = run_authority_scenario(suite, scenario)
            suite.assert_paths_isolated()
        elif mode == "close":
            from e2e.real_sase_close_helpers import run_close_proofs

            suite.setup(run_baseline=False, enforcement=True)
            report = run_close_proofs(suite)
        elif mode == "completion":
            scenario = os.environ.get("E2E_COMPLETION_SCENARIO", "")
            from e2e.real_sase_completion import (
                run_completion_failure_proofs,
                run_legacy_compatibility_proofs,
            )

            if scenario == "failure":
                suite.setup(run_baseline=False, enforcement=True)
                report = run_completion_failure_proofs(suite)
            elif scenario == "legacy":
                suite.setup(run_baseline=False, enforcement=False)
                report = run_legacy_compatibility_proofs(suite)
            else:
                raise ValueError(f"unsupported completion scenario: {scenario!r}")
            report["completion_scenario"] = scenario
        elif mode == "redo":
            from e2e.real_sase_redo import run_redo_proofs

            suite.setup(run_baseline=False, enforcement=True)
            report = run_redo_proofs(suite)
        elif mode == "privacy":
            from e2e.real_sase_privacy import run_privacy_proofs
            from e2e.real_sase_sandbox import MixedSaseWorld

            mixed = MixedSaseWorld(world, bob_bin)
            try:
                mixed.setup_mixed(enforcement=True)
                report = run_privacy_proofs(mixed)
            finally:
                mixed.close()
            suite.close()
            suite = mixed
        elif mode == "privacy_mirror":
            from e2e.real_sase_privacy import run_mirror_acceptance_proofs
            from e2e.real_sase_sandbox import MixedSaseWorld

            mixed = MixedSaseWorld(world, bob_bin)
            try:
                mixed.setup_mixed(enforcement=True)
                report = run_mirror_acceptance_proofs(mixed)
            finally:
                mixed.close()
            suite.close()
            suite = mixed
        elif mode == "mirror_proofs":
            from e2e.real_sase_mirror_proofs import run_mirror_tooling_proofs
            from e2e.real_sase_sandbox import MixedSaseWorld

            mixed = MixedSaseWorld(world, bob_bin)
            try:
                mixed.setup_mixed(enforcement=True)
                report = run_mirror_tooling_proofs(mixed)
            finally:
                mixed.close()
            suite.close()
            suite = mixed
        elif mode == "sandbox":
            from e2e.real_sase_sandbox import MixedSaseWorld, run_sandbox_proofs

            mixed = MixedSaseWorld(world, bob_bin)
            try:
                report = run_sandbox_proofs(mixed)
            finally:
                mixed.close()
            suite.close()
            suite = mixed
        elif mode == "research":
            from e2e.real_sase_research import run_research_driver

            report, owned = run_research_driver(world, bob_bin)
            suite.close()
            suite = owned
        elif mode == "claim":
            from e2e.real_sase_claim import run_claim_driver

            report, owned = run_claim_driver(world, bob_bin)
            suite.close()
            suite = owned
        elif mode == "instructions":
            from e2e.real_sase_instructions import run_instructions_driver

            report, owned = run_instructions_driver(world, bob_bin)
            suite.close()
            suite = owned
        elif mode == "capture":
            from e2e.real_sase_capture import run_capture_driver

            report, owned = run_capture_driver(world, bob_bin)
            suite.close()
            suite = owned
        elif mode == "plans":
            from e2e.real_sase_plans import run_plans_driver

            report, owned = run_plans_driver(world, bob_bin)
            suite.close()
            suite = owned
        elif mode == "gateway":
            from e2e.real_sase_gateway import run_gateway_scenario

            report = run_gateway_scenario(suite, os.environ["E2E_GATEWAY_SCENARIO"])
        elif mode == "routes":
            from e2e.real_sase_routes import run_routes_driver

            report, owned = run_routes_driver(world, bob_bin)
            suite.close()
            suite = owned
        elif mode == "works_on":
            from e2e.real_sase_works_on import run_works_on

            report, owned = run_works_on(world, bob_bin, os.environ["E2E_WORKS_ON"])
            suite.close()
            suite = owned
        elif mode == "sase_blocks":
            from e2e.real_sase_blocks import run_sase_blocks_proofs

            report, owned = run_sase_blocks_proofs(world, bob_bin)
            suite.close()
            suite = owned
        elif mode == "live":
            from e2e.real_sase_live import run_live_driver

            report, owned = run_live_driver(world, bob_bin)
            suite.close()
            suite = owned
        elif mode == "agent_log":
            from e2e.real_sase_agent_log import run_agent_log_driver

            report, owned = run_agent_log_driver(
                world, bob_bin, os.environ["E2E_AGENT_LOG_SCENARIO"]
            )
            suite.close()
            suite = owned
        elif mode == "takeover":
            from e2e.real_sase_takeover import run_takeover_driver

            report, owned = run_takeover_driver(
                world, bob_bin, os.environ["E2E_TAKEOVER_SCENARIO"]
            )
            suite.close()
            suite = owned
        elif mode == "swarms":
            from e2e.real_sase_swarms import run_swarms_driver

            report, owned = run_swarms_driver(
                world, bob_bin, os.environ["E2E_SWARMS_SCENARIO"]
            )
            suite.close()
            suite = owned
        elif mode == "sandbox-reopen":
            from e2e.real_sase_sandbox import MixedSaseWorld, run_sandbox_reopen_check

            mixed = MixedSaseWorld(world, bob_bin)
            try:
                report = run_sandbox_reopen_check(mixed)
            finally:
                mixed.close()
            suite.close()
            suite = mixed
        else:
            suite.setup(run_baseline=False)
            if mode == "gate":
                report = suite.fixture_report()
            else:
                acknowledgements = [
                    suite.launcher.submit(suite.project.key, "e2e-bead-1"),
                    suite.launcher.submit(suite.project.key, "e2e-bead-2"),
                ]
                suite.assert_paths_isolated()
                report = {
                    "project_key": suite.project.key,
                    "submit_attempts": suite.submit_attempts,
                    "ack_ids": [ack.proc_id for ack in acknowledgements],
                }
        report.update(
            source_modules=loaded,
            discarded_inherited_keys=dropped,
            world_root=str(world),
            driver_mode=mode,
        )
    finally:
        suite.close()
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
