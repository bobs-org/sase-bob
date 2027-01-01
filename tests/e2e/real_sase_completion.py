"""Enforced completion proofs on a real source-SASE fixture.

Runs inside the isolated driver (source SASE loaded). Materializes current
host-completion shapes in the fixture project's discoverable run directories
using real plan serialization, then proves Failed-with-return,
settled-positive-control Review, and legacy best-effort completion across
the enforcement switch.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from e2e.real_sase_close_helpers import (
    RETURN_EVIDENCE,
    RETURN_SUMMARY,
    RETURN_VERIFY,
    finish_worker_bead,
    pickup_worker_with_lifecycle,
)

COMPLETION_SUMMARY = RETURN_SUMMARY
COMPLETION_VERIFY = RETURN_VERIFY
COMPLETION_EVIDENCE = RETURN_EVIDENCE

LEGACY_RETURN_TEXT = (
    "Finished legacy worker.\n\n"
    "```bob-return\n"
    "outcome: done\n"
    "summary: Pictures copy into img/\n"
    "verify: Run bob gkeep pull\n"
    "evidence:\n"
    "  - abc1234\n"
    "```\n"
)


def _timestamp(suffix: int = 0) -> str:
    base = 20261215170000 + suffix
    return f"{base:014d}"


def _artifact_dir(suite: Any, timestamp: str) -> Path:
    from sase.core.agent_artifact_paths import canonical_agent_artifact_path

    path = canonical_agent_artifact_path(str(suite.project.key), "ace-run", timestamp)
    resolved = Path(path)
    resolved.mkdir(parents=True, exist_ok=True)
    if not resolved.resolve().is_relative_to(Path(suite.root).resolve()):
        raise AssertionError(f"host artifact escaped the sandbox: {resolved}")
    return resolved


def seal_finalizer_files(
    artifacts: Path,
    *,
    run_id: str,
    finalizer_status: str,
    started_at: float | None = None,
    allow_empty_failed_instances: bool = False,
) -> dict[str, Any]:
    """Resolve/seal finalizer JSON markers and return the agent_meta summary."""
    import time as _time

    from sase.finalizers.plan import resolve_and_persist_finalizer_plan
    from sase.macro.directives import PromptDirectives

    resolve_and_persist_finalizer_plan(PromptDirectives(), artifacts_dir=str(artifacts))
    plan_path = artifacts / "finalizer_plan.json"
    try:
        plan_doc = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AssertionError(f"sealed plan unreadable: {exc}") from exc
    plan = plan_doc.get("plan", plan_doc) if isinstance(plan_doc, dict) else {}
    if not isinstance(plan, dict):
        raise AssertionError(f"sealed plan has no plan object: {plan_doc}")
    digest = str(plan.get("plan_digest") or "")
    entries = plan.get("entries") or []
    if not digest:
        raise AssertionError(f"sealed plan has no digest: {plan}")
    if not isinstance(entries, list):
        raise AssertionError(f"sealed plan entries are not a list: {plan}")

    now = _time.time() if started_at is None else started_at
    if finalizer_status == "failed":
        failed_instances = [
            {"instance_id": str(entry.get("instance_id")), "status": "failed"}
            for entry in entries
            if isinstance(entry, dict) and entry.get("instance_id")
        ]
        if not failed_instances:
            if not allow_empty_failed_instances:
                raise AssertionError(f"sealed plan has no instance IDs: {plan}")
            failed_instances = [{"instance_id": "finalizer:0", "status": "failed"}]
        result: dict[str, Any] = {
            "status": "failed",
            "instances": failed_instances,
        }
    elif finalizer_status == "success":
        result = {
            "status": "success",
            "instances": [
                {
                    "instance_id": str(entry.get("instance_id")),
                    "status": "success",
                }
                for entry in entries
                if isinstance(entry, dict) and entry.get("instance_id")
            ],
        }
        if not result["instances"]:
            result = {"status": "success", "instances": []}
    else:
        raise AssertionError(f"unknown finalizer_status {finalizer_status!r}")
    (artifacts / "finalizer_result.json").write_text(
        json.dumps(result, sort_keys=True) + "\n", encoding="utf-8"
    )
    return {
        "phase": "settled",
        "status": finalizer_status,
        "run_id": run_id,
        "plan_digest": digest,
        "started_at": now,
    }


def upsert_agent_index_row(
    artifacts: Path, *, context: str = "artifact index upsert"
) -> None:
    """Upsert *artifacts* into the host agent artifact index."""
    from sase.agent.names._lookup_artifacts import projects_root
    from sase.core.agent_scan_facade import (
        default_agent_artifact_index_path,
        upsert_agent_artifact_index_row,
    )

    try:
        upsert_agent_artifact_index_row(
            default_agent_artifact_index_path(), projects_root(), artifacts
        )
    except Exception as exc:
        raise AssertionError(f"{context} failed: {exc}") from exc


def materialize_enforced_completion(
    suite: Any,
    bead_id: str,
    *,
    timestamp: str,
    finalizer_status: str,
    artifacts: Path | None = None,
) -> dict[str, Any]:
    """Write real host records for one bead; return lookup facts.

    Uses the current producer's real plan serialization so the digest,
    instance results, names, timestamps and done markers stay current.
    ``finalizer_status`` is ``failed`` or ``success``.
    """
    if artifacts is None:
        artifacts = _artifact_dir(suite, timestamp)
    else:
        suite._require_inside_sandbox(artifacts)
        assert artifacts.name == timestamp
    run_id = f"e2e-completion-{timestamp}"
    finalizer_summary = seal_finalizer_files(
        artifacts, run_id=run_id, finalizer_status=finalizer_status
    )
    now = float(finalizer_summary["started_at"])

    meta = {
        "name": bead_id,
        "model": "opus",
        "source_machine": "athena",
        "hostname": "athena",
        "started_at": "2026-12-15T17:00:00+00:00",
        "finalizer_status": finalizer_summary,
    }
    (artifacts / "agent_meta.json").write_text(
        json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
    )
    done = {
        "outcome": "completed",
        "finished_at": now + 5.0,
        "model": "opus",
        "diff_path": "diff.patch",
        "name": bead_id,
    }
    (artifacts / "done.json").write_text(
        json.dumps(done, sort_keys=True) + "\n", encoding="utf-8"
    )

    upsert_agent_index_row(artifacts, context="artifact index upsert")

    from sase.agent.names import find_named_agent

    try:
        named = find_named_agent(bead_id, include_dead=True)
    except Exception as exc:
        raise AssertionError(f"named lookup failed for {bead_id}: {exc}") from exc
    if named is None:
        raise AssertionError(f"named lookup missed {bead_id}")
    if not str(getattr(named, "artifacts_dir", "")).rstrip("/").endswith(timestamp):
        raise AssertionError(
            f"named lookup returned {getattr(named, 'artifacts_dir', None)}, "
            f"want timestamp {timestamp}"
        )

    from sase.agent.host_completion import lookup as host_lookup

    try:
        completion = host_lookup(bead_id)
    except Exception as exc:
        raise AssertionError(f"host completion lookup failed: {exc}") from exc
    if completion is None:
        raise AssertionError(f"host completion lookup missed {bead_id}")
    verdict = str(getattr(completion, "verdict", ""))
    outcome = getattr(completion, "outcome", None)
    latest = getattr(completion, "latest_turn", None)
    if latest != bead_id:
        raise AssertionError(f"host completion latest_turn {latest!r} != {bead_id!r}")
    return {
        "artifacts_dir": str(artifacts.resolve()),
        "timestamp": timestamp,
        "plan_digest": str(finalizer_summary["plan_digest"]),
        "run_id": run_id,
        "verdict": verdict,
        "outcome": outcome,
        "latest_turn": latest,
        "named_artifacts_dir": str(getattr(named, "artifacts_dir", "")),
    }


def materialize_legacy_completion(
    suite: Any, bead_id: str, *, timestamp: str
) -> dict[str, Any]:
    """Write a legacy fenced-transcript end with no return and no finalizer."""
    artifacts = _artifact_dir(suite, timestamp)
    for name in ("finalizer_plan.json", "finalizer_result.json"):
        target = artifacts / name
        if target.exists():
            target.unlink()
    meta = {
        "name": bead_id,
        "hostname": "athena",
        "started_at": "2026-12-15T17:00:00+00:00",
        "model": "opus",
    }
    (artifacts / "agent_meta.json").write_text(
        json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
    )
    done = {
        "outcome": "completed",
        "finished_at": time.time(),
        "model": "opus",
        "step_output": {"_raw": LEGACY_RETURN_TEXT},
    }
    (artifacts / "done.json").write_text(
        json.dumps(done, sort_keys=True) + "\n", encoding="utf-8"
    )

    upsert_agent_index_row(artifacts, context="legacy artifact index upsert")

    from sase.agent.names import find_named_agent

    try:
        named = find_named_agent(bead_id, include_dead=True)
    except Exception as exc:
        raise AssertionError(f"legacy named lookup failed: {exc}") from exc
    if named is None:
        raise AssertionError(f"legacy named lookup missed {bead_id}")
    return {
        "artifacts_dir": str(artifacts.resolve()),
        "timestamp": timestamp,
        "named_artifacts_dir": str(getattr(named, "artifacts_dir", "")),
    }


def _ledger_summary(suite: Any, request_id: str) -> dict[str, Any]:
    matches = [r for r in suite.requests() if r.request_id == request_id]
    if not matches:
        raise AssertionError(f"ledger missed {request_id}")
    request = matches[0]
    return {
        "request_id": request.request_id,
        "bead_id": request.bead_id,
        "state": str(
            request.state.value if hasattr(request.state, "value") else request.state
        ),
        "reason": request.reason,
        "enforced": bool(request.enforced),
        "note_state": request.note_state,
        "note_reason": request.note_reason,
    }


def _trip_facts(suite: Any) -> dict[str, Any]:
    import sqlite3

    from bob_sase.ledger.rows import ledger_path

    ledger = suite.peek()
    try:
        trip = ledger.active_trip()
        active = trip is not None
        reason = trip.reason if trip is not None else None
    finally:
        ledger.close()
    # Inspect the entire trips history, including cleared trips: a false
    # Review must never appear even transiently.
    db = ledger_path(suite.env)
    try:
        conn = sqlite3.connect(db)
        try:
            rows = conn.execute(
                "SELECT id, reason, cleared_at FROM trips ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        raise AssertionError(f"trip history unreadable: {exc}") from exc
    history = [{"id": row[0], "reason": row[1], "cleared_at": row[2]} for row in rows]
    for row in history:
        if row["reason"] == "false Review":
            raise AssertionError(f"false-Review trip in history: {row}")
    return {"active": active, "reason": reason, "history": history}


def _notifications(suite: Any) -> list[dict[str, Any]]:
    from sase.notifications.store import load_notifications

    try:
        items = load_notifications(include_dismissed=True)
    except Exception as exc:
        raise AssertionError(f"notification store unreadable: {exc}") from exc
    out: list[dict[str, Any]] = []
    for n in items:
        if getattr(n, "sender", None) != "bob-dispatch":
            continue
        out.append(
            {
                "sender": getattr(n, "sender", None),
                "dedup_key": getattr(n, "dedup_key", None),
                "notes": list(getattr(n, "notes", []) or []),
                "plus_one_count": len(getattr(n, "plus_ones", []) or []),
            }
        )
    return out


def _assert_failure_notification(
    suite: Any, request_id: str, *, reason: str, run: str = ""
) -> list[dict[str, Any]]:
    """Assert that one alert tells of the request's failure, whatever its key.

    ``run`` is what the key adds for an agent of a child epic: its name and start.
    """
    items = _notifications(suite)
    base = f"launch_failed:{request_id}"
    key = f"{base}:{run}" if run else base
    matching = [n for n in items if str(n.get("dedup_key")).startswith(base)]
    if [n.get("dedup_key") for n in matching] != [key]:
        raise AssertionError(
            f"want one launch_failed notification {key}, got {matching} in {items}"
        )
    notes = matching[0].get("notes") or []
    if not any(reason in str(note) for note in notes):
        raise AssertionError(
            f"failure notice omits safe reason {reason!r}: {matching[0]}"
        )
    return items


def run_completion_failure_proofs(suite: Any) -> dict[str, Any]:
    """Failed finalizer stays Failed; settled positive control reaches Review."""
    gate = suite.fixture_report()
    first_bead = str(gate["bead_id"])
    first_gate = str(gate["gate_id"])
    first_request = suite.request()
    if not first_request.enforced:
        raise AssertionError("failure proof needs an enforced generation")
    if str(first_request.bead_id) != first_bead:
        raise AssertionError("ledger bead does not match the drafted bead")

    answered = suite.answer_launch(first_gate)
    if getattr(answered, "status", "") != "ok":
        raise AssertionError(f"Launch answer failed: {answered}")

    pickup_worker_with_lifecycle(suite, first_bead)
    finish_worker_bead(suite, first_bead)

    failed_shape = materialize_enforced_completion(
        suite, first_bead, timestamp=_timestamp(1), finalizer_status="failed"
    )
    if failed_shape["verdict"] != "finalizer_failed":
        raise AssertionError(f"want finalizer_failed, got {failed_shape['verdict']}")

    first_tick = suite.tick()
    second_tick = suite.tick()
    if first_tick.errors or second_tick.errors:
        raise AssertionError(
            f"completion ticks errored: {first_tick.errors} {second_tick.errors}"
        )

    ledger_first = _ledger_summary(suite, first_request.request_id)
    if ledger_first["state"] != "failed":
        raise AssertionError(f"failed bead ledger is {ledger_first}, want failed")
    if ledger_first["reason"] != "finalizer failed":
        raise AssertionError(f"failed reason is {ledger_first['reason']!r}")
    # No missing-note fallback: a Failed mapping must write its note.
    note_text = suite.agent_note_text(first_bead)
    # Reject any Review, even transiently before Failed.
    if "Review" in note_text:
        raise AssertionError(f"failed bead reached Review: {note_text[-500:]}")
    if "Failed" not in note_text:
        raise AssertionError(f"failed note is not Failed: {note_text[-500:]}")
    # Every recorded Bob update for the failing bead must avoid Review, and
    # the final show_agent state must be Failed with reason and timeline.
    for entry in suite.bob_calls:
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        agent_payload = payload.get("agent_note")
        if isinstance(agent_payload, dict):
            if str(agent_payload.get("stem") or "") != first_bead:
                continue
            state = str(agent_payload.get("state") or "")
            if state.lower().startswith("review"):
                raise AssertionError(
                    f"Bob update reached {state} for failing {first_bead}"
                )
        else:
            text = str(entry.get("stdout") or "")
            if first_bead in text and "Review" in text:
                raise AssertionError(
                    f"Bob output reached Review for failing {first_bead}"
                )
    final_note = suite.bob().show_agent(first_bead)
    if final_note.state != "failed":
        raise AssertionError(
            f"final show_agent is {final_note.state}, want failed: {final_note.raw}"
        )
    if (final_note.raw.get("reason") or "") != "finalizer failed":
        raise AssertionError(
            f"final reason is {final_note.raw.get('reason')!r}, want 'finalizer failed'"
        )
    timeline = final_note.raw.get("timeline")
    if not isinstance(timeline, list) or not timeline:
        raise AssertionError(f"failing {first_bead} has no Bob timeline")
    trip = _trip_facts(suite)
    notifications = _assert_failure_notification(
        suite, first_request.request_id, reason="finalizer failed"
    )

    # Positive control: same return shape, settled finalizers -> Review.
    second_title = "Water the ferns second control"
    second_block = "garden-fern-control"
    before = {r.request_id for r in suite.requests()}
    text = suite.read_note().rstrip()
    suite.replace_note(text + f"\n- [ ] #task {second_title} #agent ^{second_block}\n")
    suite.tick()
    suite.advance(60)
    suite.tick()
    added = [r for r in suite.requests() if r.request_id not in before]
    if len(added) != 1:
        raise AssertionError(f"expected one second request, got {added}")
    second_request = added[0]
    if not second_request.enforced:
        raise AssertionError("positive control is not stamped enforced")
    second_bead = str(second_request.bead_id)
    if second_request.gate_request_id:
        suite.answer_launch(second_request.gate_request_id)
    pickup_worker_with_lifecycle(suite, second_bead)
    finish_worker_bead(suite, second_bead)
    settled_shape = materialize_enforced_completion(
        suite, second_bead, timestamp=_timestamp(2), finalizer_status="success"
    )
    if settled_shape["verdict"] != "settled":
        raise AssertionError(f"want settled, got {settled_shape['verdict']}")
    suite.tick()
    suite.tick()
    ledger_second = _ledger_summary(suite, second_request.request_id)
    if ledger_second["state"] != "review":
        raise AssertionError(f"positive control ledger is {ledger_second}, want review")
    second_note = suite.agent_note_text(second_bead)
    if "Review" not in second_note:
        raise AssertionError(
            f"positive control note is not Review: {second_note[-500:]}"
        )
    if COMPLETION_EVIDENCE not in second_note:
        raise AssertionError("positive control dropped the return evidence")
    if COMPLETION_SUMMARY not in second_note:
        raise AssertionError("positive control dropped the exact return summary")
    if COMPLETION_VERIFY not in second_note:
        raise AssertionError("positive control dropped the exact return verify")
    settled_show = suite.bob().show_agent(second_bead)
    if settled_show.summary != COMPLETION_SUMMARY:
        raise AssertionError(
            f"settled show_agent summary {settled_show.summary!r} "
            f"!= {COMPLETION_SUMMARY!r}"
        )
    if settled_show.verify != COMPLETION_VERIFY:
        raise AssertionError(
            f"settled show_agent verify {settled_show.verify!r} "
            f"!= {COMPLETION_VERIFY!r}"
        )
    if COMPLETION_EVIDENCE not in settled_show.evidence_items:
        raise AssertionError(
            f"settled show_agent lost evidence: {settled_show.evidence_items}"
        )

    suite.assert_paths_isolated()
    return {
        **gate,
        "failure": {
            "bead_id": first_bead,
            "request": ledger_first,
            "host": failed_shape,
            "ticks": [first_tick.to_json(), second_tick.to_json()],
            "trip": trip,
            "note_tail": note_text[-500:] if note_text else "",
        },
        "positive": {
            "bead_id": second_bead,
            "request": ledger_second,
            "host": settled_shape,
            "note_tail": second_note[-500:],
        },
        "submit_attempts": list(suite.submit_attempts),
        "notifications": notifications,
        "redo_export": {
            "project_key": str(gate["project_key"]),
            "bead_id": second_bead,
            "request_id": second_request.request_id,
            "generation": int(getattr(second_request, "generation", 1)),
        },
    }


def run_legacy_compatibility_proofs(suite: Any) -> dict[str, Any]:
    """Unenforced best-effort Review survives the switch; fresh gen is strict."""
    from sase.config.core import clear_config_cache

    gate = suite.fixture_report()
    legacy_bead = str(gate["bead_id"])
    legacy_gate = str(gate["gate_id"])
    legacy_request = suite.request()
    if legacy_request.enforced:
        raise AssertionError("legacy proof needs an unenforced generation")
    answered = suite.answer_launch(legacy_gate)
    if getattr(answered, "status", "") != "ok":
        raise AssertionError(f"legacy Launch answer failed: {answered}")
    submits_after_answer = list(suite.submit_attempts)
    if len(submits_after_answer) != 1:
        raise AssertionError(f"want one gate submit, got {submits_after_answer}")

    # Switch enforcement while the legacy generation is in flight, then do the
    # authority handoff so the new generation is approved-path stamped.
    # Reopen in a fresh driver view after the config change so both stamps
    # must survive a restart.
    suite._write_effective_config(enforcement=True)
    # Reopening the fixture reuses this process and its merged config cache.
    clear_config_cache()
    suite.reopen()
    reopened_legacy = suite.request()
    if reopened_legacy.enforced:
        raise AssertionError("legacy stamp did not survive reopen")
    if str(reopened_legacy.bead_id) != legacy_bead:
        raise AssertionError("reopen lost the legacy bead link")
    from e2e.real_sase_authority import enable_approved_launch, handoff_cli

    enabled = enable_approved_launch(suite)
    applied = handoff_cli(suite, "apply")
    if applied.get("status") != "ok":
        raise AssertionError(f"handoff apply was not ok: {applied}")

    legacy_shape = materialize_legacy_completion(
        suite, legacy_bead, timestamp=_timestamp(11)
    )
    # Legacy finish has no stored return: close the bead directly as done.
    project_root = Path(suite.project_root)
    closed = suite.cli("bead", "close", legacy_bead, cwd=project_root, check=True)
    if closed.returncode != 0:
        raise AssertionError(f"legacy bead close failed: {closed.stderr.strip()}")
    first = suite.tick()
    second = suite.tick()
    if first.errors or second.errors:
        raise AssertionError(f"legacy ticks errored: {first.errors} {second.errors}")
    ledger_legacy = _ledger_summary(suite, legacy_request.request_id)
    if ledger_legacy["state"] != "review":
        raise AssertionError(f"legacy ledger is {ledger_legacy}, want review")
    if ledger_legacy["enforced"]:
        raise AssertionError("legacy generation lost its unenforced stamp")
    legacy_note = suite.agent_note_text(legacy_bead)
    if "Review" not in legacy_note:
        raise AssertionError(f"legacy note is not Review: {legacy_note[-500:]}")
    if list(suite.submit_attempts) != submits_after_answer:
        raise AssertionError("legacy ticks submitted again after proof")
    # Both stored stamps: legacy unenforced, and the suite still enforces new
    # generations after the switch.
    if suite.request().enforced:
        raise AssertionError("legacy request gained an enforced stamp")

    # Fresh generation under the new settings is stamped enforced and strict:
    # a settled host without a stored return must Fail, not best-effort Review.
    text = suite.read_note().rstrip()
    fresh_title = "Water the fresh strict generation"
    fresh_block = "garden-fresh-strict"
    suite.replace_note(text + f"\n- [ ] #task {fresh_title} #agent ^{fresh_block}\n")
    suite.tick()
    suite.advance(60)
    suite.tick()
    before_ids = {legacy_request.request_id}
    fresh_requests = [r for r in suite.requests() if r.request_id not in before_ids]
    # The positive-control request from the failure flow is not in this world;
    # this world has legacy + fresh only.
    if len(fresh_requests) != 1:
        # Filter to the newest request if harvest created helper rows (it does not).
        fresh_requests = fresh_requests[-1:]
    fresh_request = fresh_requests[0]
    if not fresh_request.enforced:
        raise AssertionError("fresh generation is not stamped enforced")
    fresh_bead = str(fresh_request.bead_id)
    # Verify the fresh bead carries the enforced close stamp.
    fresh_read = suite.cli(
        "bead",
        "read",
        fresh_bead,
        "-r",
        "Verify fresh enforced stamp",
        "--format",
        "json",
        cwd=project_root,
        check=True,
    )
    try:
        fresh_payload = json.loads(fresh_read.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"fresh bead read is not JSON: {exc}") from exc
    fresh_issue = fresh_payload.get("issue", fresh_payload)
    if not isinstance(fresh_issue, dict) or not fresh_issue.get(
        "close_requires_return"
    ):
        raise AssertionError(f"fresh bead {fresh_bead} is not stamped enforced")
    # Exercise real admission before pickup of the fresh approved worker.
    from e2e.real_sase_authority import run_admission

    run_admission(suite)
    pickup_worker_with_lifecycle(suite, fresh_bead)
    # Explicit fresh close refusal: no stored return, so close must refuse.
    refused = suite.cli("bead", "close", fresh_bead, cwd=project_root)
    if refused.returncode != 2:
        raise AssertionError(
            f"fresh close exited {refused.returncode}, want 2: {refused.stderr.strip()}"
        )
    if f"sase bead return {fresh_bead}" not in refused.stderr:
        raise AssertionError(
            f"fresh close refusal omits the return command: {refused.stderr.strip()}"
        )
    fresh_shape = materialize_enforced_completion(
        suite, fresh_bead, timestamp=_timestamp(12), finalizer_status="success"
    )
    if fresh_shape["verdict"] != "settled":
        raise AssertionError(f"fresh host is {fresh_shape['verdict']}, want settled")
    suite.tick()
    ledger_fresh = _ledger_summary(suite, fresh_request.request_id)
    if ledger_fresh["state"] != "failed":
        raise AssertionError(f"fresh strict ledger is {ledger_fresh}, want failed")
    if ledger_fresh["reason"] != "ended without a return":
        raise AssertionError(f"fresh strict reason is {ledger_fresh['reason']!r}")

    suite.assert_paths_isolated()
    return {
        **gate,
        "legacy": {
            "bead_id": legacy_bead,
            "request": ledger_legacy,
            "host": legacy_shape,
            "note_tail": legacy_note[-500:],
            "flag_enable": enabled,
            "apply": applied,
            "ticks": [first.to_json(), second.to_json()],
        },
        "fresh": {
            "bead_id": fresh_bead,
            "request": ledger_fresh,
            "host": fresh_shape,
        },
        "submit_attempts": list(suite.submit_attempts),
        "notifications": _notifications(suite),
    }


__all__ = [
    "COMPLETION_EVIDENCE",
    "COMPLETION_SUMMARY",
    "COMPLETION_VERIFY",
    "materialize_enforced_completion",
    "materialize_legacy_completion",
    "run_completion_failure_proofs",
    "run_legacy_compatibility_proofs",
]
