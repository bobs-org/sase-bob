"""The mixed-mode sandbox proves isolation and direct dispatch.

The source-backed driver builds distinct private ``body`` and public ``sase``
projects, each with a real local primary, bead store and separate operation
contexts. Visibility resolves per store through a sandbox-only ``gh``
responder, and one recorded submit replays through the real task-launch
handler with its final spawn intercepted.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def _report(
    world: Path,
    *,
    bob_bin: Path,
    runtime: dict[str, Path],
    mode: str = "sandbox",
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    proc = run_real_sase_case(
        world, bob_bin=bob_bin, runtime=runtime, mode=mode, extra_env=extra_env
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_mixed_projects_are_isolated_with_direct_dispatch(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _report(world, bob_bin=bob_e2e_bin, runtime=source_sase_runtime)

    assert report["body_key"] == "gh_e2e-org__body-lab"
    assert report["body_name"] == "Body Lab"
    assert report["sase_key"] == "gh_e2e-org__sase-lab"
    assert report["sase_name"] == "Sase Lab"
    assert report["body_key"] != report["body_name"]
    assert report["sase_key"] != report["sase_name"]
    assert report["stores_disjoint"] is True
    assert report["roots_disjoint"] is True
    assert (
        Path(report["body_beads_dir"]).resolve()
        != Path(report["sase_beads_dir"]).resolve()
    )

    visibility = report["visibility"]
    assert visibility["gh_e2e-org__body-lab/primary"]["visibility"] == "private"
    assert visibility["gh_e2e-org__body-lab/beads"]["visibility"] == "private"
    assert visibility["gh_e2e-org__sase-lab/primary"]["visibility"] == "public"
    assert visibility["gh_e2e-org__sase-lab/beads"]["visibility"] == "public"

    queries = report["gh_queries"]
    assert queries, "sandbox gh responder saw no queries"
    for entry in queries:
        argv = entry.get("argv", [])
        assert argv[:2] == ["repo", "view"], argv
        assert argv[3:] == ["--json", "visibility"], argv
        assert argv[2] in ("e2e-org/body-lab", "e2e-org/sase-lab"), argv

    for path in report["resolved_paths"]:
        assert Path(path).resolve().is_relative_to(world.resolve())

    attempts = report["submit_attempts"]
    assert len(attempts) == 1
    assert attempts[0]["bead_id"] == report["body_bead"]
    assert attempts[0]["project"] == "gh_e2e-org__body-lab"
    assert report["launch_ack"] == attempts[0]["proc_id"]

    boundary = report["launch_boundary"]
    assert boundary["proc_id"] == attempts[0]["proc_id"]
    request = boundary["request"]
    assert request["project"] == "gh_e2e-org__body-lab"
    assert report["body_bead"] in " ".join(request["argv"])
    assert request["lease_checkout"]
    assert Path(request["lease_checkout"]).resolve().is_relative_to(world.resolve())

    assert report["cli_stream_count"] >= 2

    modules = report["source_modules"]
    assert modules["gh_available"] is False


def test_mixed_state_survives_reopen_without_new_submits(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    recorded = _report(world, bob_bin=bob_e2e_bin, runtime=source_sase_runtime)
    reopened = _report(
        world, bob_bin=bob_e2e_bin, runtime=source_sase_runtime, mode="sandbox-reopen"
    )
    assert "gh_e2e-org__body-lab" in reopened["project_keys"]
    assert "gh_e2e-org__sase-lab" in reopened["project_keys"]
    assert reopened["submit_attempts"] == recorded["submit_attempts"]
    for path in reopened["resolved_paths"]:
        assert Path(path).resolve().is_relative_to(world.resolve())


def test_mixed_visibility_is_configurable_per_store(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    override = json.dumps({"gh_e2e-org__sase-lab/beads": "private"})
    report = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        extra_env={"E2E_SANDBOX_VISIBILITY_JSON": override},
    )
    visibility = report["visibility"]
    assert visibility["gh_e2e-org__sase-lab/beads"]["visibility"] == "private"
    assert visibility["gh_e2e-org__sase-lab/primary"]["visibility"] == "public"
