"""Reusable handoff and admission helpers for the source-SASE e2e fixture.

The isolated driver imports this module after it has pinned the sandbox
environment. Parent pytest processes must not import it: it loads SASE.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from bob_sase.handoff import dispatch_handoff
from bob_sase.launch_gate import APPROVED_REFUSED_DETAIL, LAUNCH, gate_command
from bob_sase.ledger import Ledger, LedgerState
from bob_sase.sase_api import ADMISSION_VIA, BRIDGE_BY, SaseAdmission
from e2e.harness import SETTLE
from e2e.real_sase_harness import RealSaseWorld

S = LedgerState
INTERRUPT_EXIT = 99
NEW_YORK = ZoneInfo("America/New_York")
SECOND_TITLE = "Water the succulents"
SECOND_BLOCK = "garden-succulents"
THIRD_TITLE = "Water the cacti"
THIRD_BLOCK = "garden-cacti"


class _AdmissionLog:
    """Collect admission diagnostics for the driver report."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def warning(self, message: str) -> None:
        self.messages.append(message)

    def info(self, message: str) -> None:
        self.messages.append(message)


class _AdmissionRuntime:
    name = "approved_launch_admission"

    def __init__(self) -> None:
        self.log = _AdmissionLog()


def interrupt_path(world: RealSaseWorld) -> Path:
    return world.root / "interrupt.json"


def json_line(text: str) -> dict[str, Any]:
    """Parse the one JSON object a counts-only command prints."""
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) != 1:
        raise AssertionError(f"expected one JSON line, got {text!r}")
    payload = json.loads(lines[0])
    if not isinstance(payload, dict):
        raise AssertionError(f"expected a JSON object, got {payload!r}")
    return payload


def json_payload(text: str) -> dict[str, Any]:
    """Parse JSON that may be pretty-printed."""
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise AssertionError(f"expected a JSON object, got {payload!r}")
    return payload


def handoff_cli(world: RealSaseWorld, action: str) -> dict[str, Any]:
    """Run the mounted ``sase bob dispatch handoff`` command."""
    flag = {"check": "--check", "apply": "--apply", "revert": "--revert"}[action]
    result = world.cli("bob", "dispatch", "handoff", flag)
    payload = json_line(result.stdout)
    payload["_exit"] = result.returncode
    payload["_stderr"] = result.stderr
    return payload


def pause_cli(world: RealSaseWorld) -> dict[str, Any]:
    result = world.cli("bob", "dispatch", "pause", "-f", "json")
    return {
        "exit": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "payload": json.loads(result.stdout) if result.stdout.strip() else None,
    }


def flag_cli(world: RealSaseWorld, command: str) -> dict[str, Any]:
    result = world.cli("flag", command, "approved_launch", "--json")
    payload = json_payload(result.stdout) if result.returncode == 0 else {}
    return {
        "exit": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "payload": payload,
    }


def approved_launch_cli(world: RealSaseWorld, *args: str) -> dict[str, Any]:
    result = world.cli("bead", "approved-launch", *args)
    payload: object | None = None
    if result.stdout.strip():
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            payload = None
    return {
        "exit": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "payload": payload,
    }


def prove_machine_and_scheduler(world: RealSaseWorld) -> dict[str, Any]:
    """Require machine identity and a stopped scheduler inside the sandbox."""
    from sase.axe.process import is_axe_running
    from sase.axe.state import axe_state_dir
    from sase.core.paths import machine_name_path, sase_home

    home = sase_home().resolve()
    root = world.root.resolve()
    if not home.is_relative_to(root):
        raise AssertionError(f"SASE_HOME escaped the sandbox: {home}")
    name_path = machine_name_path().resolve()
    if not name_path.is_relative_to(home):
        raise AssertionError(f"machine_name escaped SASE_HOME: {name_path}")
    if name_path.read_text(encoding="utf-8").strip() != "athena":
        raise AssertionError("fixture machine_name is not athena")
    axe_dir = axe_state_dir().resolve()
    if not axe_dir.is_relative_to(home):
        raise AssertionError(f"axe state escaped SASE_HOME: {axe_dir}")
    running = is_axe_running()
    if running:
        raise AssertionError("fixture scheduler discovery found a running axe")
    return {
        "sase_home": str(home),
        "machine_name": "athena",
        "machine_name_path": str(name_path),
        "axe_state_dir": str(axe_dir),
        "scheduler_running": running,
    }


def _reload_approved_launch_flag(enabled: bool) -> None:
    from sase.feature_flags.snapshot import sync_saved_feature_flag

    sync_saved_feature_flag("approved_launch", enabled)


def enable_approved_launch(world: RealSaseWorld) -> dict[str, Any]:
    """Enable the flag only after machine and scheduler facts resolve locally."""
    proof = prove_machine_and_scheduler(world)
    result = flag_cli(world, "enable")
    if result["exit"] != 0:
        raise AssertionError(
            "sase flag enable approved_launch failed: "
            f"{result['stderr'] or result['stdout']}"
        )
    restart = result["payload"].get("restart") if result["payload"] else None
    if not isinstance(restart, Mapping):
        raise AssertionError(f"flag enable omitted restart info: {result['payload']}")
    if restart.get("status") not in {"skipped_not_running", "ok"}:
        raise AssertionError(f"unexpected scheduler restart: {restart}")
    _reload_approved_launch_flag(True)
    return {"proof": proof, "flag": result, "scheduler_status": restart.get("status")}


def disable_approved_launch(world: RealSaseWorld) -> dict[str, Any]:
    result = flag_cli(world, "disable")
    if result["exit"] != 0:
        raise AssertionError(
            "sase flag disable approved_launch failed: "
            f"{result['stderr'] or result['stdout']}"
        )
    _reload_approved_launch_flag(False)
    return result


def request_summary(request: Any) -> dict[str, Any]:
    return {
        "request_id": request.request_id,
        "bead_id": request.bead_id,
        "generation": request.generation,
        "state": str(request.state),
        "grant_state": request.grant_state,
        "project": request.destination.key,
        "gate_request_id": request.gate_request_id,
        "launch_proc_id": request.launch_proc_id,
        "launch_submitted_at": (
            None
            if request.launch_submitted_at is None
            else request.launch_submitted_at.isoformat()
        ),
        "grant_backed": request.grant_backed,
    }


def requests_report(world: RealSaseWorld) -> list[dict[str, Any]]:
    return [request_summary(request) for request in world.requests()]


def journal_status() -> dict[str, Any]:
    return SaseAdmission().status()


def new_york_day() -> str:
    return datetime.now(UTC).astimezone(NEW_YORK).strftime("%Y-%m-%d")


def daily_count(snapshot: Mapping[str, Any], day: str | None = None) -> int:
    wanted = day or new_york_day()
    for row in snapshot.get("daily_counts", []):
        if isinstance(row, Mapping) and row.get("day") == wanted:
            try:
                return int(row.get("count", 0))
            except (TypeError, ValueError):
                return 0
    return 0


def inventory_stores(world: RealSaseWorld) -> list[tuple[str, Path]]:
    return [(world.project.key, world.beads_dir)]


def run_admission(world: RealSaseWorld) -> dict[str, Any]:
    """Run real TaskTriage admission against the fixture inventory."""
    from sase.scripts._bead_task_triage_admission import run_approved_launch_admission

    runtime = _AdmissionRuntime()
    counters = run_approved_launch_admission(
        runtime, inventory_stores=inventory_stores(world)
    )
    return {
        "counters": dict(counters),
        "log": list(runtime.log.messages),
        "status": journal_status(),
        "submits": list(world.submit_attempts),
    }


def set_bead_in_progress(world: RealSaseWorld, bead_id: str) -> None:
    """Mark a gate-launched fixture bead in_progress so admission skips it."""
    from sase.bead.cli_common import bead_store_mutation

    with bead_store_mutation(
        cwd=world.project_root,
        no_push=True,
        mutation_origin="machine",
        operation_context=world._operation_context,
    ) as mutation:
        mutation.project.update(bead_id, status="in_progress")
        mutation.commit(f"chore(beads): e2e worker proof {bead_id}")


def prove_launched(world: RealSaseWorld, bead_id: str) -> dict[str, Any]:
    """Record observed launch proof through the mounted resolve verb."""
    result = approved_launch_cli(world, "resolve", bead_id, "--launched", "--json")
    if result["exit"] != 0:
        raise AssertionError(
            f"approved-launch resolve --launched failed: "
            f"{result['stderr'] or result['stdout']}"
        )
    return result


def add_tagged_task(world: RealSaseWorld, title: str, block: str) -> None:
    """Append a new tagged task without rewriting the claimed first line."""
    text = world.read_note().rstrip()
    extra = f"- [ ] #task {title} #agent ^{block}"
    world.replace_note(text + "\n" + extra + "\n")


def settle_new_tag(world: RealSaseWorld) -> Any:
    first = world.tick()
    world.advance(SETTLE)
    second = world.tick()
    return first, second


def reach_pending_gate(world: RealSaseWorld) -> Any:
    baseline = world.tick()
    if baseline.errors:
        raise AssertionError(f"real baseline failed: {baseline.errors}")
    result = world.observe_and_settle()
    if result.errors:
        raise AssertionError(f"real tagged dispatch did not settle: {result.errors}")
    request = world.request()
    if request.state is not S.GATED or not request.gate_request_id:
        raise AssertionError(f"expected a pending gate, got {request_summary(request)}")
    return request


def replay_gate_command(option: str, gate_id: str) -> dict[str, Any]:
    """Replay the gate option command in-process (the script's body)."""
    import io
    from contextlib import redirect_stdout

    buffer = io.StringIO()
    with redirect_stdout(buffer):
        exit_code = gate_command(option, gate_id)
    return {
        "exit": exit_code,
        "payload": json_line(buffer.getvalue()),
    }


def _write_interrupt(world: RealSaseWorld, when: str, authority: str) -> None:
    interrupt_path(world).write_text(
        json.dumps(
            {"when": when, "observed": True, "authority_before": authority},
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def interrupt_apply(world: RealSaseWorld, when: str) -> None:
    """Crash ``_apply_result`` just before or after the authority write."""
    real = Ledger._set_launch_authority
    fired = {"done": False}

    def wrapper(self: Ledger, value: str) -> None:
        if fired["done"] or value != "approved":
            return real(self, value)
        authority = self.launch_authority()
        if when == "before":
            fired["done"] = True
            _write_interrupt(world, when, authority)
            raise SystemExit(INTERRUPT_EXIT)
        real(self, value)
        fired["done"] = True
        _write_interrupt(world, when, authority)
        raise SystemExit(INTERRUPT_EXIT)

    world.monkeypatch.setattr(Ledger, "_set_launch_authority", wrapper)
    dispatch_handoff("apply", env=world.env)


def lost_ack_admission(world: RealSaseWorld) -> dict[str, Any]:
    """Record an approved submit, then lose the journal acknowledgement."""
    import sase.scripts._bead_task_triage_admission as admission

    real = admission._mark_submitted

    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("lost acknowledgement")

    admission._mark_submitted = fail  # type: ignore[method-assign]
    try:
        return run_admission(world)
    finally:
        admission._mark_submitted = real  # type: ignore[method-assign]


def _owned_grants(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in snapshot.get("grants", []):
        if not isinstance(row, Mapping):
            continue
        if row.get("via") == ADMISSION_VIA and row.get("by") == BRIDGE_BY:
            rows.append(dict(row))
    return rows


def _pending_gates(world: RealSaseWorld) -> list[str]:
    """Ledger-gated launch IDs; an answered SASE file is not a new gate."""
    return sorted(
        {
            request.gate_request_id
            for request in world.requests()
            if request.state is S.GATED and request.gate_request_id
        }
    )


def _require_ok(payload: Mapping[str, Any], *, action: str) -> None:
    if payload.get("_exit") not in (0, None):
        raise AssertionError(f"handoff {action} exited {payload.get('_exit')}")
    if payload.get("status") != "ok":
        raise AssertionError(f"handoff {action} was not ok: {payload}")


def _assert_ordered_submits(world: RealSaseWorld, expected_beads: list[str]) -> None:
    attempts = list(world.submit_attempts)
    actual = [(row.get("project"), row.get("bead_id")) for row in attempts]
    want = [(world.project.key, bead_id) for bead_id in expected_beads]
    if actual != want:
        raise AssertionError(f"ordered submits {actual} != {want}")
    # Map each bead back to its request ID to prove one launch per request.
    by_bead = {r.bead_id: r.request_id for r in world.requests() if r.bead_id}
    for row in attempts:
        bead_id = str(row.get("bead_id"))
        if bead_id not in by_bead:
            raise AssertionError(f"submit {row} has no owning request")


def scenario_answer_apply(world: RealSaseWorld) -> dict[str, Any]:
    request = reach_pending_gate(world)
    check_pending = handoff_cli(world, "check")
    if check_pending.get("_exit") != 0:
        raise AssertionError(f"check exit {check_pending}")
    apply_pending = handoff_cli(world, "apply")
    if apply_pending.get("_exit") != 0:
        raise AssertionError(f"apply exit {apply_pending}")
    if apply_pending.get("status") != "busy":
        raise AssertionError(f"pending apply was not busy: {apply_pending}")
    if apply_pending.get("authority") != "gate":
        raise AssertionError("pending apply mutated authority")
    if apply_pending.get("pending_gates") != 1:
        raise AssertionError(f"drain omitted the gate: {apply_pending}")
    ledger = world.peek()
    try:
        if ledger.launch_authority() != "gate":
            raise AssertionError("ledger authority moved before drain")
    finally:
        ledger.close()

    outcome = world.answer_launch(request.gate_request_id)
    if outcome.status != "ok":
        raise AssertionError(f"Launch answer failed: {outcome.to_json()}")
    submits_after_answer = list(world.submit_attempts)
    if len(submits_after_answer) != 1:
        raise AssertionError(f"expected one gate submit, got {submits_after_answer}")
    _assert_ordered_submits(world, [str(request.bead_id)])
    check_drained = handoff_cli(world, "check")
    if check_drained.get("_exit") != 0:
        raise AssertionError(f"drained check exit {check_drained}")
    if check_drained.get("pending_gates") != 0 or check_drained.get("unsubmitted") != 0:
        raise AssertionError(f"drain did not clear: {check_drained}")

    enabled = enable_approved_launch(world)
    check_ready = handoff_cli(world, "check")
    if check_ready.get("_exit") != 0:
        raise AssertionError(f"ready check exit {check_ready}")
    if check_ready.get("status") != "ok":
        raise AssertionError(f"ready check was not ok: {check_ready}")
    applied = handoff_cli(world, "apply")
    _require_ok(applied, action="apply")
    if applied.get("_exit") != 0:
        raise AssertionError(f"apply exit {applied}")
    if applied.get("authority") != "approved":
        raise AssertionError(f"apply did not switch: {applied}")
    repeated = handoff_cli(world, "apply")
    _require_ok(repeated, action="apply")
    if repeated.get("authority") != "approved":
        raise AssertionError(f"replayed apply lost authority: {repeated}")
    # Repeated apply and the later refused stale gate must not add submits.
    _assert_ordered_submits(world, [str(request.bead_id)])
    return {
        "gate_id": request.gate_request_id,
        "first_request": request_summary(world.request()),
        "check_pending": check_pending,
        "apply_pending": apply_pending,
        "answer": outcome.to_json(),
        "submits_after_answer": submits_after_answer,
        "check_drained": check_drained,
        "flag_enable": enabled,
        "check_ready": check_ready,
        "apply": applied,
        "apply_again": repeated,
        "authority": "approved",
        "submit_attempts": list(world.submit_attempts),
        "requests": requests_report(world),
    }


def scenario_reopen_approved(world: RealSaseWorld) -> dict[str, Any]:
    ledger = world.peek()
    try:
        authority = ledger.launch_authority()
    finally:
        ledger.close()
    if authority != "approved":
        raise AssertionError(f"reopened authority was {authority!r}")
    requests = world.requests()
    if len(requests) != 1 or not requests[0].gate_request_id:
        raise AssertionError(f"expected the gate-launched request, got {requests}")
    before = list(world.submit_attempts)
    replay = replay_gate_command(LAUNCH, requests[0].gate_request_id)
    if replay["exit"] != 0:
        raise AssertionError(f"gate command exit {replay['exit']}")
    if replay["payload"].get("status") != "refused":
        raise AssertionError(f"approved gate replay was not refused: {replay}")
    if replay["payload"].get("detail") != APPROVED_REFUSED_DETAIL:
        raise AssertionError(f"unexpected refuse detail: {replay}")
    after = list(world.submit_attempts)
    if after != before:
        raise AssertionError(f"refused gate command submitted: {after}")
    check = handoff_cli(world, "check")
    return {
        "authority": authority,
        "gate_replay": replay,
        "check": check,
        "submit_attempts": after,
        "requests": requests_report(world),
    }


def grant_next_request(world: RealSaseWorld, title: str, block: str) -> Any:
    before = {request.request_id for request in world.requests()}
    add_tagged_task(world, title, block)
    settle_new_tag(world)
    added = [
        request for request in world.requests() if request.request_id not in before
    ]
    if len(added) != 1:
        raise AssertionError(f"expected one new request, got {added}")
    request = added[0]
    if request.grant_state not in {"granted", "admitted"}:
        world.tick()
        refreshed = [
            row for row in world.requests() if row.request_id == request.request_id
        ]
        if refreshed:
            request = refreshed[0]
    if request.grant_state not in {"granted", "admitted"}:
        raise AssertionError(
            f"approved tick did not grant: {request_summary(request)} "
            f"ticks={[tick.to_json() for tick in world.ticks[-3:]]}"
        )
    if request.gate_request_id:
        raise AssertionError(f"approved path staged a gate: {request_summary(request)}")
    return request


def scenario_grant_admission(world: RealSaseWorld) -> dict[str, Any]:
    first = reach_pending_gate(world)
    outcome = world.answer_launch(first.gate_request_id)
    if outcome.status != "ok":
        raise AssertionError(f"Launch answer failed: {outcome.to_json()}")
    _assert_ordered_submits(world, [str(first.bead_id)])
    enable_approved_launch(world)
    applied = handoff_cli(world, "apply")
    _require_ok(applied, action="apply")
    if applied.get("_exit") != 0:
        raise AssertionError(f"apply exit {applied}")
    first_bead = first.bead_id
    if not first_bead:
        raise AssertionError("gate-launched request has no bead")
    set_bead_in_progress(world, first_bead)
    # Real grant replay for the gate-launched request: exact retry must not
    # collide, and status alone never proves it.
    first_grant = SaseAdmission().grant(
        project=first.destination.key,
        bead_id=str(first_bead),
        request_id=first.request_id,
        generation=int(first.generation),
    )
    first_replay = SaseAdmission().grant(
        project=first.destination.key,
        bead_id=str(first_bead),
        request_id=first.request_id,
        generation=int(first.generation),
    )
    if not first_grant or not first_replay:
        raise AssertionError(f"first grant replay failed: {first_grant}")
    if first_grant.get("request_id") != first.request_id:
        raise AssertionError(f"first grant mismatch: {first_grant}")

    second = grant_next_request(world, SECOND_TITLE, SECOND_BLOCK)
    if _pending_gates(world):
        raise AssertionError(f"approved path created gates: {_pending_gates(world)}")
    status_cli = approved_launch_cli(world, "status", "--json")
    dry_run = approved_launch_cli(world, "dry-run", "--json")
    if status_cli["exit"] != 0 or not isinstance(status_cli["payload"], dict):
        raise AssertionError(f"status --json failed: {status_cli}")
    if dry_run["exit"] != 0:
        raise AssertionError(f"dry-run failed: {dry_run}")
    # Nonempty matching dry-run decision for the second request.
    dry_payload = dry_run["payload"]
    decisions = (
        dry_payload
        if isinstance(dry_payload, list)
        else (dry_payload.get("decisions") if isinstance(dry_payload, dict) else None)
    )
    if not isinstance(decisions, list) or not decisions:
        # Fall back to raw stdout JSON when the CLI wraps the list.
        import json as _json

        try:
            raw = _json.loads(dry_run["stdout"])
        except Exception:
            raw = None
        decisions = (
            raw
            if isinstance(raw, list)
            else (raw.get("decisions") if isinstance(raw, dict) else decisions)
        )
    if not isinstance(decisions, list) or not decisions:
        raise AssertionError(f"dry-run has no decisions: {dry_payload}")
    if not any(
        isinstance(row, dict) and row.get("request_id") == second.request_id
        for row in decisions
    ):
        raise AssertionError(
            f"dry-run omits second request {second.request_id}: {decisions}"
        )
    snapshot = journal_status()
    cli_snapshot = status_cli["payload"]
    day = new_york_day()
    if daily_count(cli_snapshot, day) != daily_count(snapshot, day):
        raise AssertionError(
            "CLI daily_counts drifted from journal status: "
            f"{cli_snapshot} vs {snapshot}"
        )
    grants = _owned_grants(snapshot)
    matching = [
        row
        for row in grants
        if row.get("request_id") == second.request_id
        and row.get("bead_id") == second.bead_id
        and row.get("project") == second.destination.key
        and int(row.get("generation", 0)) == second.generation
    ]
    if len(matching) != 1:
        raise AssertionError(f"expected one owned bob-tag grant, got {grants}")
    reports = snapshot.get("source_reports") or []
    if not reports:
        raise AssertionError(f"missing source report: {snapshot}")

    before_admit = list(world.submit_attempts)
    admitted = run_admission(world)
    after_admit = list(world.submit_attempts)
    new_submits = after_admit[len(before_admit) :]
    if [row["bead_id"] for row in new_submits] != [second.bead_id]:
        raise AssertionError(
            f"admission submits were {new_submits}, expected only {second.bead_id}"
        )
    # Persisted proc acknowledgement and submitted reservation for the second.
    proc_ack = new_submits[0].get("proc_id")
    if not proc_ack:
        raise AssertionError(f"second submit lacks proc ack: {new_submits[0]}")
    submitted_res = SaseAdmission().reservation(
        second.destination.key, second.request_id
    )
    if submitted_res is None or submitted_res.get("state") not in {
        "submitted",
        "reserved",
        "launched",
    }:
        raise AssertionError(f"second reservation not submitted: {submitted_res}")
    # Admission-time New York daily count must be nonzero and agree.
    post_snapshot = journal_status()
    post_cli = approved_launch_cli(world, "status", "--json")
    if post_cli["exit"] != 0 or not isinstance(post_cli["payload"], dict):
        raise AssertionError(f"post-admit status failed: {post_cli}")
    if daily_count(post_cli["payload"], day) != daily_count(post_snapshot, day):
        raise AssertionError("post-admit daily_counts drifted")
    if daily_count(post_snapshot, day) <= 0:
        raise AssertionError(f"post-admit daily count is empty: {post_snapshot}")

    # Worker proof for the second, then real bridge + TaskTriage passes again.
    set_bead_in_progress(world, str(second.bead_id))
    replay_ticks = [world.tick().to_json(), world.tick().to_json()]
    replay_admit = run_admission(world)
    final_submits = list(world.submit_attempts)
    by_bead: dict[str, int] = {}
    for attempt in final_submits:
        bead_id = str(attempt["bead_id"])
        by_bead[bead_id] = by_bead.get(bead_id, 0) + 1
    if by_bead.get(str(first_bead), 0) != 1:
        raise AssertionError(f"gate-launched bead was submitted twice: {final_submits}")
    if by_bead.get(str(second.bead_id), 0) != 1:
        raise AssertionError(f"granted bead was not submitted once: {final_submits}")
    _assert_ordered_submits(world, [str(first_bead), str(second.bead_id)])

    reservation = SaseAdmission().reservation(second.destination.key, second.request_id)
    return {
        "apply": applied,
        "first_request": request_summary(world.requests()[0]),
        "second_request": request_summary(second),
        "owned_grants": grants,
        "pending_gates": _pending_gates(world),
        "status": cli_snapshot,
        "dry_run": dry_run["payload"] if dry_run["payload"] is not None else dry_run,
        "daily_day": day,
        "daily_count": daily_count(snapshot, day),
        "admission": admitted,
        "replay_ticks": replay_ticks,
        "replay_admission": replay_admit,
        "reservation_after_admit": submitted_res,
        "reservation": reservation,
        "submit_attempts": final_submits,
        "submits_by_bead": by_bead,
        "requests": requests_report(world),
    }


def scenario_interrupt_before(world: RealSaseWorld) -> dict[str, Any]:
    request = reach_pending_gate(world)
    world.answer_launch(request.gate_request_id)
    enable_approved_launch(world)
    interrupt_apply(world, "before")
    raise AssertionError("apply interrupt before the write did not stop the process")


def scenario_interrupt_after(world: RealSaseWorld) -> dict[str, Any]:
    request = reach_pending_gate(world)
    world.answer_launch(request.gate_request_id)
    enable_approved_launch(world)
    interrupt_apply(world, "after")
    raise AssertionError("apply interrupt after the write did not stop the process")


def _continue_after_interrupt(world: RealSaseWorld, expected: str) -> dict[str, Any]:
    ledger = world.peek()
    try:
        authority = ledger.launch_authority()
    finally:
        ledger.close()
    if authority != expected:
        raise AssertionError(f"surviving authority was {authority!r}, not {expected!r}")
    applied = handoff_cli(world, "apply")
    _require_ok(applied, action="apply")
    if applied.get("authority") != "approved":
        raise AssertionError(f"retry apply failed: {applied}")
    _reload_approved_launch_flag(True)
    # Pin the first request before the second exists: after admission the
    # first may be consumed, so requests()[0] no longer names it.
    first_bead = str(world.requests()[0].bead_id or "")
    second = grant_next_request(world, SECOND_TITLE, SECOND_BLOCK)
    admitted = run_admission(world)
    by_bead: dict[str, int] = {}
    for attempt in world.submit_attempts:
        bead_id = str(attempt["bead_id"])
        by_bead[bead_id] = by_bead.get(bead_id, 0) + 1
    # Exact ordered attempts by project and bead mapped to request IDs.
    _assert_ordered_submits(world, [first_bead, str(second.bead_id)])
    return {
        "surviving_authority": authority,
        "apply": applied,
        "second_request": request_summary(second),
        "admission": admitted,
        "submit_attempts": list(world.submit_attempts),
        "submits_by_bead": by_bead,
        "interrupt": json.loads(interrupt_path(world).read_text(encoding="utf-8")),
        "requests": requests_report(world),
    }


def scenario_interrupt_before_continue(world: RealSaseWorld) -> dict[str, Any]:
    return _continue_after_interrupt(world, "gate")


def scenario_interrupt_after_continue(world: RealSaseWorld) -> dict[str, Any]:
    return _continue_after_interrupt(world, "approved")


def scenario_lost_ack(world: RealSaseWorld) -> dict[str, Any]:
    first = reach_pending_gate(world)
    world.answer_launch(first.gate_request_id)
    enable_approved_launch(world)
    applied = handoff_cli(world, "apply")
    _require_ok(applied, action="apply")
    second = grant_next_request(world, SECOND_TITLE, SECOND_BLOCK)
    lost = lost_ack_admission(world)
    reservation = SaseAdmission().reservation(second.destination.key, second.request_id)
    if reservation is None or reservation.get("state") != "reserved":
        raise AssertionError(f"lost ack did not stay reserved: {reservation}")
    after_lost = list(world.submit_attempts)
    replay = run_admission(world)
    if list(world.submit_attempts) != after_lost:
        raise AssertionError("reserved grant submitted a second time before proof")
    if not second.bead_id:
        raise AssertionError("granted request has no bead")
    proven = prove_launched(world, second.bead_id)
    if list(world.submit_attempts) != after_lost:
        raise AssertionError("proof replay submitted again")
    launched = SaseAdmission().reservation(second.destination.key, second.request_id)
    if launched is None or launched.get("state") != "launched":
        raise AssertionError(f"observed proof did not mark launched: {launched}")
    # Replay after lost-ack resolution must not submit again.
    after_proof = run_admission(world)
    if list(world.submit_attempts) != after_lost:
        raise AssertionError("post-proof admission submitted again")
    return {
        "apply": applied,
        "second_request": request_summary(second),
        "lost_ack": lost,
        "reservation_after_loss": reservation,
        "replay_before_proof": replay,
        "proven": proven,
        "reservation_after_proof": launched,
        "replay_after_proof": after_proof,
        "submit_attempts": list(world.submit_attempts),
        "requests": requests_report(world),
    }


def scenario_rollback(world: RealSaseWorld) -> dict[str, Any]:
    first = reach_pending_gate(world)
    world.answer_launch(first.gate_request_id)
    enable_approved_launch(world)
    applied = handoff_cli(world, "apply")
    _require_ok(applied, action="apply")
    if not first.bead_id:
        raise AssertionError("gate-launched request has no bead")
    set_bead_in_progress(world, first.bead_id)

    consumed = grant_next_request(world, SECOND_TITLE, SECOND_BLOCK)
    admitted = run_admission(world)
    if not consumed.bead_id:
        raise AssertionError("consumed grant has no bead")
    proven = prove_launched(world, consumed.bead_id)
    consumed_reservation = SaseAdmission().reservation(
        consumed.destination.key, consumed.request_id
    )
    if consumed_reservation is None or consumed_reservation.get("state") != "launched":
        raise AssertionError(f"consumed grant was not launched: {consumed_reservation}")
    outstanding = grant_next_request(world, THIRD_TITLE, THIRD_BLOCK)

    paused = pause_cli(world)
    tripped = world.tick()
    status_cli = approved_launch_cli(world, "status", "--json")
    snapshot = journal_status()
    reports = [
        row
        for row in snapshot.get("source_reports", [])
        if isinstance(row, Mapping) and row.get("via") == ADMISSION_VIA
    ]
    if not reports or reports[-1].get("intake") != "tripped":
        raise AssertionError(f"pause tick did not report tripped: {snapshot}")
    reverted = handoff_cli(world, "revert")
    _require_ok(reverted, action="revert")
    if reverted.get("authority") != "gate":
        raise AssertionError(f"revert did not restore gate: {reverted}")
    if reverted.get("_exit") != 0:
        raise AssertionError(f"revert exit {reverted}")
    disabled = disable_approved_launch(world)
    outstanding_grant = next(
        (
            row
            for row in _owned_grants(journal_status())
            if row.get("request_id") == outstanding.request_id
        ),
        None,
    )
    # The consumed launch must survive rollback as launched.
    survived = SaseAdmission().reservation(
        consumed.destination.key, consumed.request_id
    )
    if survived is None or survived.get("state") != "launched":
        raise AssertionError(f"consumed launch did not survive rollback: {survived}")
    return {
        "apply": applied,
        "consumed_request": request_summary(consumed),
        "consumed_reservation": consumed_reservation,
        "consumed_after_rollback": survived,
        "outstanding_request": request_summary(outstanding),
        "admission": admitted,
        "proven": proven,
        "pause": paused,
        "tripped_tick": tripped.to_json(),
        "status": status_cli["payload"],
        "revert": reverted,
        "flag_disable": disabled,
        "outstanding_grant": outstanding_grant,
        "submit_attempts": list(world.submit_attempts),
        "requests": requests_report(world),
    }


def scenario_fenced_reservation(world: RealSaseWorld) -> dict[str, Any]:
    first = reach_pending_gate(world)
    world.answer_launch(first.gate_request_id)
    enable_approved_launch(world)
    applied = handoff_cli(world, "apply")
    _require_ok(applied, action="apply")
    second = grant_next_request(world, SECOND_TITLE, SECOND_BLOCK)
    lost = lost_ack_admission(world)
    reservation = SaseAdmission().reservation(second.destination.key, second.request_id)
    if reservation is None or reservation.get("state") not in {"reserved", "submitted"}:
        raise AssertionError(f"expected an unresolved reservation, got {reservation}")
    reverted = handoff_cli(world, "revert")
    if reverted.get("status") != "busy":
        raise AssertionError(f"unresolved reservation did not fence revert: {reverted}")
    if reverted.get("rollback_active") is not True:
        raise AssertionError(f"rollback fence was not active: {reverted}")
    ledger = world.peek()
    try:
        authority = ledger.launch_authority()
        from bob_sase.ledger import LAUNCH_ROLLBACK_KEY

        fence = ledger.get_meta(LAUNCH_ROLLBACK_KEY)
    finally:
        ledger.close()
    if authority != "approved":
        raise AssertionError("fenced revert switched authority")
    still = SaseAdmission().reservation(second.destination.key, second.request_id)
    return {
        "apply": applied,
        "lost_ack": lost,
        "reservation": reservation,
        "revert": reverted,
        "authority": authority,
        "rollback_meta": fence,
        "reservation_after": still,
        "submit_attempts": list(world.submit_attempts),
        "requests": requests_report(world),
    }


SCENARIOS: dict[str, Any] = {
    "answer_apply": scenario_answer_apply,
    "reopen_approved": scenario_reopen_approved,
    "grant_admission": scenario_grant_admission,
    "interrupt_before": scenario_interrupt_before,
    "interrupt_before_continue": scenario_interrupt_before_continue,
    "interrupt_after": scenario_interrupt_after,
    "interrupt_after_continue": scenario_interrupt_after_continue,
    "lost_ack": scenario_lost_ack,
    "rollback": scenario_rollback,
    "fenced_reservation": scenario_fenced_reservation,
}


def run_authority_scenario(world: RealSaseWorld, name: str) -> dict[str, Any]:
    try:
        runner = SCENARIOS[name]
    except KeyError as exc:
        raise ValueError(f"unknown authority scenario: {name!r}") from exc
    report = runner(world)
    report["scenario"] = name
    report["submit_attempts"] = list(world.submit_attempts)
    return report


__all__ = [
    "INTERRUPT_EXIT",
    "SCENARIOS",
    "grant_next_request",
    "handoff_cli",
    "interrupt_path",
    "prove_launched",
    "run_admission",
    "run_authority_scenario",
]
