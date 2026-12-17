"""Real return, redo, grant, journal, CLI, and log privacy proofs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, cast

from e2e.harness import SENTINEL_NOTE
from e2e.privacy import (
    FEEDBACK_MARKER,
    PRIVACY_FEEDBACK,
    SNAPSHOT_MARKER,
    LogCapture,
    MarkerHit,
    assert_clean,
    format_hits,
    inject_marker,
    scan_blobs,
    scan_text,
    split_description,
)
from e2e.real_sase_authority import (
    approved_launch_cli,
    enable_approved_launch,
    grant_next_request,
    handoff_cli,
    set_bead_in_progress,
)
from e2e.real_sase_close_helpers import (
    finish_worker_bead,
    pickup_worker_with_lifecycle,
    read_return_record,
    run_bead_close_refusal,
)
from e2e.real_sase_completion import materialize_enforced_completion


def _tick(world: Any, label: str) -> dict[str, Any]:
    result = world.tick()
    if result.errors:
        raise AssertionError(f"{label} tick failed: {result.errors}")
    return cast(dict[str, Any], result.to_json())


def _request(world: Any, generation: int) -> Any:
    found = [
        request for request in world.requests() if request.generation == generation
    ]
    if len(found) != 1:
        raise AssertionError(f"generation {generation} has {len(found)} requests")
    return found[0]


def _redo(world: Any, prior_bead: str) -> dict[str, Any]:
    proc = subprocess.run(
        [
            str(world.bob_bin),
            "agents",
            "redo",
            "--agent",
            prior_bead,
            "--expect-state",
            "review",
            "--feedback-file",
            "-",
            "--format",
            "json",
        ],
        cwd=world.root,
        env=dict(world.env),
        input=PRIVACY_FEEDBACK,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    world.bob_calls.append(
        {
            "argv": [str(world.bob_bin), "agents", "redo", "--feedback-file", "-"],
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "payload": None,
        }
    )
    if proc.returncode != 0:
        raise AssertionError(
            "debug bob agents redo failed: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"redo did not return JSON: {proc.stdout!r}") from exc
    world.bob_calls[-1]["payload"] = payload
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise AssertionError(f"redo returned an invalid response: {payload!r}")
    return {"payload": payload, "stdout": proc.stdout, "stderr": proc.stderr}


def _scan(world: Any, *extra: object) -> int:
    blobs = world.output_blobs(*extra)
    assert_clean(scan_blobs(blobs))
    return len(blobs)


def _require_marker(text: str, marker: str, *, where: str) -> None:
    if marker not in text:
        raise AssertionError(f"{where} is missing {marker}")


def run_privacy_proofs(world: Any) -> dict[str, Any]:
    """Exercise return, redo, grants, journals, CLI, notifications, and logs."""
    logs = LogCapture()
    logs.attach()
    surfaces = 0
    try:
        gate = world.fixture_report()
        _require_marker(world.read_note(), SNAPSHOT_MARKER, where="vault input")
        _require_marker(world.read_note(), SENTINEL_NOTE, where="vault input")
        prior_id = str(gate["bead_id"])
        prior = _request(world, 1)
        record = world.beads.bead(world.project.key, prior_id)
        if record is None:
            raise AssertionError("drafted bead is missing after fixture_report")
        _require_marker(record.description, SNAPSHOT_MARKER, where="bead snapshot")
        worker = world.cli(
            "bead",
            "read",
            prior_id,
            "-r",
            "Privacy worker-read of the drafted bead",
            "--format",
            "json",
            cwd=Path(world.project_root),
            check=True,
        )
        worker_payload = json.loads(worker.stdout)
        worker_issue = (
            worker_payload.get("issue", worker_payload)
            if isinstance(worker_payload, dict)
            else {}
        )
        if not isinstance(worker_issue, dict):
            raise AssertionError("worker bead read omitted issue data")
        worker_read = str(worker_issue.get("description") or "")
        _require_marker(worker_read, SNAPSHOT_MARKER, where="worker read")
        surfaces += _scan(world)

        if not prior.gate_request_id:
            raise AssertionError("generation 1 has no launch gate")
        first_launch = world.answer_launch(str(prior.gate_request_id))
        if getattr(first_launch, "status", "") != "ok":
            raise AssertionError(f"generation 1 Launch answer failed: {first_launch}")
        pickup = pickup_worker_with_lifecycle(world, prior_id)
        refusal = run_bead_close_refusal(world, prior_id)
        surfaces += _scan(world)

        finish = finish_worker_bead(world, prior_id)
        stored = read_return_record(world, prior_id)
        for field in ("summary", "verify", "evidence"):
            blob = (
                stored[field] if field != "evidence" else " ".join(stored["evidence"])
            )
            if FEEDBACK_MARKER in str(blob) or SNAPSHOT_MARKER in str(blob):
                raise AssertionError(f"return.{field} leaked a privacy marker")
        completion = materialize_enforced_completion(
            world,
            prior_id,
            timestamp="20261215174001",
            finalizer_status="success",
        )
        review_ticks = [_tick(world, "privacy review") for _ in range(2)]
        surfaces += _scan(world)

        first_redo = _redo(world, prior_id)
        retry_redo = _redo(world, prior_id)
        change = first_redo["payload"].get("change_request")
        if not isinstance(change, dict) or change.get("feedback") != PRIVACY_FEEDBACK:
            raise AssertionError("Bob did not retain the privacy feedback marker")
        if retry_redo["payload"].get("changed") is not False:
            raise AssertionError("exact redo retry was not idempotent")
        _require_marker(
            str(change.get("feedback") or ""),
            FEEDBACK_MARKER,
            where="bob change_request",
        )

        drafted = _tick(world, "privacy redo draft")
        gated = _tick(world, "privacy redo gate")
        nxt = _request(world, 2)
        next_id = str(nxt.bead_id or "")
        if not next_id:
            raise AssertionError("redo did not draft generation 2")
        next_record = world.beads.bead(world.project.key, next_id)
        if next_record is None:
            raise AssertionError("generation 2 bead is missing")
        head, tail = split_description(next_record.description)
        _require_marker(head, SNAPSHOT_MARKER, where="N+1 snapshot")
        if tail is None or FEEDBACK_MARKER not in tail:
            raise AssertionError("N+1 omitted quoted redo feedback")
        if FEEDBACK_MARKER in head:
            raise AssertionError("redo feedback leaked outside Requested changes")
        prior_after = world.beads.bead(world.project.key, prior_id)
        if prior_after is None or FEEDBACK_MARKER in (prior_after.description or ""):
            raise AssertionError("generation 1 description received redo feedback")
        surfaces += _scan(world)

        check = handoff_cli(world, "check")
        if check.get("status") != "busy":
            raise AssertionError(f"handoff --check expected busy, got {check}")
        if not nxt.gate_request_id:
            raise AssertionError("generation 2 has no launch gate")
        launch = world.answer_launch(str(nxt.gate_request_id))
        if getattr(launch, "status", "") != "ok":
            raise AssertionError(f"generation 2 Launch answer failed: {launch}")
        enabled = enable_approved_launch(world)
        applied = handoff_cli(world, "apply")
        if applied.get("status") != "ok":
            raise AssertionError(f"handoff --apply failed: {applied}")
        set_bead_in_progress(world, next_id)
        dry_run = approved_launch_cli(world, "dry-run", "--json")
        status = approved_launch_cli(world, "status", "--json")
        granted = grant_next_request(world, "Mulch the roses", "garden-mulch")
        world.log_lines.extend(logs.records)
        surfaces += _scan(world)

        poisoned = inject_marker("captured-ok", SENTINEL_NOTE)
        negative = scan_text("negative.control", poisoned)
        if format_hits(negative) != [str(MarkerHit("negative.control", SENTINEL_NOTE))]:
            raise AssertionError(f"negative control did not fail cleanly: {negative}")
        leaky = record.description + f"\n{FEEDBACK_MARKER}\n"
        leak_hits = scan_text("bead.prior.description", leaky)
        if not any(hit.marker == FEEDBACK_MARKER for hit in leak_hits):
            raise AssertionError("scanner missed feedback outside Requested changes")
    finally:
        logs.detach()

    world.assert_paths_isolated()
    return {
        "bead_id": prior_id,
        "next_bead_id": next_id,
        "snapshot_in_vault": SNAPSHOT_MARKER in world.read_note(),
        "snapshot_in_worker_read": SNAPSHOT_MARKER in worker_read,
        "feedback_in_n1": FEEDBACK_MARKER in next_record.description,
        "close_refusal": refusal,
        "pickup": pickup,
        "finish": finish,
        "stored_return": stored,
        "completion_verdict": completion.get("verdict"),
        "redo_changed": first_redo["payload"].get("changed"),
        "redo_retry_changed": retry_redo["payload"].get("changed"),
        "handoff_check": check.get("status"),
        "handoff_apply": applied.get("status"),
        "dry_run_exit": dry_run["exit"],
        "status_exit": status["exit"],
        "granted_state": granted.grant_state,
        "surfaces_scanned": surfaces,
        "review_ticks": review_ticks,
        "drafted_tick": drafted,
        "gated_tick": gated,
        "enabled_flag": enabled.get("scheduler_status"),
        "negative_control": format_hits(negative),
        "cli_call_count": len(world._cli_calls),
        "log_line_count": len(world.log_lines),
        "submit_attempts": world.submit_attempts,
        "resolved_paths": [str(path) for path in world.resolved_write_paths()],
    }


__all__ = ["run_privacy_proofs"]
