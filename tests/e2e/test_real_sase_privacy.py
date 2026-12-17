"""Privacy sentinels on real return, redo, grant, journal, CLI, and log surfaces."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.harness import SENTINEL_NOTE
from e2e.privacy import FEEDBACK_MARKER, SNAPSHOT_MARKER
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
    assert report["snapshot_in_vault"] is True
    assert report["snapshot_in_worker_read"] is True
    assert report["feedback_in_n1"] is True
    assert report["close_refusal"]["returncode"] == 2
    assert report["finish"]["status"] == "closed"
    assert report["stored_return"]["outcome"] == "done"
    assert SNAPSHOT_MARKER not in json.dumps(report["stored_return"])
    assert FEEDBACK_MARKER not in json.dumps(report["stored_return"])
    assert report["redo_changed"] is True
    assert report["redo_retry_changed"] is False
    assert report["handoff_check"] == "busy"
    assert report["handoff_apply"] == "ok"
    assert report["dry_run_exit"] == 0
    assert report["status_exit"] == 0
    assert report["dry_run_decisions"] >= 1
    assert report["admission_counters"] is not None
    assert report["reservation_state"] in {"reserved", "submitted", "launched"}
    assert report["granted_state"] in {"granted", "admitted"}
    assert report["surfaces_scanned"] >= 4
    assert report["negative_control"] == [f"negative.control: {SENTINEL_NOTE}"]
    assert report["cli_call_count"] >= 3
    for path in report["resolved_paths"]:
        assert Path(path).resolve().is_relative_to(world)
    assert Path(report["source_modules"]["binding"]).is_file()
    assert report["source_modules"]["gh_available"] is False
