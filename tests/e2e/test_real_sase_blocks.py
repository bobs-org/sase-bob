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
        timeout=900,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report: dict[str, Any] = json.loads(proc.stdout)

    assert report["driver_mode"] == "sase_blocks"
    blocks = report["blocks_dispatch"]["beads"]
    assert set(blocks) == {"modifier", "plan", "swarm", "planning_swarm"}
    assert {name: (b["mode"], b["size"]) for name, b in blocks.items()} == {
        "modifier": ("direct", "medium"),
        "plan": ("plan", "large"),
        "swarm": ("research", "medium"),
        "planning_swarm": ("research", "large"),
    }
    # `%m:@small` is the sandbox's default model; the modifier sets its own.
    assert blocks["modifier"]["model_directives"] == ["%m:@xlarge"]
    assert blocks["plan"]["model_directives"] == ["%m:@small"]
    assert report["retired_tags"]["healthy_control_model_directives"] == ["%m:@small"]
    assert blocks["swarm"]["research_linker"] is True
    assert blocks["planning_swarm"]["research_linker"] is False
    assert {b["state_after_launch"] for b in blocks.values()} <= {
        "launching",
        "launched",
    }
    assert all(b["submitted"] for b in blocks.values())
    preview = report["blocks_dispatch"]["previews"]["planning_swarm"]
    assert (preview["mode"], preview["size"]) == ("research", "large")
    assert {"plans", "research"} <= set(preview["output_stores"])

    override = report["project_override"]
    assert override["refusal_rows"] >= 4
    assert override["zero_drafts"] is True
    assert override["public_stores_unchanged"] is True
    assert override["public_store_count"] > 0
    assert report["malformed"]["refusal_rows"] >= 2
    assert report["cmdsub_gate"]["bead_id"]
    assert report["cmdsub_gate"]["gate_id"]
    assert len(report["cmdsub_gate"]["block_digest"]) == 12
    assert report["digest_race"]["held_state"] == "held"
    assert report["retired_tags"]["retired_refusals"] == 4
    assert report["retired_tags"]["requests_created_for_retired_tags"] == 0
    assert report["plan_mode_required"]["refusal_rows"] >= 1

    privacy = report["privacy_scan"]
    assert privacy["private_marker_hits"] == 0
    assert privacy["public_store_count"] > 0
    coverage = privacy["surface_coverage"]
    for family in (
        "shared.dispatch.sqlite",
        "shared.gate_record",
        "shared.notifications",
        "shared.bob_cli",
    ):
        assert coverage.get(family, 0) > 0, family
    request_coverage = report["bob_request_coverage"]
    assert request_coverage["bulk_calls"] > 0
    assert request_coverage["bulk_records"] > 0
    assert request_coverage["expected_private_fields"] == [
        "private_override_block.sase_block"
    ]
    assert request_coverage["seen_private_fields"] == [
        "private_override_block.sase_block"
    ]
    assert report["submit_attempts"] > 0
