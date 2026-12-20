"""Real-SASE proofs for the guarded Bob claim command."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def test_real_claim_returns_and_reaches_truthful_review_from_agent_meta(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    proc = run_real_sase_case(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        mode="claim",
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report: dict[str, Any] = json.loads(proc.stdout)

    assert report["driver_mode"] == "claim"
    assert report["claim"]["status"] == "attached"
    assert report["claim"]["worker_agent"] == "claim-worker"
    assert report["meta_bead_id"] == report["bead_id"]
    assert report["bead_after_claim"]["status"] == "in_progress"
    assert report["bead_after_claim"]["assignee"] == "claim-worker"
    assert report["agent_after_claim"]["state"] == "running"
    assert report["return"]["outcome"] == "done"
    assert len(report["return_evidence"]) == 40
    assert report["return"]["evidence"] == [report["return_evidence"]]
    assert report["final_context_bead_id"] == report["bead_id"]
    assert report["finalizer_submit_returncode"] == 0
    assert report["bead_after_close"]["status"] == "closed"
    assert report["ledger_after_harvest"]["state"] == "review"
    assert report["review_note"]["state"] == "review"
    assert report["review_note"]["origin"] == "dispatch"
    assert report["review_note"]["outcome"] == "done"
    assert report["review_note"]["evidence"] == [report["return_evidence"]]
    assert report["pending_launch_gates"] == []
    assert report["submit_attempts"] == []
    assert not any(report["trips"].values())
    assert Path(report["artifacts_dir"]).resolve().is_relative_to(world)
