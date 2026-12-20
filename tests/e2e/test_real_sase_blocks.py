"""Real-binary E2E proofs for v2 ``sase_block`` dispatch (phase 4)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def test_real_sase_blocks_dispatch_privacy_and_docs(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    proc = run_real_sase_case(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        mode="sase_blocks",
        timeout=420,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report: dict[str, Any] = json.loads(proc.stdout)

    assert report["driver_mode"] == "sase_blocks"
    blocks = report["blocks_dispatch"]["beads"]
    assert set(blocks) == {"modifier", "plan", "swarm"}
    assert blocks["plan"]["size"] == "large"
    assert blocks["modifier"]["size"] == "medium"
    assert blocks["swarm"]["research_linker"] is True
    assert report["project_override"]["refusal_rows"] >= 3
    assert report["malformed"]["refusal_rows"] >= 2
    assert report["cmdsub_gate"]["bead_id"]
    assert report["cmdsub_gate"]["gate_id"]
    assert report["digest_race"]["held_state"] == "held"
    assert set(report["dual_read"]["legacy_modes"]) >= {"plan", "research"}
    coverage = report["bob_request_coverage"]
    assert coverage["bulk_calls"] > 0
    assert coverage["bulk_records"] > 0
    assert report["submit_attempts"] > 0
