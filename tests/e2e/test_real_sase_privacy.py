"""Privacy sentinels on real return, redo, grant, journal, CLI, and log surfaces."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.privacy import (
    FEEDBACK_MARKER,
    PRIVATE_IMAGE_MARKERS,
    PRIVATE_NOTE_MARKERS,
    PRIVATE_PLAN_MARKER,
    PRIVATE_REPORT_MARKER,
    PRIVATE_REQUIREMENT_MARKERS,
    PRIVATE_SOURCE_MARKER,
    PRIVATE_TITLE_MARKERS,
    BobRequestExpectation,
    all_markers,
    collect_bob_request_blobs,
    scan_strict_blobs,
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
    assert set(report["attachment_read_proofs"]) == {
        "private_direct",
        "private_plan",
        "private_research",
        "private_redo",
        "public",
    }
    assert all(report["attachment_read_proofs"].values())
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
    assert report["private_source"]["observation_refused"] is True
    assert report["private_source"]["observation_request_absent"] is True
    assert report["private_source"]["matching_request_count"] == 0
    assert report["private_source"]["public_stores_unchanged"] is True
    assert report["private_source"]["no_submit"] is True
    assert report["private_source"]["no_new_grants"] is True
    assert report["private_source"]["no_new_reservations"] is True
    assert report["private_source"]["grant_identity_count"] > 0
    assert report["private_source"]["reservation_identity_count"] > 0
    assert report["negative_controls_detected"] is True
    assert set(report["negative_control_surfaces"]) == {
        "public_store",
        "approved_launch_sqlite",
        "shared_sase_cli",
        "generation2_feedback_field",
        "bob_request_warning",
        "bob_request_unrelated_field",
        "bob_public_request_row",
        "bob_request_stderr",
    }
    assert all(
        isinstance(surface, str) and surface.startswith("shared.bob_cli[")
        for control, surface in report["negative_control_surfaces"].items()
        if control.startswith("bob_")
    )
    request_coverage = report["bob_request_coverage"]
    assert request_coverage["response_calls"] > 0
    assert request_coverage["stderr_calls"] > 0
    assert request_coverage["bulk_calls"] > 0
    assert request_coverage["bulk_records"] > 0
    assert request_coverage["targeted_calls"] > 0
    assert request_coverage["targeted_records"] > 0
    expected_private_fields = {
        f"{mode}.{field}"
        for mode in ("direct", "plan", "research")
        for field in ("title", "requirement", "note", "image")
    } | {"private_source.title"}
    assert set(request_coverage["expected_private_fields"]) == expected_private_fields
    assert set(request_coverage["seen_private_fields"]) == expected_private_fields
    assert set(request_coverage["seen_private_fields_bulk"]) == expected_private_fields
    assert "private_source.title" in set(
        request_coverage["seen_private_fields_targeted"]
    )
    assert len(report["scan_stages"]) >= 8
    assert all(stage["private_marker_hits"] == 0 for stage in report["scan_stages"])
    assert all(stage["public_store_count"] == 6 for stage in report["scan_stages"])
    required_surfaces = {
        "public.sase.primary",
        "public.sase.beads",
        "public.sase.plans",
        "public.sase.research",
        "public.sase.agents",
        "public.sase.attachments",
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
            *PRIVATE_NOTE_MARKERS.values(),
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


def test_real_privacy_mirror_acceptance_covers_notes_jpeg_pages_and_mixed_vis(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    override = json.dumps(
        {
            "gh_e2e-org__body-lab/primary": "public",
            "gh_e2e-org__body-lab/plans": "public",
            "gh_e2e-org__body-lab/agents": "public",
            "gh_e2e-org__body-lab/beads": "private",
            "gh_e2e-org__body-lab/research": "private",
            "gh_e2e-org__sase-lab/primary": "public",
            "gh_e2e-org__sase-lab/plans": "public",
            "gh_e2e-org__sase-lab/agents": "public",
            "gh_e2e-org__sase-lab/beads": "public",
            "gh_e2e-org__sase-lab/research": "public",
        }
    )
    proc = run_real_sase_case(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        mode="privacy_mirror",
        extra_env={"E2E_SANDBOX_VISIBILITY_JSON": override},
        timeout=420,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report: dict[str, Any] = json.loads(proc.stdout)
    assert report["driver_mode"] == "privacy_mirror"
    assert report["two_notes"] is True
    assert report["image_only"] is True
    assert report["jpeg"] is True
    assert report["public_page_raw_url"] is True
    assert report["public_cli_empty_cas"] is True
    assert report["mixed_vis_private"] is True
    assert report["second_reader"] is True
    assert report["replay_idempotent"] is True
    assert report["unknown_zero_public_writes"] is True
    assert report["refused_zero_public_writes"] is True


def test_bob_request_collection_scans_warnings_and_unrelated_commands() -> None:
    title = PRIVATE_TITLE_MARKERS["direct"]
    requirement = PRIVATE_REQUIREMENT_MARKERS["direct"]
    excluded = PRIVATE_NOTE_MARKERS["direct"]
    image = PRIVATE_IMAGE_MARKERS["direct"]
    identity = ("areas/body-lab.md", "intent-123")
    record = {
        "locator": "areas/body-lab.md#task-1",
        "digest": "digest-123",
        "lane": "open",
        "line": 6,
        "blocked_reason": None,
        "eligible": True,
        "mode": "agent",
        "residence": identity[0],
        "parent_chain": [],
        "snapshot": {
            "title": f"private task {title}",
            "reqs": [{"n": 1, "text": f"open requirement {requirement}"}],
            "notes": [
                {"text": f"excluded context {excluded}"},
                {"text": f"![[img/{image}]]"},
            ],
            "images": [f"img/{image}"],
        },
        "flags": {"gmail": False, "recurring": False, "prj_line": False},
        "agent_links": [],
        "occurrence": 0,
        "note_revision": "a" * 16,
        "intent_digest": identity[1],
    }
    bulk = {
        "schema_version": 1,
        "requests": [record],
        "warnings": [title],
    }
    targeted = {"schema_version": 1, "request": record, "warnings": []}
    calls = [
        {
            "argv": ["/tmp/bob", "agents", "requests", "-f", "json"],
            "returncode": 0,
            "stdout": json.dumps(bulk),
            "stderr": "",
            "payload": bulk,
        },
        {
            "argv": [
                "/tmp/bob",
                "agents",
                "requests",
                "--task",
                "areas/body-lab.md#task-1",
                "-f",
                "json",
            ],
            "returncode": 0,
            "stdout": json.dumps(targeted),
            "stderr": "",
            "payload": targeted,
        },
        {
            "argv": ["/tmp/bob", "agents", "show", "--agent", "requests"],
            "returncode": 0,
            "stdout": json.dumps({"warnings": [title]}),
            "stderr": "",
            "payload": {"warnings": [title]},
        },
        {
            "argv": ["/tmp/bob", "agents", "show", "--agent", "other"],
            "returncode": 0,
            "stdout": json.dumps({"warnings": [title]}),
            "stderr": "",
            "payload": {"warnings": [title]},
        },
        {
            "argv": ["/tmp/bob", "agents", "requests", "-f", "json"],
            "returncode": 1,
            "stdout": json.dumps(bulk),
            "stderr": "",
            "payload": bulk,
        },
        {
            "argv": ["/tmp/bob", "agents", "requests", "-f", "json"],
            "returncode": 0,
            "stdout": json.dumps({"schema_version": 1, "requests": "bad"}),
            "stderr": "",
            "payload": {"schema_version": 1, "requests": "bad"},
        },
        {
            "argv": ["/tmp/bob", "agents", "requests", "-f", "json"],
            "returncode": 0,
            "stdout": f'{{"warnings":["{title}"],',
            "stderr": "",
            "payload": None,
        },
    ]
    expectation = BobRequestExpectation(
        label="direct",
        mode="agent",
        title=title,
        requirement=requirement,
        note=excluded,
        image=image,
    )
    blobs, allowances, coverage = collect_bob_request_blobs(
        calls,
        expected_requests={identity: expectation},
    )
    hits = scan_strict_blobs(blobs, allowed_fields=allowances)
    expected_surfaces = {
        "shared.bob_cli[0].response.warnings[0]",
        "shared.bob_cli[2].response.warnings[0]",
        "shared.bob_cli[3].response.warnings[0]",
        "shared.bob_cli[6].response",
        "shared.bob_cli[4].response.warnings[0]",
        "shared.bob_cli[4].response.requests[0].snapshot.title",
        "shared.bob_cli[4].response.requests[0].snapshot.reqs[0].text",
        "shared.bob_cli[4].response.requests[0].snapshot.notes[0].text",
        "shared.bob_cli[4].response.requests[0].snapshot.notes[1].text",
        "shared.bob_cli[4].response.requests[0].snapshot.images[0]",
    }
    if {hit.surface for hit in hits} != expected_surfaces:
        raise AssertionError("Bob request scanner missed a planted surface")
    if coverage["bulk_calls"] != 1 or coverage["targeted_calls"] != 1:
        raise AssertionError("Bob request collection did not count both envelopes")
    if coverage["bulk_records"] != 1 or coverage["targeted_records"] != 1:
        raise AssertionError("Bob request collection did not count both records")
    if set(coverage["seen_private_fields_bulk"]) != set(
        coverage["expected_private_fields"]
    ):
        raise AssertionError("bulk response omitted expected private fields")
    if set(coverage["seen_private_fields_targeted"]) != set(
        coverage["expected_private_fields"]
    ):
        raise AssertionError("targeted response omitted expected private fields")
    if any(
        surface.startswith("shared.bob_cli[4].response")
        or surface.startswith("shared.bob_cli[5].response")
        for surface in allowances
    ):
        raise AssertionError("failed or malformed requests received allowances")


@pytest.mark.parametrize("targeted", [True, False])
def test_ordered_snapshot_allows_only_matched_v2_input_leaves(targeted: bool) -> None:
    private = PRIVATE_TITLE_MARKERS["direct"]
    identity = ("areas/private.md", "expected")
    record = {
        "residence": identity[0],
        "intent_digest": identity[1],
        "mode": "agent",
        "snapshot": {
            "title_parts": [{"text": private}],
            "rows": [{"parts": [{"text": private, "display": private}]}],
            "attachments": [{"path": private, "other": private}],
            "relations": [
                {"targets": [{"display": private, "path": private, "stem": private}]}
            ],
        },
    }
    argv = ["bob", "agents", "requests"]
    if targeted:
        argv.extend(["--task", "areas/private.md#^sample"])
    envelope = {"request": record} if targeted else {"requests": [record]}
    relative = "request" if targeted else "requests[0]"
    calls = [
        {
            "argv": argv,
            "returncode": 0,
            "payload": {"schema_version": version, **envelope},
        }
        for version in (2, 1)
    ]
    blobs, allowed, _ = collect_bob_request_blobs(
        calls,
        expected_requests={
            identity: BobRequestExpectation("direct", "agent", title=private)
        },
    )
    prefix = f"shared.bob_cli[0].response.{relative}.snapshot."
    fields = {
        "title_parts[0].text",
        "rows[0].parts[0].text",
        "rows[0].parts[0].display",
        "attachments[0].path",
        "relations[0].targets[0].display",
        "relations[0].targets[0].path",
    }
    assert set(allowed) == {prefix + field for field in fields}
    hits = scan_strict_blobs([*blobs, ("gate", record)], allowed_fields=allowed)
    assert {hit.surface for hit in hits if hit.surface.startswith(prefix)} == {
        prefix + "attachments[0].other",
        prefix + "relations[0].targets[0].stem",
    }
    for name in (f"shared.bob_cli[1].response.{relative}", "gate"):
        assert {name + ".snapshot." + field for field in fields} <= {
            hit.surface for hit in hits
        }


def test_bob_request_collection_allows_consumed_tag_snapshots() -> None:
    title = PRIVATE_TITLE_MARKERS["direct"]
    requirement = PRIVATE_REQUIREMENT_MARKERS["direct"]
    excluded = PRIVATE_NOTE_MARKERS["direct"]
    image = PRIVATE_IMAGE_MARKERS["direct"]
    identity = ("areas/body-lab.md", "intent-original")
    record = {
        "locator": "areas/body-lab.md#^claimed",
        "digest": "digest-claimed",
        "lane": "in_progress",
        "line": 6,
        "blocked_reason": None,
        "eligible": True,
        "mode": None,
        "residence": identity[0],
        "parent_chain": [],
        "snapshot": {
            "title": f"private task {title}",
            "reqs": [{"n": 1, "text": f"open requirement {requirement}"}],
            "notes": [
                {"text": f"excluded context {excluded}"},
                {"text": f"![[img/{image}]]"},
            ],
            "images": [f"img/{image}"],
        },
        "flags": {"gmail": False, "recurring": False, "prj_line": False},
        "agent_links": [{"target": "agents/2026/sase-77"}],
        "occurrence": 0,
        "note_revision": "b" * 16,
        "intent_digest": "intent-after-claim",
    }
    mismatched = dict(record)
    mismatched["residence"] = "areas/other.md"
    targeted = {"schema_version": 1, "request": record, "warnings": []}
    other = {"schema_version": 1, "request": mismatched, "warnings": []}
    calls = [
        {
            "argv": [
                "/tmp/bob",
                "agents",
                "requests",
                "--task",
                "areas/body-lab.md#^claimed",
                "-f",
                "json",
            ],
            "returncode": 0,
            "stdout": json.dumps(targeted),
            "stderr": "",
            "payload": targeted,
        },
        {
            "argv": [
                "/tmp/bob",
                "agents",
                "requests",
                "--task",
                "areas/other.md#^claimed",
                "-f",
                "json",
            ],
            "returncode": 0,
            "stdout": json.dumps(other),
            "stderr": "",
            "payload": other,
        },
    ]
    blobs, allowances, coverage = collect_bob_request_blobs(
        calls,
        expected_requests={
            identity: BobRequestExpectation(
                label="direct",
                mode="agent",
                title=title,
                requirement=requirement,
                note=excluded,
                image=image,
            )
        },
    )
    hits = scan_strict_blobs(blobs, allowed_fields=allowances)
    claimed_prefix = "shared.bob_cli[0].response.request.snapshot"
    if any(hit.surface.startswith(claimed_prefix) for hit in hits):
        raise AssertionError("consumed-tag snapshot leaves were not allowed")
    if f"{claimed_prefix}.notes[1].text" not in allowances:
        raise AssertionError("image embed in a consumed-tag note was not allowed")
    other_hits = {
        hit.surface for hit in hits if hit.surface.startswith("shared.bob_cli[1]")
    }
    if other_hits != {
        "shared.bob_cli[1].response.request.snapshot.title",
        "shared.bob_cli[1].response.request.snapshot.reqs[0].text",
        "shared.bob_cli[1].response.request.snapshot.notes[0].text",
        "shared.bob_cli[1].response.request.snapshot.notes[1].text",
        "shared.bob_cli[1].response.request.snapshot.images[0]",
    }:
        raise AssertionError("unmatched consumed-tag snapshot was not scanned")
    if coverage["targeted_calls"] != 2 or coverage["targeted_records"] != 2:
        raise AssertionError("consumed-tag collection missed a targeted envelope")
    if set(coverage["seen_private_fields_targeted"]) != set(
        coverage["expected_private_fields"]
    ):
        raise AssertionError("consumed-tag response omitted expected private fields")


def test_bob_request_warning_leak_control_keeps_worker_allowances() -> None:
    title = PRIVATE_TITLE_MARKERS["direct"]
    requirement = PRIVATE_REQUIREMENT_MARKERS["direct"]
    excluded = PRIVATE_NOTE_MARKERS["direct"]
    image = PRIVATE_IMAGE_MARKERS["direct"]
    identity = ("areas/body-lab.md", "intent-123")
    record = {
        "locator": "areas/body-lab.md#task-1",
        "digest": "digest-123",
        "lane": "open",
        "line": 6,
        "blocked_reason": None,
        "eligible": True,
        "mode": "agent",
        "residence": identity[0],
        "parent_chain": [],
        "snapshot": {
            "title": f"private task {title}",
            "reqs": [{"n": 1, "text": f"open requirement {requirement}"}],
            "notes": [
                {"text": f"excluded context {excluded}"},
                {"text": f"![[img/{image}]]"},
            ],
            "images": [f"img/{image}"],
        },
        "flags": {"gmail": False, "recurring": False, "prj_line": False},
        "agent_links": [],
        "occurrence": 0,
        "note_revision": "a" * 16,
        "intent_digest": identity[1],
    }
    bulk = {
        "schema_version": 1,
        "requests": [record],
        "warnings": [title],
    }
    calls = [
        {
            "argv": ["/tmp/bob", "agents", "requests", "-f", "json"],
            "returncode": 0,
            "stdout": json.dumps(bulk),
            "stderr": "",
            "payload": bulk,
        }
    ]
    blobs, allowances, _coverage = collect_bob_request_blobs(
        calls,
        expected_requests={
            identity: BobRequestExpectation(
                label="direct",
                mode="agent",
                title=title,
                requirement=requirement,
                note=excluded,
                image=image,
            )
        },
    )
    worker_read = {
        "issue": {
            "title": f"private task {title}",
            "description": "worker rules",
            "task_type_fields": {"bob_task": f"open requirement {requirement}"},
        }
    }
    shared = [
        *blobs,
        ("shared.sase_cli[0].stdout", worker_read),
        (
            "shared.launch_captures[0].worker_query",
            f"research prompt {title} {requirement}",
        ),
    ]
    worker_allowances = {
        "shared.sase_cli[0].stdout.issue.title": (title,),
        "shared.sase_cli[0].stdout.issue.task_type_fields.bob_task": (
            title,
            requirement,
        ),
        "shared.launch_captures[0].worker_query": (title, requirement),
    }
    hits = scan_strict_blobs(
        shared,
        allowed_fields={**allowances, **worker_allowances},
    )
    expected_surface = "shared.bob_cli[0].response.warnings[0]"
    if len(hits) != 1 or hits[0].surface != expected_surface or hits[0].marker != title:
        found = ", ".join(f"{hit.surface}:{hit.marker}" for hit in hits) or "none"
        raise AssertionError(
            "warning leak control did not isolate the planted surface "
            f"(expected {expected_surface}:{title}; found {found})"
        )
    without_worker = scan_strict_blobs(shared, allowed_fields=allowances)
    extra = {hit.surface for hit in without_worker} - {expected_surface}
    if extra != {
        "shared.sase_cli[0].stdout.issue.title",
        "shared.sase_cli[0].stdout.issue.task_type_fields.bob_task",
        "shared.launch_captures[0].worker_query",
    }:
        raise AssertionError(
            "warning leak control fixture missed worker-read extra hits"
        )
