"""The real debug Bob redo verb advances one enforced source-SASE generation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def test_real_redo_repairs_lineage_and_advances_once(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    proc = run_real_sase_case(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        mode="redo",
        timeout=360,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report: dict[str, Any] = json.loads(proc.stdout)

    assert report["driver_mode"] == "redo"
    redo = report["redo"]
    assert redo["first_changed"] is True
    assert redo["retry_changed"] is False
    assert redo["reserved_state_after_interrupt"] == "reserved"
    assert redo["interrupted_write"][2:] == ["derives-from", "derived"]
    assert redo["recovered_link_write"] == [
        redo["bead_id"],
        f"bead:{report['prior']['bead_id']}",
        "derives-from",
        "derived",
    ]
    assert redo["request_id"]
    assert redo["change_request_id"]
    assert redo["generation"] == 2
    assert redo["state"] == "review"
    assert redo["enforced"] is True
    assert redo["anchor"] == report["prior"]["anchor"]
    assert redo["link"]["target_ref"] == f"bead:{report['prior']['bead_id']}"
    assert redo["link"]["relation"] == "derives-from"
    assert redo["link"]["origin"] == "derived"
    assert redo["bob_note_state"] == "review"
    assert redo["return"] == {
        "summary": "Finished enforced worker proof",
        "verify": "Re-run the enforced close proof e2e",
        "evidence": ["abcdef1"],
    }

    prior = report["prior"]
    assert prior["state"] == "review"
    assert prior["next"] == redo["bead_id"]
    assert prior["return"] == {
        "summary": "Finished enforced worker proof",
        "verify": "Re-run the enforced close proof e2e",
        "evidence": ["abcdef1"],
    }
    assert report["task_link_count"] == 1
    assert [row["bead_id"] for row in report["submit_attempts"]] == [
        prior["bead_id"],
        redo["bead_id"],
    ]
    assert len(report["submit_attempts"]) == 2
    for path in report["resolved_paths"]:
        assert Path(path).resolve().is_relative_to(world)
    assert Path(report["source_modules"]["binding"]).is_file()
    assert report["source_modules"]["gh_available"] is False
