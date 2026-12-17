"""Enforced completion proofs on a real source-SASE fixture."""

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
    scenario: str,
    timeout: int = 300,
) -> dict[str, Any]:
    proc = run_real_sase_case(
        world,
        bob_bin=bob_bin,
        runtime=runtime,
        mode="completion",
        extra_env={"E2E_COMPLETION_SCENARIO": scenario},
        timeout=timeout,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_failed_finalizer_with_return_stays_failed_and_settled_reaches_review(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _report(
        world, bob_bin=bob_e2e_bin, runtime=source_sase_runtime, scenario="failure"
    )

    assert report["completion_scenario"] == "failure"
    assert report["driver_mode"] == "completion"

    failure = report["failure"]
    assert failure["host"]["verdict"] == "finalizer_failed"
    assert failure["host"]["latest_turn"] == failure["bead_id"]
    assert failure["request"]["state"] == "failed"
    assert failure["request"]["reason"] == "finalizer failed"
    assert failure["request"]["enforced"] is True
    assert failure["trip"].get("reason") != "false Review"
    for tick in failure["ticks"]:
        assert tick["errors"] == []

    positive = report["positive"]
    assert positive["host"]["verdict"] == "settled"
    assert positive["host"]["latest_turn"] == positive["bead_id"]
    assert positive["request"]["state"] == "review"
    assert positive["request"]["enforced"] is True

    redo = report["redo_export"]
    assert redo["bead_id"] == positive["bead_id"]
    assert redo["project_key"] == report["project_key"]

    for path in report["resolved_paths"]:
        assert Path(path).resolve().is_relative_to(world.resolve())
    assert (
        Path(failure["host"]["artifacts_dir"]).resolve().is_relative_to(world.resolve())
    )
    assert (
        Path(positive["host"]["artifacts_dir"])
        .resolve()
        .is_relative_to(world.resolve())
    )

    modules = report["source_modules"]
    assert Path(modules["binding"]).is_file()
    assert modules["gh_available"] is False


def test_legacy_completion_survives_the_switch_and_fresh_gen_is_strict(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _report(
        world, bob_bin=bob_e2e_bin, runtime=source_sase_runtime, scenario="legacy"
    )

    assert report["completion_scenario"] == "legacy"

    legacy = report["legacy"]
    assert legacy["request"]["state"] == "review"
    assert legacy["request"]["enforced"] is False
    assert legacy["apply"]["status"] == "ok"
    assert legacy["apply"]["authority"] == "approved"

    fresh = report["fresh"]
    assert fresh["request"]["enforced"] is True
    assert fresh["request"]["state"] == "failed"
    assert fresh["request"]["reason"] == "ended without a return"
    assert fresh["host"]["verdict"] == "settled"

    # Exactly one launch for the legacy gate generation across later ticks.
    submits = report["submit_attempts"]
    legacy_submits = [row for row in submits if row["bead_id"] == legacy["bead_id"]]
    assert len(legacy_submits) == 1

    for path in report["resolved_paths"]:
        assert Path(path).resolve().is_relative_to(world.resolve())

    modules = report["source_modules"]
    assert Path(modules["binding"]).is_file()
    assert modules["gh_available"] is False
