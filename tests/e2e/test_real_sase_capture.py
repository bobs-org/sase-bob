"""Installed research-highlights hook capture proofs with real Bob CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, cast

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def _capture_script() -> Path:
    raw = os.environ.get("BOB_E2E_RESEARCH_CAPTURE", "").strip()
    if not raw:
        pytest.fail(
            "BOB_E2E_RESEARCH_CAPTURE is required for this explicit capture e2e lane; "
            "set it to chezmoi's executable "
            "home/bin/executable_bob_research_capture."
        )
    path = Path(raw)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        pytest.fail(
            "BOB_E2E_RESEARCH_CAPTURE must be an absolute path to an executable "
            f"capture script, got {raw!r}."
        )
    return path.resolve()


def _capture_report(
    world: Path,
    *,
    bob_bin: Path,
    runtime: dict[str, Path],
    scenario: str,
    script: Path,
) -> dict[str, Any]:
    proc = run_real_sase_case(
        world,
        bob_bin=bob_bin,
        runtime=runtime,
        mode="capture",
        extra_env={
            "E2E_RESEARCH_SCENARIO": scenario,
            "BOB_E2E_RESEARCH_CAPTURE": str(script),
        },
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return cast(dict[str, Any], json.loads(proc.stdout.strip().splitlines()[-1]))


@pytest.mark.parametrize(
    ("scenario", "linker", "url_result"),
    [
        ("capture_default", False, "failure"),
        ("capture_linker_url_success", True, "success"),
        ("capture_linker_url_failure", True, "failure"),
    ],
)
def test_research_highlights_captures_only_canonical_adds_once(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
    scenario: str,
    linker: bool,
    url_result: str,
) -> None:
    script = _capture_script()
    world = (tmp_path / scenario / "world").resolve()
    report = _capture_report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        scenario=scenario,
        script=script,
    )

    assert report["driver_mode"] == "capture"
    assert report["canonical_report_artifact"].startswith("file:explicit:")
    assert (
        report["final_ledger"]["report_artifact"] == report["canonical_report_artifact"]
    )
    assert (
        report["final_bob_note"]["report_artifact"]
        == report["canonical_report_artifact"]
    )

    capture = report["capture"]
    assert capture["script"] == str(script)
    assert capture["url_result"] == url_result
    hooks = capture["hook_results"]
    assert sum(row["captures"] for row in hooks) == 1
    assert sum(row["matched_adds"] for row in hooks) == 1
    assert all(row["captures"] == row["matched_adds"] for row in hooks)

    draft = next(row for row in hooks if row["agent_name"].endswith(".cdx"))
    assert draft["outcome"] == "no_match"
    if linker:
        intermediate = next(
            row for row in hooks if row["rel_path"].endswith("__final.md")
        )
        assert intermediate["outcome"] == "no_match"

    canonical = next(row for row in hooks if row["captures"] == 1)
    assert canonical["outcome"] == "batch_dispatched"
    assert canonical["replay_outcome"] == "batch_already_present"
    assert canonical["execute_exit"] == 0
    assert canonical["bob_ref_count_after_replay"] == len(canonical["bob_calls"])
    assert len(canonical["ref_create_args"]) == 1

    expected_publisher = (
        f"{report['work_research']['clan']}.linker"
        if linker
        else report["work_research"]["lead_name"]
    )
    expected_credit = (
        report["work_research"]["lead_name"]
        if not linker or url_result == "success"
        else expected_publisher
    )
    create_args = canonical["ref_create_args"][0]
    publication = report["published"][-1]
    target = Path(publication["checkout"]) / publication["relpath"]
    assert canonical["commit_sha"] == publication["commit_sha"]
    assert canonical["rel_path"] == publication["relpath"]
    assert canonical["agent_name"] == publication["publisher"] == expected_publisher
    assert publication["artifact_id"] == report["canonical_report_artifact"]
    assert [call["argv"] for call in canonical["bob_calls"]] == [
        ["ref", "show", target.stem, "-f", "json"],
        ["ref", "create", "--help"],
        create_args,
    ]
    assert create_args[:3] == ["ref", "create", str(target)]
    assert create_args[create_args.index("-N") + 1] == target.stem
    assert create_args[create_args.index("-P") + 1] == "Sase Lab"
    assert create_args[create_args.index("-g") + 1] == expected_credit
    assert capture["canonical_publisher"] == expected_publisher
    assert capture["agent_note_report_identity"] == report["canonical_report_artifact"]

    expected_artifact_creates = 2 if linker else 1
    assert len(capture["artifact_audits"]) == expected_artifact_creates
    assert all(audit["outcome"] == "no_match" for audit in capture["artifact_audits"])
    assert all(len(audit["events"]) == 1 for audit in capture["artifact_audits"])
    events = [audit["events"][0] for audit in capture["artifact_audits"]]
    assert all(e["op"] == "ADD" and e["sidecar_role"] == "research" for e in events)
    assert {(e["rel_path"], e["agent_name"]) for e in events} == {
        (p["relpath"], p["publisher"]) for p in report["published"]
    }

    url_calls = capture["sase_calls"]
    if linker:
        assert len(url_calls) == 1
        assert url_calls[0]["argv"] == [
            "agent",
            "url",
            report["work_research"]["lead_name"],
            "--cwd",
            str(target.parent),
        ]
        if url_result == "success":
            assert create_args[create_args.index("-u") + 1] == (
                "https://agents.example.invalid/research/final"
            )
        elif canonical["agent_url"]:
            assert create_args[create_args.index("-u") + 1] == canonical["agent_url"]
        else:
            assert "-u" not in create_args
    else:
        assert url_calls == []
