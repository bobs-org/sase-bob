"""Enforced close/return proofs on a real source-SASE fixture."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def _close_report(
    world: Path,
    *,
    bob_bin: Path,
    runtime: dict[str, Path],
) -> dict[str, Any]:
    proc = run_real_sase_case(world, bob_bin=bob_bin, runtime=runtime, mode="close")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_enforced_close_paths_refuse_then_accept_with_return(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _close_report(world, bob_bin=bob_e2e_bin, runtime=source_sase_runtime)

    assert report["driver_mode"] == "close"
    assert report["enforced"] is True
    assert report["close_requires_return"] is True
    assert report["task_type"] == "bob"

    pickup = report["pickup"]
    assert pickup["status"] == "in_progress"
    for key in ("worker_checkout", "worker_artifacts"):
        assert Path(pickup[key]).resolve().is_relative_to(world.resolve())

    close_refusal = report["close_refusal"]
    assert close_refusal["returncode"] == 2
    assert f"sase bead return {report['bead_id']}" in close_refusal["stderr"]

    submit_refusal = report["submit_refusal"]
    assert submit_refusal["returncode"] != 0
    assert "close_requires_return" in submit_refusal["stderr"] or (
        "sase bead return" in submit_refusal["stderr"]
    )

    stored = report["stored_return"]
    assert stored["outcome"] == "done"
    assert "abcdef1" in stored["evidence"]

    assert report["submit_accepted"]["returncode"] == 0

    final = report["final_close"]
    assert final["bead_id"] == report["bead_id"]
    assert final["status"] == "closed"
    assert final["return_outcome"] == "done"

    for path in report["resolved_paths"]:
        assert Path(path).resolve().is_relative_to(world.resolve())
    assert Path(report["dirty"]["readme"]).resolve().is_relative_to(world.resolve())
    assert Path(report["dirty"]["app"]).resolve().is_relative_to(world.resolve())

    modules = report["source_modules"]
    assert Path(modules["binding"]).is_file()
    assert modules["gh_available"] is False
