"""The source-backed fixture carries a tagged Bob task to a real SASE gate."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def _report(
    world: Path,
    *,
    bob_bin: Path,
    runtime: dict[str, Path],
    mode: str = "gate",
    hostile_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    proc = run_real_sase_case(
        world,
        bob_bin=bob_bin,
        runtime=runtime,
        mode=mode,
        hostile_overrides=hostile_overrides,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def _assert_real_gate(report: dict[str, Any], world: Path) -> None:
    assert report["project_name"] == "Garden Lab"
    project_key = str(report["project_key"])
    assert project_key != report["project_name"]
    assert report["task_type"] == "bob"
    request_id = str(report["request_id"])
    digest = hashlib.sha256(request_id.encode()).hexdigest()[:12]
    assert report["request_digest"] == digest
    assert report["external_ref"] == f"bob:req:{digest}"
    assert report["fields"]["request_digest"] == digest
    assert report["cli_read_id"] == report["bead_id"]
    assert report["gate_state"] == "pending"
    assert report["pending_gate_count"] == 1
    assert report["gate_id"]
    assert any("Garden Lab" in line for line in report["gate_presentation"])
    assert report["submit_attempts"] == []
    assert report["bob_note_count"] == 1
    assert len(report["tick_outcomes"]) == 3
    for path in report["resolved_paths"]:
        assert Path(path).resolve().is_relative_to(world.resolve())
    modules = report["source_modules"]
    assert (
        Path(modules["sase"])
        .resolve()
        .is_relative_to((runtime_path(report, "sase_source") / "src").resolve())
    )
    assert (
        Path(modules["bob_sase"])
        .resolve()
        .is_relative_to((runtime_path(report, "bob_source") / "src").resolve())
    )
    assert Path(modules["binding"]).is_file()
    assert (
        Path(modules["sase_cli"]).resolve()
        == runtime_path(report, "python").parent / "sase"
    )
    assert Path(modules["bob_cli"]).is_absolute()
    assert Path(modules["tools_bin"]).resolve().is_relative_to(world.resolve())
    assert modules["gh_available"] is False


def runtime_path(report: dict[str, Any], key: str) -> Path:
    modules = report["source_modules"]
    return Path(modules[key])


def test_tagged_task_reaches_a_real_source_sase_launch_gate(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    report = _report(world, bob_bin=bob_e2e_bin, runtime=source_sase_runtime)
    _assert_real_gate(report, world)


def test_real_sase_driver_ignores_hostile_inherited_paths(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    hostile = (tmp_path / "outside-hostile-state").resolve()
    report = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        hostile_overrides={
            "SASE_HOME": str(hostile / "sase-home"),
            "SASE_SDD_DIR": str(hostile / "sdd"),
            "SASE_SDD_BEADS_DIR": str(hostile / "beads"),
            "SASE_SDD_PLANS_DIR": str(hostile / "plans"),
            "SASE_AGENT_IDENTITY": "host-agent-identity",
            "SASE_MONITOR_ID": "host-monitor-id",
            "SASE_FINALIZER_NONCE": "host-finalizer-nonce",
            "SASE_ARTIFACTS_DIR": str(hostile / "artifacts"),
            "BOB_DIR": str(hostile / "vault"),
            "XDG_CONFIG_HOME": str(hostile / "config"),
            "GIT_CONFIG_GLOBAL": str(hostile / "gitconfig"),
        },
    )
    _assert_real_gate(report, world)
    dropped = set(report["discarded_inherited_keys"])
    assert {
        "SASE_HOME",
        "SASE_SDD_DIR",
        "SASE_SDD_BEADS_DIR",
        "SASE_SDD_PLANS_DIR",
        "SASE_AGENT_IDENTITY",
        "SASE_MONITOR_ID",
        "SASE_FINALIZER_NONCE",
        "SASE_ARTIFACTS_DIR",
        "BOB_DIR",
        "XDG_CONFIG_HOME",
        "GIT_CONFIG_GLOBAL",
    } <= dropped
    assert not hostile.exists()


def test_recorded_submit_attempts_survive_a_fresh_process(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    recorded = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        mode="record",
    )
    assert recorded["project_key"] == "gh_e2e-org__garden-lab"
    assert recorded["ack_ids"] == ["e2e-proc-1", "e2e-proc-2"]
    assert len({attempt["proc_id"] for attempt in recorded["submit_attempts"]}) == 2
    assert [attempt["bead_id"] for attempt in recorded["submit_attempts"]] == [
        "e2e-bead-1",
        "e2e-bead-2",
    ]

    reopened = _report(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        mode="reopen",
    )
    assert reopened["submit_attempts"] == recorded["submit_attempts"]
