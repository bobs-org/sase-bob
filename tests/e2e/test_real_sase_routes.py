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
    body_key = "gh_e2e-org__body-lab"
    sase_key = "gh_e2e-org__sase-lab"
    assert set(dispatched) == {
        f"{project_key}:{mode}"
        for project_key in (body_key, sase_key)
        for mode in ("direct", "plan", "research")
    }
    expected_sizes = {"direct": "medium", "plan": "large", "research": "medium"}
    for project_key in (body_key, sase_key):
        for mode, expected_size in expected_sizes.items():
            info = dispatched[f"{project_key}:{mode}"]
            assert info["request_mode"] == mode
            assert info["mode"] == mode
            assert info["size"] == expected_size
            assert (
                info["destination"]
                == report["parity"][project_key]["modes"][mode]["destination"]
            )
            assert info["visibility"] == (
                "private" if project_key == body_key else "public"
            )
            assert info["allowed"] is True
            assert info["submitted"] is True
    assert len(report["submit_attempts"]) >= 6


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
    assert "recipes are disabled" in refused["plan"]["refusal"]["message"]
    assert "recipes are disabled" in refused["research"]["refusal"]["message"]
    assert refused["plan"]["expected"]
    assert refused["research"]["expected"]
    assert refused["plan"]["refusal"] == refused["plan"]["expected"][0]
    assert refused["research"]["refusal"] == refused["research"]["expected"][0]
    assert "Blocked" in refused["blocked"]["refusal"]["message"]
    assert refused["unknown_store"]["expected"]
    assert (
        refused["unknown_store"]["refusal"] == refused["unknown_store"]["expected"][0]
    )
    assert refused["unknown_store"]["no_dispatch"] is True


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
