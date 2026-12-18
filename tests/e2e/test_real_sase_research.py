"""Real-SASE research delivery and refusal end-to-end proofs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def _research_report(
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
        mode="research",
        extra_env={"E2E_RESEARCH_SCENARIO": scenario},
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return cast(dict[str, Any], json.loads(proc.stdout.strip().splitlines()[-1]))


def _assert_common_delivery(
    report: dict[str, Any],
    *,
    authority: str,
    linker: bool,
    world: Path,
) -> None:
    assert report["authority"] == authority
    assert report["linker"] is linker

    dispatched = report["dispatch"]
    assert dispatched["budget_used"] == 1
    assert dispatched["submit_attempts"] == 1
    assert dispatched["bob_note_size"] == "medium"
    fields = dispatched["bead_fields"]
    assert dispatched["close_requires_return"] is True
    if linker:
        assert fields["research_linker"] == "true"
    else:
        assert "research_linker" not in fields

    if authority == "approved":
        assert dispatched["grant_state"] in {"granted", "admitted"}
        assert dispatched["gate_request_id"] is None
    else:
        assert dispatched["gate_request_id"]
        assert dispatched["gate_state"] in {"answered", "closed"}
        assert dispatched["grant_state"] is None

    work = report["work_research"]
    assert "." not in work["slug"]
    expected_owners = (
        ["cdx", "cld", "final", "linker"] if linker else ["cdx", "cld", "final"]
    )
    assert work["owners"] == expected_owners
    assert work["preclaim_status"] == "in_progress"
    assert work["preclaim_assignee"] == work["lead_name"]

    for seg in work["segments"]:
        if seg["owner"] == "final":
            assert seg["extra_env"].get("SASE_BEAD_ID") == dispatched["bead_id"]
        else:
            assert "SASE_BEAD_ID" not in seg["extra_env"]

    published = report["published"]
    if linker:
        assert len(published) == 2
        lead_pub, linker_pub = published
        assert lead_pub["publisher"] == work["lead_name"]
        assert lead_pub["canonical_match"] is False
        assert lead_pub["relpath"].endswith("__final.md")
        assert linker_pub["publisher"] == f"{work['clan']}.linker"
        assert linker_pub["canonical_match"] is True
        assert linker_pub["commit_sha"] != lead_pub["commit_sha"]
        expected_ref = linker_pub["artifact_id"]
    else:
        assert len(published) == 1
        lead_pub = published[0]
        assert lead_pub["publisher"] == work["lead_name"]
        assert lead_pub["canonical_match"] is True
        expected_ref = lead_pub["artifact_id"]

    assert report["canonical_report_artifact"] == expected_ref
    assert expected_ref.startswith("file:explicit:")

    assert report["final_ledger"]["note_state"] == "review"
    assert report["final_ledger"]["report_artifact"] == expected_ref
    assert report["final_bob_note"]["state"] == "review"
    assert report["final_bob_note"]["size"] == "medium"
    assert report["final_bob_note"]["report_artifact"] == expected_ref
    assert report["trips"]["active"] is False
    assert report["trips"]["total_count"] == 0

    for project_paths in report["sidecars"].values():
        for path_str in project_paths.values():
            assert Path(path_str).resolve().is_relative_to(world.resolve())


@pytest.mark.parametrize(
    ("scenario", "authority", "linker"),
    [
        ("approved_default", "approved", False),
        ("gate_default", "gate", False),
        ("approved_linker", "approved", True),
        ("gate_linker", "gate", True),
    ],
)
def test_research_delivery_approved_and_gate_default_and_linker(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
    scenario: str,
    authority: str,
    linker: bool,
) -> None:
    world = (tmp_path / scenario / "world").resolve()
    report = _research_report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario=scenario,
    )
    _assert_common_delivery(
        report,
        authority=authority,
        linker=linker,
        world=world,
    )


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("absent_registration", "report not registered"),
        ("intermediate_only", "report not registered"),
        ("linker_missing_own_registration", "report not registered"),
        ("linker_failed", "run failed"),
        ("linker_finalizer_failed", "finalizer failed"),
        ("researcher_failed_lead_unstarted", "run failed"),
    ],
)
def test_research_negative_and_refusal_histories(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
    case: str,
    expected_reason: str,
) -> None:
    world = (tmp_path / case / "world").resolve()
    report = _research_report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario=case,
    )
    assert report["case"] == case
    assert report["ledger_note_state"] == "failed"
    assert expected_reason in (report["ledger_note_reason"] or "")
    assert report["bob_state"] == "failed"
    assert report["report_artifact"] is None
    assert report["trips"]["active"] is False
    assert report["trips"]["total_count"] == 0
