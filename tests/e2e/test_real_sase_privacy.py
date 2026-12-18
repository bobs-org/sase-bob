"""Privacy sentinels on real return, redo, grant, journal, CLI, and log surfaces."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.privacy import (
    FEEDBACK_MARKER,
    PRIVATE_EXCLUDED_MARKERS,
    PRIVATE_IMAGE_MARKERS,
    PRIVATE_PLAN_MARKER,
    PRIVATE_REPORT_MARKER,
    PRIVATE_REQUIREMENT_MARKERS,
    PRIVATE_SOURCE_MARKER,
    PRIVATE_TITLE_MARKERS,
    all_markers,
)
from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def test_real_privacy_sentinels_cover_return_redo_grants_and_logs(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    proc = run_real_sase_case(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        mode="privacy",
        timeout=420,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report: dict[str, Any] = json.loads(proc.stdout)

    assert report["driver_mode"] == "privacy"
    assert report["private_modes"] == ["direct", "plan", "research"]
    assert report["launch_output_redacted"] is True
    assert report["private_plan_present"] is True
    assert report["private_report_present"] is True
    assert report["finish_status"] == "closed"
    assert report["return_outcome"] == "done"
    assert report["plan_finish_status"] == "closed"
    assert report["plan_harvest_ticks"] >= 2
    assert report["research_finish_status"] == "closed"
    assert report["research_harvest_ticks"] >= 2
    assert report["research_report_artifact"].startswith("file:explicit:")
    assert report["generation2_bead"]
    assert report["generation2_grant_state"] in {"granted", "admitted"}
    assert report["generation2_reservation_state"]
    assert report["generation2_worker_names"]
    assert FEEDBACK_MARKER not in json.dumps(report)
    assert report["redo_changed"] is True
    assert report["redo_retry_changed"] is False
    assert report["private_source"]["refusal"] == "private_source"
    assert report["private_source"]["public_stores_unchanged"] is True
    assert report["private_source"]["no_submit"] is True
    assert report["negative_controls_detected"] is True
    assert len(report["negative_control_surfaces"]) == 4
    assert len(report["scan_stages"]) >= 8
    assert all(stage["private_marker_hits"] == 0 for stage in report["scan_stages"])
    assert all(stage["public_store_count"] == 5 for stage in report["scan_stages"])
    required_surfaces = {
        "public.sase.primary",
        "public.sase.beads",
        "public.sase.plans",
        "public.sase.research",
        "public.sase.agents",
        "shared.dispatch.sqlite",
        "shared.dispatch.sqlite.raw",
        "shared.approved_launch.sqlite",
        "shared.approved_launch.sqlite.raw",
        "shared.gate_record",
        "shared.notifications",
        "shared.sase_cli",
        "shared.work_cli",
        "shared.bob_cli",
        "shared.submissions",
        "shared.launch_captures",
        "shared.python_logging",
        "shared.driver_report",
        "shared.proc_log.paths",
        "shared.commit_hook_log.paths",
        "shared.file_hook_log.paths",
    }
    assert all(
        report["surface_coverage"].get(surface, 0) > 0 for surface in required_surfaces
    )
    assert not any(marker in proc.stdout + proc.stderr for marker in all_markers())
    assert not any(
        marker in proc.stdout + proc.stderr
        for marker in (
            *PRIVATE_TITLE_MARKERS.values(),
            *PRIVATE_REQUIREMENT_MARKERS.values(),
            *PRIVATE_EXCLUDED_MARKERS.values(),
            *PRIVATE_IMAGE_MARKERS.values(),
            PRIVATE_PLAN_MARKER,
            PRIVATE_REPORT_MARKER,
            PRIVATE_SOURCE_MARKER,
        )
    )
    for path in report["resolved_paths"]:
        assert Path(path).resolve().is_relative_to(world)
    assert Path(report["source_modules"]["sase_cli"]).is_file()
    assert report["source_modules"]["gh_available"] is False
