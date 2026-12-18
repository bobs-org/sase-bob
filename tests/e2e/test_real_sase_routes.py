"""End-to-end proofs for mounted preview and per-store area checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def _run_routes_case(
    world: Path,
    *,
    bob_bin: Path,
    runtime: dict[str, Path],
    scenario: str,
) -> dict[str, Any]:
    proc = run_real_sase_case(
        world,
        bob_bin=bob_bin,
        runtime=runtime,
        mode="routes",
        extra_env={"E2E_ROUTES_SCENARIO": scenario},
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_routes_preview_parity_matches_dispatch(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_routes_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="preview_parity",
    )
    assert set(report["parity"]) == {
        "gh_e2e-org__body-lab",
        "gh_e2e-org__sase-lab",
    }
    for _project_key, case in report["parity"].items():
        assert set(case["modes"]) == {"direct", "plan", "research"}
        for _mode, row in case["modes"].items():
            assert row["eligible"] is True
            assert row["locator"]
        assert case["vault_files"] > 0
    assert (
        report["parity"]["gh_e2e-org__body-lab"]["modes"]["direct"]["visibility"]
        == "private"
    )
    assert (
        report["parity"]["gh_e2e-org__sase-lab"]["modes"]["direct"]["visibility"]
        == "public"
    )
    dispatched = report["dispatched"]
    assert set(dispatched) == {"gh_e2e-org__body-lab", "gh_e2e-org__sase-lab"}
    for info in dispatched.values():
        assert info["mode"] == "direct"
        assert info["size"] == "medium"
    assert len(report["submit_attempts"]) >= 2


def test_routes_preview_refusals_match_without_dispatch(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_routes_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="preview_refusals",
    )
    refused = report["refused"]
    assert "later epic" in refused["plan"]["refusal"]["message"]
    assert "later epic" in refused["research"]["refusal"]["message"]
    assert refused["plan"]["expected"]
    assert refused["research"]["expected"]
    assert "Blocked" in refused["blocked"]["refusal"]["message"]
    assert refused["unknown_store"]["expected"]


def test_routes_area_check_clean_reports_private_stores(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_routes_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="area_check_clean",
    )
    assert report["body"]["stores"] == [
        "primary",
        "beads",
        "plans",
        "research",
        "agents",
    ]
    assert report["body"]["sentinels_clean"] is True
    assert report["sase_public_stores"]


def test_routes_area_check_matrix_fails_each_store_closed(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    report = _run_routes_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario="area_check_matrix",
    )
    stores = report["stores"]
    assert set(stores) == {
        f"{store}={value}"
        for store in ("primary", "beads", "plans", "research", "agents")
        for value in ("public", "unknown")
    }
    for key, row in stores.items():
        _store, _, value = key.partition("=")
        assert row["visibility"] == value, key
        assert row["fresh_queries"] > 0, key
    assert report["attachments"]["absent"] == {"present": False, "ok": True}
    assert report["attachments"]["private"]["ok"] is True
    assert report["attachments"]["public"]["visibility"] == "public"
