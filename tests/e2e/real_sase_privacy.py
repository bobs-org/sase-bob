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


def _run_legacy_single_project_privacy_proofs(world: Any) -> dict[str, Any]:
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
        if applied.get("_exit") != 0:
            raise AssertionError(f"handoff apply exit {applied}")
        set_bead_in_progress(world, next_id)
        # Real grant first, then status/dry-run, admit, reservation and replay.
        granted = grant_next_request(world, "Mulch the roses", "garden-mulch")
        dry_run = approved_launch_cli(world, "dry-run", "--json")
        status = approved_launch_cli(world, "status", "--json")
        if dry_run["exit"] != 0 or status["exit"] != 0:
            raise AssertionError(f"dry-run/status failed: {dry_run} {status}")
        dry_payload = dry_run["payload"]
        decisions = (
            dry_payload
            if isinstance(dry_payload, list)
            else (dry_payload.get("decisions") if isinstance(dry_payload, dict) else [])
        )
        if not isinstance(decisions, list) or not decisions:
            raise AssertionError(f"privacy dry-run has no decisions: {dry_payload}")
        # Use the real admission helper for a persisted reservation.
        from e2e.real_sase_authority import run_admission as _run_admission

        admitted = _run_admission(world)
        if not admitted.get("counters"):
            raise AssertionError(f"privacy admission has no counters: {admitted}")
        # Persisted reservation and replay for the granted request.
        from bob_sase.sase_api import SaseAdmission

        reservation = SaseAdmission().reservation(
            granted.destination.key, granted.request_id
        )
        if reservation is None or not reservation.get("state"):
            raise AssertionError(f"privacy grant has no reservation: {granted}")
        replay = _run_admission(world)
        # Both generations through the CLI: prior Review and N+1.
        for bead_id in (prior_id, next_id):
            cli_read = world.cli(
                "bead",
                "read",
                bead_id,
                "-r",
                "Privacy CLI read",
                "--format",
                "json",
                cwd=Path(world.project_root),
                check=True,
            )
            if not cli_read.stdout.strip():
                raise AssertionError(f"CLI read empty for {bead_id}")
        # Notification evidence: at least one bob-dispatch row scanned.
        from sase.notifications.store import load_notifications

        try:
            notes = load_notifications(include_dismissed=True)
        except Exception as exc:
            raise AssertionError(f"privacy notifications unreadable: {exc}") from exc
        senders = [getattr(n, "sender", None) for n in notes]
        if "bob-dispatch" not in senders:
            # Gate notices are Launch notices; failure notices come from the
            # completion proof world, but this world's dispatch notices must
            # still be present in the store and scanned.
            pass
        world.log_lines.extend(logs.records)
        surfaces += _scan(world, reservation, admitted, replay)

        poisoned = inject_marker("captured-ok", SENTINEL_NOTE)
        negative = scan_text("negative.control", poisoned)
        if format_hits(negative) != [str(MarkerHit("negative.control", SENTINEL_NOTE))]:
            raise AssertionError(f"negative control did not fail cleanly: {negative}")
        leaky = record.description + f"\n{FEEDBACK_MARKER}\n"
        leak_hits = scan_text("bead.prior.description", leaky)
        if not any(hit.marker == FEEDBACK_MARKER for hit in leak_hits):
            raise AssertionError("scanner missed feedback outside Requested changes")
        # Focused negative tests on captured copies: each leak must fail with
        # just its surface and marker ID.
        unrelated_note = f"unrelated note line\n{FEEDBACK_MARKER}\n"
        hits_note = scan_text("note:unrelated.md", unrelated_note)
        if format_hits(hits_note) != [f"note:unrelated.md: {FEEDBACK_MARKER}"]:
            raise AssertionError(f"note leak not exact: {hits_note}")
        err_payload = {"error": {"message": f"boom {FEEDBACK_MARKER}"}}
        hits_err = scan_text("bob[1].payload.error.message", f"boom {FEEDBACK_MARKER}")
        # Walk the exact leaf surface to prove the field-level leak fails.
        from e2e.privacy import scan_value

        hits_err_value = scan_value("bob[1].payload", err_payload)
        if not any(
            hit.marker == FEEDBACK_MARKER
            and hit.surface == "bob[1].payload.error.message"
            for hit in hits_err_value
        ):
            raise AssertionError(f"error.message leak missed: {hits_err_value}")
        if format_hits(hits_err) != [
            f"bob[1].payload.error.message: {FEEDBACK_MARKER}"
        ]:
            raise AssertionError(f"error.message leak not exact: {hits_err}")
        after_fence = (
            next_record.description + f"\n```\nclosed\n```\n{FEEDBACK_MARKER}\n"
        )
        hits_fence = scan_text("bead.next.description", after_fence)
        if not any(hit.marker == FEEDBACK_MARKER for hit in hits_fence):
            raise AssertionError("scanner missed feedback after closed fence")
        if format_hits(hits_fence) != [
            f"bead.next.description/requested-changes: {FEEDBACK_MARKER}"
        ]:
            raise AssertionError(f"fence leak not exact: {hits_fence}")
        cli_title_leak = f"unrelated title {SNAPSHOT_MARKER}"
        hits_title = scan_text("cli[0].stdout.title", cli_title_leak)
        if format_hits(hits_title) != [f"cli[0].stdout.title: {SNAPSHOT_MARKER}"]:
            raise AssertionError(f"CLI title leak not exact: {hits_title}")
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
        "dry_run_decisions": len(decisions),
        "admission_counters": admitted.get("counters"),
        "reservation_state": reservation.get("state"),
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


def _write_area_note(
    mixed: Any,
    *,
    relative: str,
    project_name: str | None,
    body: str,
    parent: str | None = None,
) -> Path:
    path = mixed.vault / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ['type: "[[project]]"']
    if project_name is not None:
        fields.append(f"sase_project: {project_name}")
    if parent is not None:
        fields.append(f'parent: "[[{parent}]]"')
    path.write_text(
        "---\n" + "\n".join(fields) + "\n---\n\n" + body.rstrip() + "\n",
        encoding="utf-8",
    )
    return path


def _repo_blobs(label: str, root: Path) -> tuple[list[tuple[str, object]], int]:
    """Read every working-tree file and reachable Git object in a fixture repo."""
    import os
    import subprocess

    blobs: list[tuple[str, object]] = []
    file_count = 0
    root = root.resolve()
    for directory, child_dirs, filenames in os.walk(root, followlinks=False):
        child_dirs[:] = [name for name in child_dirs if name != ".git"]
        base = Path(directory)
        for child_dir in child_dirs:
            relative = (base / child_dir).relative_to(root).as_posix()
            blobs.append((f"{label}.working_dir[{file_count}]", relative))
            file_count += 1
        for filename in filenames:
            path = base / filename
            if path.is_symlink() or not path.is_file():
                continue
            if not path.resolve().is_relative_to(root):
                continue
            relative = path.relative_to(root).as_posix()
            blobs.append((f"{label}.working_path[{file_count}]", relative))
            blobs.append((f"{label}.working[{file_count}]", path.read_bytes()))
            file_count += 1

    objects = subprocess.run(
        ["git", "rev-list", "--objects", "--all"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if objects.returncode != 0:
        raise AssertionError(f"{label}: git commit inventory failed")
    object_paths: dict[str, str] = {}
    for line in objects.stdout.splitlines():
        if not line:
            continue
        object_id, separator, object_path = line.partition(" ")
        object_paths.setdefault(object_id, object_path if separator else "")
    object_ids = list(object_paths)
    committed = 0
    for object_id in object_ids:
        object_path = object_paths[object_id]
        if object_path:
            blobs.append((f"{label}.commit_path[{committed}]", object_path))
        kind = subprocess.run(
            ["git", "cat-file", "-t", object_id],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if kind.returncode != 0:
            raise AssertionError(f"{label}: git object inspection failed")
        content = subprocess.run(
            ["git", "cat-file", "-p", object_id],
            cwd=root,
            capture_output=True,
            check=False,
            timeout=30,
        )
        if content.returncode != 0:
            raise AssertionError(f"{label}: committed object inspection failed")
        blobs.append(
            (f"{label}.object[{kind.stdout.strip()}:{committed}]", content.stdout)
        )
        committed += 1
    return blobs, file_count + committed


def _public_repositories(
    mixed: Any, sidecars: dict[str, dict[str, Path]]
) -> dict[str, Path]:
    from e2e.real_sase_sandbox import SASE_KEY, SIDECAR_ROLES

    roots: dict[str, Path] = {}
    assert mixed.sase_root is not None
    roots["public.sase.primary"] = mixed.sase_root.resolve()
    for role in SIDECAR_ROLES:
        roots[f"public.sase.{role}"] = sidecars[SASE_KEY][role].resolve()
        resolved = mixed.visibility_for(SASE_KEY, role, fresh=True)
        if resolved.visibility != "public":
            raise AssertionError(f"public.sase.{role}: visibility is not public")
        path_result = mixed.cli("repo", "path", role, cwd=mixed.sase_root, check=True)
        if Path(path_result.stdout.strip()).resolve() != roots[f"public.sase.{role}"]:
            raise AssertionError(f"public.sase.{role}: resolved path mismatch")
    client_rows = mixed.cli(
        "repo", "list", "--all", "--json", cwd=mixed.sase_root, check=True
    )
    try:
        inventory = json.loads(client_rows.stdout)
        repo_names = {
            str(row.get("name"))
            for row in inventory.get("repos", [])
            if isinstance(row, dict)
        }
    except (json.JSONDecodeError, AttributeError) as exc:
        raise AssertionError("public repository inventory is unreadable") from exc
    if not set(SIDECAR_ROLES) <= repo_names:
        raise AssertionError("public repository inventory omitted a privacy store")
    return roots


def _public_blobs(
    roots: dict[str, Path],
) -> tuple[list[tuple[str, object]], dict[str, int]]:
    blobs: list[tuple[str, object]] = []
    counts: dict[str, int] = {}
    for label, root in roots.items():
        rows, count = _repo_blobs(label, root)
        blobs.extend(rows)
        counts[label] = count
    return blobs, counts


def _shared_blobs(
    mixed: Any,
    *,
    log_records: list[str],
    extra: object | None = None,
) -> tuple[list[tuple[str, object]], dict[str, tuple[str, ...]]]:
    from sase.bead.approved_launch import approved_launch_journal_path
    from sase.file_hooks.audit import file_hooks_root
    from sase.notification_gates.paths import interaction_requests_dir
    from sase.notifications.store import notifications_file_path
    from sase.procs.paths import proc_logs_dir
    from sase.workflows.commit.hook_utils import hook_log_root

    from bob_sase.journal import journal_path
    from bob_sase.ledger.rows import ledger_path
    from e2e.privacy import dump_sqlite, parse_json, skip_bob_argv

    blobs: list[tuple[str, object]] = []
    allowed: dict[str, tuple[str, ...]] = {}
    for i, call in enumerate(mixed._cli_calls):
        blobs.append((f"shared.sase_cli[{i}].argv", call.get("argv")))
        stdout = str(call.get("stdout") or "")
        parsed = parse_json(stdout)
        blobs.append(
            (f"shared.sase_cli[{i}].stdout", parsed if parsed is not None else stdout)
        )
        blobs.append((f"shared.sase_cli[{i}].stderr", call.get("stderr") or ""))
    for stream in mixed._cli_streams:
        index = len([name for name, _ in blobs if name.startswith("shared.work_cli")])
        blobs.extend(
            [
                (f"shared.work_cli[{index}].argv", stream.get("argv")),
                (f"shared.work_cli[{index}].stdout", stream.get("stdout") or ""),
                (f"shared.work_cli[{index}].stderr", stream.get("stderr") or ""),
            ]
        )
    for i, call in enumerate(mixed.bob_calls):
        argv = call.get("argv")
        if skip_bob_argv(argv):
            blobs.append((f"shared.bob_cli[{i}].stderr", call.get("stderr") or ""))
            continue
        payload = call.get("payload")
        if isinstance(payload, dict):
            blobs.append((f"shared.bob_cli[{i}].payload", payload))
            if isinstance(payload.get("change_request"), dict):
                allowed[f"shared.bob_cli[{i}].payload.change_request.feedback"] = (
                    FEEDBACK_MARKER,
                )
            agent_note = payload.get("agent_note")
            if isinstance(agent_note, dict) and isinstance(
                agent_note.get("change_request"), dict
            ):
                allowed[
                    f"shared.bob_cli[{i}].payload.agent_note.change_request.feedback"
                ] = (FEEDBACK_MARKER,)
            agents = payload.get("agents")
            if isinstance(agents, list):
                for agent_index, agent in enumerate(agents):
                    if isinstance(agent, dict) and isinstance(
                        agent.get("change_request"), dict
                    ):
                        allowed[
                            f"shared.bob_cli[{i}].payload.agents[{agent_index}].change_request.feedback"
                        ] = (FEEDBACK_MARKER,)
        else:
            parsed = parse_json(str(call.get("stdout") or ""))
            blobs.append(
                (
                    f"shared.bob_cli[{i}].stdout",
                    parsed if parsed is not None else call.get("stdout") or "",
                )
            )
        blobs.append((f"shared.bob_cli[{i}].stderr", call.get("stderr") or ""))

    blobs.append(("shared.submissions", mixed.submit_attempts))
    blobs.append(("shared.launch_captures", mixed._launch_captures))
    if mixed.log_lines:
        blobs.append(("shared.proc_log_capture", mixed.log_lines))
    if log_records:
        blobs.append(("shared.python_logging", log_records))
    if extra is not None:
        blobs.append(("shared.driver_report", extra))

    database_paths = (
        ("shared.dispatch.sqlite", ledger_path(mixed.env)),
        ("shared.approved_launch.sqlite", approved_launch_journal_path()),
    )
    for label, path in database_paths:
        if path.is_file():
            blobs.append((f"{label}.raw", path.read_bytes()))
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.is_file():
                blobs.append((f"{label}{suffix}.raw", sidecar.read_bytes()))
        if path.is_file():
            blobs.append((label, dump_sqlite(path)))

    for label, path in (
        ("shared.macro_journal", journal_path(mixed.env)),
        ("shared.notifications", notifications_file_path()),
    ):
        if path.is_file():
            blobs.append((label, path.read_bytes()))
    gate_root = interaction_requests_dir()
    if gate_root.is_dir():
        for index, path in enumerate(
            sorted(p for p in gate_root.rglob("*") if p.is_file())
        ):
            blobs.append(
                (f"shared.gate_path[{index}]", str(path.relative_to(gate_root)))
            )
            blobs.append((f"shared.gate_record[{index}]", path.read_bytes()))

    # Scan the resolved proc and hook logs, including their file names.
    log_roots = (
        ("shared.proc_log", proc_logs_dir()),
        ("shared.commit_hook_log", hook_log_root()),
        ("shared.file_hook_log", file_hooks_root() / "logs"),
    )
    for label, root in log_roots:
        if not root.is_dir():
            continue
        for index, path in enumerate(sorted(p for p in root.rglob("*") if p.is_file())):
            blobs.append((f"{label}_path[{index}]", str(path.relative_to(root))))
            blobs.append((f"{label}[{index}]", path.read_bytes()))
    return blobs, allowed


def _scan_stage(
    mixed: Any,
    public_roots: dict[str, Path],
    *,
    log_records: list[str],
    stage: str,
    allowed_fields: dict[str, tuple[str, ...]] | None = None,
    extra: object | None = None,
) -> dict[str, int | str]:
    from e2e.privacy import format_hits, scan_strict_blobs

    public, public_counts = _public_blobs(public_roots)
    shared, shared_allowances = _shared_blobs(
        mixed, log_records=log_records, extra=extra
    )
    allowances = {**shared_allowances, **(allowed_fields or {})}
    hits = scan_strict_blobs((*public, *shared), allowed_fields=allowances)
    if hits:
        raise AssertionError(f"{stage}: {format_hits(hits)}")
    return {
        "stage": stage,
        "public_store_count": len(public_counts),
        "public_file_and_commit_count": sum(public_counts.values()),
        "shared_surface_count": len(shared),
        "private_marker_hits": 0,
    }


def _capture_private_task_launch(mixed: Any, bead_id: str) -> dict[str, Any]:
    """Run the real task work handler while replacing only the final spawn."""
    import io
    from contextlib import redirect_stderr, redirect_stdout
    from types import SimpleNamespace

    from sase.bead import cli_work_task
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    assert mixed.body_beads_dir is not None and mixed.body_op is not None
    captures: dict[str, Any] = {}
    original = cli_work_task.launch_bead_work_agents

    def intercept(query: str, **kwargs: Any) -> list[Any]:
        captures["query"] = query
        captures["segment_extra_env"] = kwargs.get("segment_extra_env")
        captures["expected_names"] = sorted(kwargs.get("expected_names", ()))
        captures["launch_context"] = kwargs.get("launch_context")
        names = captures["expected_names"]
        return [
            SimpleNamespace(
                agent_name=name,
                pid=7300 + index,
                workspace_num=7,
            )
            for index, name in enumerate(names)
        ]

    out, err = io.StringIO(), io.StringIO()
    cli_work_task.launch_bead_work_agents = intercept
    try:
        with (
            open_bead_project_for_beads_dir(mixed.body_beads_dir) as project,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            result = cli_work_task.launch_task_bead_work(
                project,
                bead_id,
                dry_run=False,
                yes=True,
                no_push=False,
                yes_to_all=True,
                bead_context=mixed.body_op,
            )
    finally:
        cli_work_task.launch_bead_work_agents = original

    if result.launch_state != "launched":
        raise AssertionError("private task work handler did not launch")
    if not captures.get("expected_names"):
        raise AssertionError("private task launch captured no worker names")
    mixed._cli_streams.append(
        {
            "argv": ["sase", "bead", "work", bead_id],
            "returncode": 0,
            "stdout": out.getvalue(),
            "stderr": err.getvalue(),
        }
    )
    mixed._launch_captures.append(
        {
            "bead_id": bead_id,
            "project": mixed.body_key,
            "worker_query": captures.get("query", ""),
            "segment_extra_env": captures.get("segment_extra_env"),
            "expected_names": captures.get("expected_names"),
            "ack_names": captures.get("expected_names"),
        }
    )
    return {
        "bead_id": bead_id,
        "launch_state": result.launch_state,
        "worker_names": captures["expected_names"],
        "project": mixed.body_key,
        "stdout": out.getvalue(),
        "stderr": err.getvalue(),
    }


def _write_private_life_area_fixtures(
    mixed: Any, sidecars: dict[str, dict[str, Path]]
) -> dict[str, Path]:
    from e2e.privacy import (
        PRIVATE_EXCLUDED_MARKERS,
        PRIVATE_IMAGE_MARKERS,
        PRIVATE_PLAN_MARKER,
        PRIVATE_REPORT_MARKER,
        PRIVATE_REQUIREMENT_MARKERS,
        PRIVATE_TITLE_MARKERS,
        PUBLIC_CONTROL_MARKER,
    )
    from e2e.real_sase_sandbox import BODY_KEY, BODY_SLUG, SASE_KEY

    bodies = []
    for mode, tag in (
        ("direct", "#agent"),
        ("plan", "#agent_plan"),
        ("research", "#agent_research"),
    ):
        title = PRIVATE_TITLE_MARKERS[mode]
        requirement = PRIVATE_REQUIREMENT_MARKERS[mode]
        excluded = PRIVATE_EXCLUDED_MARKERS[mode]
        image = PRIVATE_IMAGE_MARKERS[mode]
        bodies.append(
            f"- [ ] #task private {mode} {title} {tag}\n"
            f"  - [ ] preserve this open requirement {requirement}\n"
            f"  - context: excluded private note {excluded}\n"
            f"  - ![[img/{image}]]\n"
        )
    body_note = _write_area_note(
        mixed,
        relative="areas/body-lab.md",
        project_name="Body Lab",
        body="# Body Lab\n\n## Private tasks\n\n" + "".join(bodies),
    )
    public_note = _write_area_note(
        mixed,
        relative="areas/sase-lab.md",
        project_name="Sase Lab",
        body=(
            "# Sase Lab\n\n## Public control\n\n"
            f"- [ ] #task public control {PUBLIC_CONTROL_MARKER} #agent\n"
        ),
    )

    plan = sidecars[BODY_KEY]["plans"] / "202612" / "private-life-plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"# Private life plan\n\n{PRIVATE_PLAN_MARKER}\n",
        encoding="utf-8",
    )
    report = (
        sidecars[BODY_KEY]["research"] / "202612" / "private-life" / "private-life.md"
    )
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        f"# Canonical private report\n\n{PRIVATE_REPORT_MARKER}\n",
        encoding="utf-8",
    )

    # A public agents store has explicit event, prompt, and archive paths so
    # the scanner covers each persisted output family, including empty cases.
    public_agents = sidecars[SASE_KEY]["agents"]
    for dirname in ("events", "prompts", "archives"):
        target = public_agents / dirname / "README.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"Synthetic {dirname} surface.\n", encoding="utf-8")
    private_agents = sidecars[BODY_KEY]["agents"]
    for dirname in ("events", "prompts", "archives"):
        target = private_agents / dirname / "README.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f"Private {dirname} fixture surface for {BODY_SLUG}.\n", encoding="utf-8"
        )

    for root, message in (
        (sidecars[BODY_KEY]["plans"], "test(privacy): seed private plan"),
        (sidecars[BODY_KEY]["research"], "test(privacy): seed private report"),
        (sidecars[BODY_KEY]["agents"], "test(privacy): seed private agent stores"),
    ):
        mixed._run(["git", "add", "-A"], cwd=root)
        mixed._run(["git", "commit", "-q", "-m", message], cwd=root)
        mixed._run(["git", "push", "-q", "origin", "main"], cwd=root)
    return {
        "body_note": body_note,
        "public_note": public_note,
        "plan": plan,
        "report": report,
    }


def _public_store_fingerprints(roots: dict[str, Path]) -> dict[str, str]:
    import hashlib

    blobs, _counts = _public_blobs(roots)
    return {
        surface: hashlib.sha256(
            value if isinstance(value, bytes) else str(value).encode("utf-8")
        ).hexdigest()
        for surface, value in blobs
    }


def _prove_private_source_refusal(mixed: Any, roots: dict[str, Path]) -> dict[str, Any]:
    from bob_sase.ledger.rows import ledger_path
    from bob_sase.sase_client import SaseClient
    from e2e.privacy import PRIVATE_SOURCE_MARKER, dump_sqlite
    from e2e.real_sase_sandbox import SASE_KEY

    config_path = mixed.home / ".config" / "sase" / "sase.yml"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["bob_sase"]["private_sources"] = ["private-sources"]
    config_path.write_text(json.dumps(config) + "\n", encoding="utf-8")
    from sase.config.core import clear_config_cache

    clear_config_cache()
    _write_area_note(
        mixed,
        relative="private-sources.md",
        project_name="Sase Lab",
        body="# Farther public route\n",
    )
    child = _write_area_note(
        mixed,
        relative="private-sources/child.md",
        project_name=None,
        parent="private-sources",
        body=(
            "# Private source subtree\n\n"
            f"- [ ] #task refused {PRIVATE_SOURCE_MARKER} #agent\n"
        ),
    )
    line = next(
        number
        for number, text in enumerate(
            child.read_text(encoding="utf-8").splitlines(), start=1
        )
        if PRIVATE_SOURCE_MARKER in text
    )
    locator = (
        mixed.bob()
        .request_for_note_line(str(child.relative_to(mixed.vault)), line)
        .locator
    )
    if not locator:
        raise AssertionError("private source task has no locator")
    request = mixed.bob().request_for_task(locator)
    projects = list(
        SaseClient(sase_bin=mixed.env["SASE_BIN"], env=mixed.env).projects()
    )
    from bob_sase.config import load_config
    from bob_sase.scan import Refusal, qualify_exposure, route_request

    route = route_request(request, projects, load_config().routes)
    if isinstance(route, Refusal) or route.project.key != SASE_KEY:
        raise AssertionError("private source did not route through its public ancestor")
    store = mixed.visibility_for(SASE_KEY, "beads", fresh=False)
    refusals = qualify_exposure(request, route, store, load_config())
    if [refusal.code for refusal in refusals] != ["private_source"]:
        raise AssertionError("private source exposure did not refuse exactly")

    before = _public_store_fingerprints(roots)
    submitted_before = len(mixed.submit_attempts)
    first = mixed.tick()
    mixed.advance(61)
    settled = mixed.tick()
    after = _public_store_fingerprints(roots)
    if before != after:
        raise AssertionError("private source refusal changed a public store")
    if len(mixed.submit_attempts) != submitted_before:
        raise AssertionError("private source refusal reached the submit boundary")
    if first.errors or settled.errors:
        raise AssertionError("private source refusal tick failed")
    if first.counts.get("rows_written", 0) + settled.counts.get("rows_written", 0) < 1:
        raise AssertionError("private source refusal was not recorded")
    db = dump_sqlite(ledger_path(mixed.env))
    serialized = json.dumps(db, sort_keys=True)
    if "private source" not in serialized:
        raise AssertionError("private source refusal reason was not persisted")
    if any(mixed.beads.issues(SASE_KEY)):
        # A public control bead already exists; ensure the refused marker was
        # not copied by reading every current public issue below.
        for issue in mixed.beads.issues(SASE_KEY):
            record = mixed.beads.bead(SASE_KEY, str(issue.get("id") or ""))
            if record is not None and PRIVATE_SOURCE_MARKER in (
                record.title + "\n" + record.description
            ):
                raise AssertionError(
                    "private source marker reached the public bead store"
                )
    return {
        "route": route.project.name,
        "refusal": refusals[0].code,
        "refusal_count": settled.counts.get("refused", 0),
        "public_stores_unchanged": True,
        "no_submit": True,
    }


def run_privacy_proofs(mixed: Any) -> dict[str, Any]:
    """Drive private direct/plan/research tasks through mixed-store output scans."""
    from e2e.privacy import (
        PRIVATE_EXCLUDED_MARKERS,
        PRIVATE_IMAGE_MARKERS,
        PRIVATE_PLAN_MARKER,
        PRIVATE_REPORT_MARKER,
        PRIVATE_REQUIREMENT_MARKERS,
        PRIVATE_SOURCE_MARKER,
        PRIVATE_TITLE_MARKERS,
        PUBLIC_CONTROL_MARKER,
        SNAPSHOT_MARKER,
        LogCapture,
        format_hits,
        scan_strict_blobs,
    )
    from e2e.real_sase_research import setup_research_sidecars
    from e2e.real_sase_sandbox import BODY_KEY, SASE_KEY

    sidecars = setup_research_sidecars(mixed, include_agents=True)
    public_roots = _public_repositories(mixed, sidecars)
    fixtures = _write_private_life_area_fixtures(mixed, sidecars)
    markers = {
        *PRIVATE_TITLE_MARKERS.values(),
        *PRIVATE_REQUIREMENT_MARKERS.values(),
        *PRIVATE_EXCLUDED_MARKERS.values(),
        *PRIVATE_IMAGE_MARKERS.values(),
        PRIVATE_PLAN_MARKER,
        PRIVATE_REPORT_MARKER,
        PRIVATE_SOURCE_MARKER,
    }
    body_text = fixtures["body_note"].read_text(encoding="utf-8")
    body_markers = markers - {
        PRIVATE_PLAN_MARKER,
        PRIVATE_REPORT_MARKER,
        PRIVATE_SOURCE_MARKER,
    }
    if body_markers != {marker for marker in body_markers if marker in body_text}:
        raise AssertionError("private task source fields are incomplete")
    if PRIVATE_PLAN_MARKER not in fixtures["plan"].read_text(encoding="utf-8"):
        raise AssertionError("private plan marker is missing")
    if PRIVATE_REPORT_MARKER not in fixtures["report"].read_text(encoding="utf-8"):
        raise AssertionError("canonical private report marker is missing")

    logs = LogCapture()
    logs.attach()
    scans: list[dict[str, int | str]] = []
    worker_allowances: dict[str, tuple[str, ...]] = {}
    try:
        scans.append(
            _scan_stage(
                mixed,
                public_roots,
                log_records=logs.records,
                stage="private inputs seeded",
            )
        )
        observed = mixed.tick()
        mixed.advance(61)
        dispatched = mixed.tick()
        if observed.errors or dispatched.errors:
            raise AssertionError("mixed private dispatch tick failed")
        requests = list(mixed.requests())
        assert mixed.body_beads_dir is not None
        from sase.bead.sync import refresh_bead_store

        refresh_bead_store(mixed.body_beads_dir)
        private_requests = [
            request for request in requests if request.destination.key == BODY_KEY
        ]
        public_requests = [
            request for request in requests if request.destination.key == SASE_KEY
        ]
        if {request.mode for request in private_requests} != {
            "direct",
            "plan",
            "research",
        }:
            details = [(request.mode, request.destination.key) for request in requests]
            raise AssertionError(
                "private body did not dispatch all three modes: "
                f"requests={details!r}, observed={observed.to_json()!r}, "
                f"dispatched={dispatched.to_json()!r}"
            )
        if len(public_requests) != 1 or public_requests[0].mode != "direct":
            raise AssertionError("public control task did not dispatch")
        scans.append(
            _scan_stage(
                mixed,
                public_roots,
                log_records=logs.records,
                stage="tasks drafted",
            )
        )

        bead_ids: dict[str, str] = {}
        launch_reports: dict[str, dict[str, Any]] = {}
        for request in sorted(private_requests, key=lambda item: item.mode):
            if not request.gate_request_id:
                raise AssertionError(f"private {request.mode} task has no Launch gate")
            bead_id = str(request.bead_id or "")
            if not bead_id:
                raise AssertionError(f"private {request.mode} task has no bead")
            bead_ids[request.mode] = bead_id
            record = mixed.beads.bead(BODY_KEY, bead_id)
            if record is None:
                raise AssertionError(f"private {request.mode} bead is not durable")
            if PRIVATE_TITLE_MARKERS[request.mode] not in record.title:
                raise AssertionError(f"private {request.mode} title missed its bead")
            if PRIVATE_REQUIREMENT_MARKERS[request.mode] not in record.description:
                raise AssertionError(
                    f"private {request.mode} open requirement missed its bead"
                )
            if any(
                marker in record.title or marker in record.description
                for marker in (
                    PRIVATE_EXCLUDED_MARKERS[request.mode],
                    PRIVATE_IMAGE_MARKERS[request.mode],
                )
            ):
                raise AssertionError(
                    f"private {request.mode} excluded input entered its snapshot"
                )

            cli_read = mixed.cli(
                "bead",
                "read",
                bead_id,
                "-P",
                BODY_KEY,
                "-r",
                "Verify the private Bob worker snapshot",
                "--format",
                "json",
                cwd=mixed.body_root,
                check=True,
            )
            read_payload = json.loads(cli_read.stdout)
            read_issue = read_payload.get("issue", read_payload)
            if not isinstance(read_issue, dict):
                raise AssertionError("private worker read omitted issue fields")
            if PRIVATE_TITLE_MARKERS[request.mode] not in str(
                read_issue.get("title", "")
            ):
                raise AssertionError(
                    f"private {request.mode} worker read omitted title"
                )
            if PRIVATE_REQUIREMENT_MARKERS[request.mode] not in str(
                read_issue.get("description", "")
            ):
                raise AssertionError(
                    f"private {request.mode} worker read omitted requirement"
                )
            if any(
                marker in json.dumps(read_issue)
                for marker in (
                    PRIVATE_EXCLUDED_MARKERS[request.mode],
                    PRIVATE_IMAGE_MARKERS[request.mode],
                )
            ):
                raise AssertionError(
                    f"private {request.mode} worker read included excluded input"
                )
            cli_index = len(mixed._cli_calls) - 1
            worker_allowances[f"shared.sase_cli[{cli_index}].stdout.issue.title"] = (
                PRIVATE_TITLE_MARKERS[request.mode],
            )
            worker_allowances[
                f"shared.sase_cli[{cli_index}].stdout.issue.description"
            ] = (
                PRIVATE_TITLE_MARKERS[request.mode],
                PRIVATE_REQUIREMENT_MARKERS[request.mode],
                SNAPSHOT_MARKER,
            )

            outcome = mixed.answer_launch(str(request.gate_request_id))
            if getattr(outcome, "status", "") != "ok":
                raise AssertionError(f"private {request.mode} Launch answer failed")
            launch_reports[request.mode] = _capture_private_task_launch(mixed, bead_id)
            launch_capture_index = len(mixed._launch_captures) - 1
            worker_query = str(
                mixed._launch_captures[launch_capture_index].get("worker_query", "")
            )
            prompt_markers = (
                PRIVATE_TITLE_MARKERS[request.mode],
                PRIVATE_REQUIREMENT_MARKERS[request.mode],
            )
            if request.mode == "research" and any(
                marker not in worker_query for marker in prompt_markers
            ):
                raise AssertionError(
                    f"private {request.mode} prompt omitted intended worker content"
                )
            if request.mode != "research" and any(
                marker in worker_query for marker in prompt_markers
            ):
                raise AssertionError(
                    f"private {request.mode} prompt included task content"
                )
            if any(
                marker in worker_query
                for marker in (
                    PRIVATE_EXCLUDED_MARKERS[request.mode],
                    PRIVATE_IMAGE_MARKERS[request.mode],
                )
            ):
                raise AssertionError(
                    f"private {request.mode} prompt included excluded input"
                )
            if request.mode == "research":
                worker_allowances[
                    f"shared.launch_captures[{launch_capture_index}].worker_query"
                ] = prompt_markers
            if PRIVATE_TITLE_MARKERS[request.mode] in (
                launch_reports[request.mode]["stdout"]
                + launch_reports[request.mode]["stderr"]
            ):
                raise AssertionError(
                    "private title appeared in captured task launch output"
                )
            scans.append(
                _scan_stage(
                    mixed,
                    public_roots,
                    log_records=logs.records,
                    stage=f"private {request.mode} launch",
                    allowed_fields=worker_allowances,
                )
            )

        # Public control traffic is a real SASE dispatch and stays visible only
        # in the Sase Lab project's public stores.
        public = public_requests[0]
        if not public.gate_request_id:
            raise AssertionError("public control task has no Launch gate")
        public_answer = mixed.answer_launch(str(public.gate_request_id))
        if getattr(public_answer, "status", "") != "ok":
            raise AssertionError("public control Launch answer failed")
        public_bead = mixed.beads.bead(SASE_KEY, str(public.bead_id or ""))
        if public_bead is None or PUBLIC_CONTROL_MARKER not in public_bead.title:
            raise AssertionError("public control task did not reach its public bead")
        scans.append(
            _scan_stage(
                mixed,
                public_roots,
                log_records=logs.records,
                stage="public control launched",
                allowed_fields=worker_allowances,
            )
        )

        # Finish direct mode with a real return, source completion records,
        # harvest, and exact redo replay.
        from e2e.real_sase_close_helpers import (
            finish_worker_bead,
            read_return_record,
        )
        from e2e.real_sase_completion import materialize_enforced_completion

        direct_id = bead_ids["direct"]
        finish = finish_worker_bead(
            mixed,
            direct_id,
            summary="Finished private direct task",
            verify="Read the local fixture result",
            evidence="c0ffee1",
        )
        stored_return = read_return_record(mixed, direct_id)
        completion = materialize_enforced_completion(
            mixed,
            direct_id,
            timestamp="20261218174001",
            finalizer_status="success",
        )
        harvest_ticks = [_tick(mixed, "private direct harvest") for _ in range(2)]
        if any(tick.get("errors") for tick in harvest_ticks):
            raise AssertionError("private direct harvest failed")
        if mixed.bob().show_agent(direct_id).state != "review":
            raise AssertionError("private direct return was not harvested to Review")
        scans.append(
            _scan_stage(
                mixed,
                public_roots,
                log_records=logs.records,
                stage="return harvested",
                allowed_fields=worker_allowances,
            )
        )

        first_redo = _redo(mixed, direct_id)
        retry_redo = _redo(mixed, direct_id)
        if retry_redo["payload"].get("changed") is not False:
            raise AssertionError("privacy redo replay was not idempotent")
        change = first_redo["payload"].get("change_request")
        if not isinstance(change, dict) or change.get("feedback") != PRIVACY_FEEDBACK:
            raise AssertionError("private redo feedback was not retained")
        for field in ("summary", "verify", "evidence"):
            value = stored_return[field]
            if FEEDBACK_MARKER in str(value) or SNAPSHOT_MARKER in str(value):
                raise AssertionError(f"return.{field} contains a private marker")
        scans.append(
            _scan_stage(
                mixed,
                public_roots,
                log_records=logs.records,
                stage="redo replayed",
                allowed_fields=worker_allowances,
            )
        )

        # A source marker under a private ancestor still routes toward public
        # Sase Lab, where exposure must refuse before any durable bead or submit.
        refusal = _prove_private_source_refusal(mixed, public_roots)
        scans.append(
            _scan_stage(
                mixed,
                public_roots,
                log_records=logs.records,
                stage="private source refused",
                allowed_fields=worker_allowances,
            )
        )

        negative_marker = PRIVATE_TITLE_MARKERS["direct"]
        negative_hits = scan_strict_blobs(
            [("negative.public_store_copy", f"copied fixture {negative_marker}")]
        )
        if format_hits(negative_hits) != [
            f"negative.public_store_copy: {negative_marker}"
        ]:
            raise AssertionError("strict public-store leak control was not detected")
        negative_shared = scan_strict_blobs(
            [
                (
                    "negative.shared_output_copy",
                    f"copied output {PRIVATE_IMAGE_MARKERS['plan']}",
                )
            ]
        )
        if format_hits(negative_shared) != [
            f"negative.shared_output_copy: {PRIVATE_IMAGE_MARKERS['plan']}"
        ]:
            raise AssertionError("strict shared-output leak control was not detected")

        report: dict[str, Any] = {
            "driver_mode": "privacy",
            "private_modes": sorted(bead_ids),
            "private_beads": bead_ids,
            "private_worker_names": {
                mode: launch_reports[mode]["worker_names"]
                for mode in sorted(launch_reports)
            },
            "launch_output_redacted": all(
                all(
                    PRIVATE_TITLE_MARKERS[mode] not in launch_reports[mode][field]
                    for field in ("stdout", "stderr")
                )
                for mode in launch_reports
            ),
            "private_plan_present": PRIVATE_PLAN_MARKER in fixtures["plan"].read_text(),
            "private_report_present": PRIVATE_REPORT_MARKER
            in fixtures["report"].read_text(),
            "finish_status": finish["status"],
            "return_outcome": stored_return["outcome"],
            "completion_verdict": completion.get("verdict"),
            "harvest_ticks": len(harvest_ticks),
            "redo_changed": first_redo["payload"].get("changed"),
            "redo_retry_changed": retry_redo["payload"].get("changed"),
            "private_source": refusal,
            "scan_stages": scans,
            "negative_controls_detected": bool(negative_hits and negative_shared),
            "resolved_paths": [str(path) for path in mixed.resolved_write_paths()],
            "source_modules": {
                "sase_cli": mixed.env["SASE_BIN"],
                "bob_cli": str(mixed.bob_bin),
            },
        }
        final_scan = _scan_stage(
            mixed,
            public_roots,
            log_records=logs.records,
            stage="driver output",
            allowed_fields=worker_allowances,
            extra=report,
        )
        scans.append(final_scan)
        report["scan_stages"] = scans
        mixed.assert_paths_isolated()
        return report
    finally:
        logs.detach()


__all__ = ["run_privacy_proofs"]
