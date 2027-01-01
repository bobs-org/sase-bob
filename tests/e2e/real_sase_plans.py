"""Real-SASE proofs for recipe-armed plan delivery and parent closure.

Drives real SASE (`sase.agent.host_completion`, `sase.plan_gate_turn`,
`sase.gate_turn`, `sase.agent.names`, `sase.bead.cli_work_from_plan`, and
`sase-core` store close) alongside debug `bob` in the enforced mixed sandbox,
verifying persisted Bob Agent Notes after every lifecycle transition.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml

from e2e.real_sase_completion import (
    _assert_failure_notification,
    seal_finalizer_files,
    upsert_agent_index_row,
)
from e2e.real_sase_research import (
    _agent_note_body,
    _intercepted_spawn,
    _remove_lifecycle_markers,
    _research_trips,
    _sync_sase_beads,
    setup_research_sidecars,
)
from e2e.real_sase_sandbox import (
    BODY_KEY,
    BODY_SLUG,
    SASE_KEY,
    SASE_SLUG,
    MixedSaseWorld,
)


class _MonotonicClock:
    """Strictly increasing 14-digit timestamps shared with SASE launch turns.

    Uses SASE's persisted launch timestamp reserver so simulated turns and real
    ``create_plan_gate_turn`` members advance one strictly increasing sequence
    without timezone or wall-clock collisions under ``host_completion_verdict``.
    """

    def __init__(self) -> None:
        self._current_ts: str | None = None

    def advance_past(self, timestamp: str | None = None) -> None:
        if not timestamp or len(timestamp) != 14 or not timestamp.isdigit():
            return
        if self._current_ts is None or timestamp > self._current_ts:
            self._current_ts = timestamp

    def next_ts(self) -> str:
        from sase.artifacts import convert_timestamp_to_artifacts_format
        from sase.core.agent_launch_facade import reserve_launch_timestamp_batch

        after: str | None = None
        if self._current_ts and len(self._current_ts) == 14:
            after = f"{self._current_ts[2:8]}_{self._current_ts[8:14]}"
        reserved = reserve_launch_timestamp_batch(1, after_timestamp=after)[0]
        ts = convert_timestamp_to_artifacts_format(reserved)
        self._current_ts = ts
        return ts


def _enum_value(val: Any) -> str:
    return str(getattr(val, "value", val))


@contextmanager
def _in_cwd(path: Path) -> Iterator[None]:
    prev = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


def _setup_plans_world(
    world_root: Path,
    bob_bin: Path,
    *,
    gateway_gate_id: bool = False,
) -> dict[str, Any]:
    """Initialize an enforced mixed sandbox with sidecars and baseline intake."""
    from sase.config.core import clear_config_cache
    from sase.sdd._store_records import (
        SddSidecar,
        SddStoreRecord,
        read_sdd_store_record,
        write_sdd_store_record,
    )

    mixed = MixedSaseWorld(world_root, bob_bin)
    mixed.setup_mixed(enforcement=True)
    if gateway_gate_id:
        config_path = mixed.home / ".config" / "sase" / "sase.yml"
        data = json.loads(config_path.read_text(encoding="utf-8"))
        data["bob_sase"]["gateway"] = {"gate_id": True}
        config_path.write_text(json.dumps(data) + "\n", encoding="utf-8")
        clear_config_cache()
        if not mixed.config().gateway.gate_id:
            raise AssertionError("expected gateway.gate_id enabled in plans sandbox")
    sidecars = setup_research_sidecars(mixed)

    # Point the `plans` sidecar at its sandbox SSH remote (mapped by git-ssh and
    # the extended gh responder) so MODE_STORES['plan'] resolves `plans` visibility.
    for key, slug, checkout in (
        (BODY_KEY, BODY_SLUG, mixed.body_root),
        (SASE_KEY, SASE_SLUG, mixed.sase_root),
    ):
        assert checkout is not None
        plans_dest = sidecars[key]["plans"]
        ssh_url = f"git@github.com:{slug}--plans.git"
        mixed._run(["git", "remote", "set-url", "origin", ssh_url], cwd=plans_dest)
        existing = read_sdd_store_record(checkout)
        assert existing is not None
        updated_sidecars = dict(existing.sidecars)
        updated_sidecars["plans"] = SddSidecar(
            repo=f"{slug}--plans", remote_url=ssh_url
        )
        write_sdd_store_record(
            checkout,
            SddStoreRecord(
                schema_version=existing.schema_version,
                storage=existing.storage,
                provider=existing.provider,
                host=existing.host,
                discovery=existing.discovery,
                sidecars=updated_sidecars,
            ),
        )

    cfg = mixed.config()
    if not cfg.enforcement.enabled:
        raise AssertionError("expected enforcement enabled in mixed sandbox")
    if not cfg.modes.plan:
        raise AssertionError("expected modes.plan enabled in mixed sandbox")
    return {
        "mixed": mixed,
        "sidecars": sidecars,
        "clock": _MonotonicClock(),
    }


def _projects_root(mixed: MixedSaseWorld) -> Path:
    return mixed.sase_home / "projects"


def _sase_project_file(mixed: MixedSaseWorld) -> Path:
    from sase.workflows.utils import get_project_file_path

    _ = mixed
    return Path(get_project_file_path(SASE_KEY))


def _failure_notification_count(
    mixed: MixedSaseWorld,
    req_id: str,
    *,
    reason: str,
    turn: Mapping[str, Any] | None = None,
) -> int:
    """Assert one ``launch_failed`` notification carrying *reason* and count them all.

    ``turn`` is the failed turn of an epic's agent, which the alert's key names.
    """
    run = ""
    if turn is not None:
        local = datetime.strptime(turn["timestamp"], "%Y%m%d%H%M%S")
        started = local.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
        run = f"{turn['agent_name']}:{started.isoformat()}"
    items = _assert_failure_notification(mixed, req_id, reason=reason, run=run)
    prefix = f"launch_failed:{req_id}"
    return sum(str(item.get("dedup_key")).startswith(prefix) for item in items)


def _note_frontmatter(body: str) -> dict[str, Any]:
    """Parse YAML frontmatter from a persisted Bob Agent Note."""
    parts = body.split("---", 2)
    if len(parts) < 3:
        raise AssertionError(f"agent note missing YAML frontmatter: {body[:200]!r}")
    parsed = yaml.safe_load(parts[1]) or {}
    if not isinstance(parsed, dict):
        raise AssertionError(f"unexpected note frontmatter type: {parsed!r}")
    out: dict[str, Any] = {}
    for key, value in parsed.items():
        if isinstance(value, (datetime, date)):
            out[str(key)] = value.isoformat()
        else:
            out[str(key)] = value
    return out


def _note_snapshot(mixed: MixedSaseWorld, bead_id: str) -> dict[str, Any]:
    """Return persisted Bob Agent Note fields via `bob agents show` and frontmatter."""
    shown = mixed.bob().show_agent(bead_id)
    raw = dict(shown.raw)
    reason = raw.get("reason") or raw.get("state_reason")
    body = _agent_note_body(mixed, bead_id)
    frontmatter = _note_frontmatter(body)
    observed_at = raw.get("observed_at")
    ended_at = raw.get("ended_at")
    host_outcome = raw.get("host_outcome")
    gate_id = raw.get("gate_id") or shown.gate_id

    if frontmatter.get("state") != shown.state:
        raise AssertionError(
            f"frontmatter state {frontmatter.get('state')!r} != show {shown.state!r}"
        )
    if frontmatter.get("reason") != reason:
        raise AssertionError(
            f"frontmatter reason {frontmatter.get('reason')!r} != show {reason!r}"
        )
    if frontmatter.get("progress") != shown.progress:
        raise AssertionError(
            f"frontmatter progress {frontmatter.get('progress')!r} "
            f"!= show {shown.progress!r}"
        )
    if frontmatter.get("gate_id") != gate_id:
        raise AssertionError(
            f"frontmatter gate_id {frontmatter.get('gate_id')!r} != show {gate_id!r}"
        )
    if frontmatter.get("observed_at") != observed_at:
        raise AssertionError(
            f"frontmatter observed_at {frontmatter.get('observed_at')!r} "
            f"!= show {observed_at!r}"
        )
    if frontmatter.get("ended_at") != ended_at:
        raise AssertionError(
            f"frontmatter ended_at {frontmatter.get('ended_at')!r} != show {ended_at!r}"
        )
    if frontmatter.get("host_outcome") != host_outcome:
        raise AssertionError(
            f"frontmatter host_outcome {frontmatter.get('host_outcome')!r} "
            f"!= show {host_outcome!r}"
        )

    return {
        "state": shown.state,
        "reason": reason,
        "mode": shown.mode,
        "size": shown.size,
        "progress": shown.progress,
        "outcome": shown.outcome,
        "summary": shown.summary,
        "verify": shown.verify,
        "evidence": list(shown.evidence_items),
        "agent": shown.agent,
        "bead": shown.bead,
        "observed_at": observed_at,
        "ended_at": ended_at,
        "host_outcome": host_outcome,
        "gate_id": gate_id,
        "frontmatter": frontmatter,
        "body": body,
    }


def _assert_active_facts(note: dict[str, Any]) -> None:
    """Assert active states omit terminal completion facts in show & frontmatter."""
    if (
        note.get("ended_at") is not None
        or note["frontmatter"].get("ended_at") is not None
    ):
        raise AssertionError(f"active note unexpectedly carried ended_at: {note!r}")
    if (
        note.get("host_outcome") is not None
        or note["frontmatter"].get("host_outcome") is not None
    ):
        raise AssertionError(f"active note unexpectedly carried host_outcome: {note!r}")


class _LiveProcesses:
    """Manage live Python sleeper subprocesses for real project-claim liveness."""

    def __init__(self) -> None:
        self._procs: list[subprocess.Popen[bytes]] = []

    def spawn(self) -> int:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._procs.append(proc)
        return proc.pid

    def close(self) -> None:
        for proc in self._procs:
            if proc.poll() is None:
                proc.terminate()
        for proc in self._procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self._procs.clear()


def _claim_live_workspace(
    project_file: Path,
    *,
    workspace_num: int,
    pid: int,
    timestamp: str,
) -> None:
    from sase.running_field import claim_workspace

    result = claim_workspace(
        str(project_file),
        workspace_num,
        "ace-run",
        pid,
        cl_name=SASE_KEY,
        artifacts_timestamp=timestamp,
    )
    if not result.success:
        raise AssertionError(
            f"claim_workspace(#{workspace_num}, pid={pid}) failed: {result.error}"
        )


def _release_live_workspace(
    project_file: Path,
    *,
    workspace_num: int,
    workflow: str | None = "ace-run",
) -> None:
    from sase.running_field import get_claimed_workspaces, release_workspace

    target_workflow = workflow
    if target_workflow is None:
        for claim in get_claimed_workspaces(str(project_file)):
            if claim.workspace_num == workspace_num:
                target_workflow = claim.workflow
                break
        else:
            return
    result = release_workspace(str(project_file), workspace_num, target_workflow)
    if not result.success:
        raise AssertionError(
            f"release_workspace(#{workspace_num}, {target_workflow!r}) failed: "
            f"{result.error}"
        )


def _cli_show_bead(mixed: MixedSaseWorld, bead_id: str) -> dict[str, Any]:
    assert mixed.sase_root is not None
    proc = mixed.cli(
        "bead", "show", bead_id, "--format", "json", "--no-links", cwd=mixed.sase_root
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"`sase bead show {bead_id} --format json` failed: "
            f"{proc.stderr or proc.stdout}"
        )
    data = json.loads(proc.stdout)
    if isinstance(data, list):
        data = data[0]
    if isinstance(data, dict) and isinstance(data.get("issue"), dict):
        return data["issue"]
    if not isinstance(data, dict):
        raise AssertionError(
            f"unexpected `sase bead show --format json` output: {data!r}"
        )
    return data


def _materialize_turn(
    *,
    project_key: str,
    project_file: Path,
    workspace_dir: Path,
    agent_name: str,
    timestamp: str,
    state: Literal[
        "running",
        "unclaimed",
        "waiting",
        "needs_you",
        "gated",
        "monitored",
        "settled",
        "unsealed_completed",
        "plan_rejected",
        "failed",
        "finalizer_failed",
    ],
    workflow_name: str | None = None,
    agent_session: str | None = None,
    turn_kind: str | None = None,
    role_suffix: str | None = None,
    agent_session_role: str | None = None,
    extra_meta: dict[str, Any] | None = None,
    gate_id: str | None = None,
    notification_id: str | None = None,
    gate_kind: str | None = None,
    gate_state: str | None = None,
    agent_session_turn: dict[str, Any] | None = None,
    done_extra: dict[str, Any] | None = None,
    pid: int | None = None,
    live_claim: bool = False,
    workspace_num: int | None = None,
    monitor_id: str | None = None,
    monitor_state: str | None = None,
    monitor_stop_status: str | None = None,
    monitor_supervisor_identity: str | None = None,
    monitor_pgid: int | None = None,
    error_message: str | None = None,
    waiting_for: tuple[str, ...] = (),
    model: str = "opus",
    started_at: str = "2026-12-18T02:00:00+00:00",
) -> dict[str, Any]:
    """Create or update an indexed agent artifact directory using real SASE schema."""
    from sase.agent.host_completion import lookup as host_lookup
    from sase.core.agent_artifact_paths import canonical_agent_artifact_path
    from sase.core.process_identity import process_identity_token

    artifacts = Path(canonical_agent_artifact_path(project_key, "ace-run", timestamp))
    artifacts.mkdir(parents=True, exist_ok=True)
    _remove_lifecycle_markers(artifacts)
    (artifacts / "pending_question.json").unlink(missing_ok=True)

    now = datetime.now(UTC).timestamp()
    meta: dict[str, Any] = {
        "name": agent_name,
        "workflow_name": workflow_name or agent_session or agent_name,
        "model": model,
        "source_machine": "athena",
        "hostname": "athena",
        "started_at": started_at,
        "project_file": str(project_file),
        "workspace_dir": str(workspace_dir),
    }
    if agent_session:
        meta["agent_session"] = agent_session
    if turn_kind:
        meta["turn_kind"] = turn_kind
    if role_suffix:
        meta["role_suffix"] = role_suffix
    if agent_session_role:
        meta["agent_session_role"] = agent_session_role
    if gate_id:
        meta["gate_id"] = gate_id
    if notification_id:
        meta["gate_notification_id"] = notification_id
    if gate_kind:
        meta["gate_kind"] = gate_kind
    if gate_state:
        meta["gate_state"] = gate_state
    if pid is not None:
        meta["pid"] = pid
        meta["process_identity"] = process_identity_token(pid)
    if workspace_num is not None:
        meta["workspace_num"] = workspace_num
        meta["cl_name"] = SASE_KEY
    if agent_session_turn is not None:
        meta["agent_session_turn"] = agent_session_turn
    if extra_meta:
        meta.update(extra_meta)

    if state == "running":
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        if live_claim:
            if pid is None or workspace_num is None:
                raise AssertionError("live_claim requires both pid and workspace_num")
            if (artifacts / "running.json").exists():
                raise AssertionError("live_claim must not write synthetic running.json")
            _claim_live_workspace(
                project_file,
                workspace_num=workspace_num,
                pid=pid,
                timestamp=timestamp,
            )
        else:
            (artifacts / "running.json").write_text(
                json.dumps(
                    {"name": agent_name, "started_at": started_at}, sort_keys=True
                )
                + "\n",
                encoding="utf-8",
            )
    elif state == "unclaimed":
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
    elif state == "waiting":
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        (artifacts / "waiting.json").write_text(
            json.dumps(
                {
                    "name": agent_name,
                    "waiting_for": list(waiting_for),
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    elif state == "needs_you":
        gid = gate_id or f"gate-{timestamp}"
        meta["gate_id"] = gid
        if gate_kind == "question":
            notif = notification_id or f"notif-{gid}"
            meta["turn_kind"] = turn_kind or "gate"
            meta["agent_session_role"] = agent_session_role or "gate"
            meta["gate_kind"] = "question"
            meta["gate_state"] = gate_state or "pending"
            meta["gate_notification_id"] = notif
            meta["agent_session_turn"] = agent_session_turn or {
                "kind": "gate",
                "id": gid,
                "state": meta["gate_state"],
                "gate": {"kind": "question", "notification_id": notif},
            }
            (artifacts / "agent_meta.json").write_text(
                json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
            )
        else:
            (artifacts / "agent_meta.json").write_text(
                json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
            )
            (artifacts / "running.json").write_text(
                json.dumps(
                    {"name": agent_name, "started_at": started_at}, sort_keys=True
                )
                + "\n",
                encoding="utf-8",
            )
            (artifacts / ".sase_gate_pending").write_text(
                json.dumps({"gate_id": gid}), encoding="utf-8"
            )
    elif state == "gated":
        done: dict[str, Any] = {
            "outcome": "gated",
            "finished_at": now + 5.0,
            "model": model,
            "name": agent_name,
        }
        if workspace_num is not None:
            done["workspace_num"] = workspace_num
        if gate_kind == "question":
            gid = gate_id or f"gate-{timestamp}"
            notif = notification_id or f"notif-{gid}"
            resolved_gate_state = gate_state or "answered"
            meta["turn_kind"] = turn_kind or "gate"
            meta["agent_session_role"] = agent_session_role or "gate"
            meta["gate_id"] = gid
            meta["gate_kind"] = "question"
            meta["gate_state"] = resolved_gate_state
            meta["gate_notification_id"] = notif
            meta["agent_session_turn"] = agent_session_turn or {
                "kind": "gate",
                "id": gid,
                "state": resolved_gate_state,
                "gate": {"kind": "question", "notification_id": notif},
            }
            done.update(
                {
                    "gate_id": gid,
                    "gate_kind": "question",
                    "gate_state": resolved_gate_state,
                    "gate_notification_id": notif,
                    "agent_session_turn": meta["agent_session_turn"],
                }
            )
        if done_extra:
            done.update(done_extra)
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        (artifacts / "done.json").write_text(
            json.dumps(done, sort_keys=True) + "\n", encoding="utf-8"
        )
    elif state == "monitored":
        mid = monitor_id or f"mon-{timestamp}"
        mstate = monitor_state or "running"
        turn_block: dict[str, Any] = {"kind": "monitor", "id": mid, "state": mstate}
        if monitor_stop_status:
            turn_block["stop_status"] = monitor_stop_status
            meta["monitor_stop_status"] = monitor_stop_status
        meta["turn_kind"] = turn_kind or "monitor"
        meta["agent_session_role"] = agent_session_role or "monitor"
        meta["monitor_id"] = mid
        meta["monitor_state"] = mstate
        if monitor_supervisor_identity:
            meta["monitor_supervisor_identity"] = monitor_supervisor_identity
        if monitor_pgid is not None:
            meta["monitor_pgid"] = monitor_pgid
        meta["agent_session_turn"] = agent_session_turn or turn_block
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        if mstate in {"completed", "failed", "canceled", "stopped"}:
            done = {
                "outcome": "monitored",
                "finished_at": now + 5.0,
                "model": model,
                "name": agent_name,
                "monitor_id": mid,
                "monitor_state": mstate,
                "agent_session_turn": meta["agent_session_turn"],
            }
            if monitor_stop_status:
                done["status_label"] = monitor_stop_status
            if workspace_num is not None:
                done["workspace_num"] = workspace_num
            if done_extra:
                done.update(done_extra)
            (artifacts / "done.json").write_text(
                json.dumps(done, sort_keys=True) + "\n", encoding="utf-8"
            )
    elif state in {
        "settled",
        "unsealed_completed",
        "plan_rejected",
        "failed",
        "finalizer_failed",
    }:
        if state in {"settled", "finalizer_failed"}:
            finalizer_status = "failed" if state == "finalizer_failed" else "success"
            meta["finalizer_status"] = seal_finalizer_files(
                artifacts,
                run_id=f"e2e-plans-{timestamp}",
                finalizer_status=finalizer_status,
                started_at=now,
                allow_empty_failed_instances=True,
            )
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        outcome = {
            "settled": "completed",
            "unsealed_completed": "completed",
            "finalizer_failed": "completed",
            "plan_rejected": "plan_rejected",
            "failed": "failed",
        }[state]
        done = {
            "outcome": outcome,
            "finished_at": now + 5.0,
            "model": model,
            "name": agent_name,
        }
        if workspace_num is not None:
            done["workspace_num"] = workspace_num
        if error_message and state == "failed":
            done["error"] = error_message
        if done_extra:
            done.update(done_extra)
        (artifacts / "done.json").write_text(
            json.dumps(done, sort_keys=True) + "\n", encoding="utf-8"
        )
    else:
        raise AssertionError(f"unsupported turn state: {state!r}")

    upsert_agent_index_row(artifacts, context="plans e2e artifact index upsert")
    lookup_target = agent_session or agent_name
    completion = host_lookup(lookup_target)
    return {
        "agent_name": agent_name,
        "lookup_target": lookup_target,
        "artifacts_dir": str(artifacts),
        "timestamp": timestamp,
        "workspace_num": workspace_num,
        "pid": pid,
        "verdict": getattr(completion, "verdict", None),
        "outcome": getattr(completion, "outcome", None),
        "waiting": bool(getattr(completion, "waiting", False)),
        "latest_turn": getattr(completion, "latest_turn", None),
        "gate_id": meta.get("gate_id"),
        "notification_id": meta.get("gate_notification_id"),
    }


def _dispatch_plan_task(
    mixed: MixedSaseWorld,
    *,
    title: str,
    clock: _MonotonicClock,
    live_procs: _LiveProcesses | None = None,
    workspace_num: int = 7,
    block_id: str | None = None,
) -> dict[str, Any]:
    """Dispatch a recipe-armed `#agent` plan through real approval and launch."""
    from sase.bead.cli_work_task import launch_task_bead_work
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    assert mixed.vault is not None
    assert mixed.sase_root is not None
    assert mixed.sase_beads_dir is not None
    assert mixed.sase_op is not None

    note_path = mixed.vault / "areas" / "sase-lab.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    block_suffix = f" ^{block_id}" if block_id else ""
    line = f"- [ ] #task {title} #agent{block_suffix}\n  ```sase\n  #plan\n  ```\n"
    if note_path.exists():
        note_path.write_text(
            note_path.read_text(encoding="utf-8") + line,
            encoding="utf-8",
        )
    else:
        note_path.write_text(
            "---\n"
            'type: "[[project]]"\n'
            f"sase_project: {mixed.sase_name}\n"
            "---\n\n"
            f"# {mixed.sase_name}\n\n"
            f"{line}",
            encoding="utf-8",
        )

    t1 = mixed.tick()
    mixed.advance(61)
    t2 = mixed.tick()

    requests = mixed.requests()
    if len(requests) != 1:
        raise AssertionError(
            f"expected one plan request, got {len(requests)}: "
            f"ticks={(t1.to_json(), t2.to_json())} "
            f"note={note_path.read_text(encoding='utf-8')!r}"
        )
    req = requests[0]
    if req.mode != "plan":
        raise AssertionError(f"expected mode='plan', got {req.mode!r}")
    if req.destination.key != SASE_KEY:
        raise AssertionError(f"expected route {SASE_KEY}, got {req.destination}")
    if not req.gate_request_id or req.gate_state != "pending":
        raise AssertionError(f"expected pending LaunchApproval gate, got {req}")
    if mixed.submit_attempts:
        raise AssertionError(
            f"gate mode submitted before approval: {mixed.submit_attempts}"
        )

    outcome = mixed.answer_launch(req.gate_request_id)
    if outcome.status != "ok":
        raise AssertionError(f"launch gate answer failed: {outcome.to_json()}")
    mixed.tick()

    req = mixed.requests()[0]
    bead_id = str(req.bead_id or "")
    if not bead_id:
        raise AssertionError(f"expected drafted bead_id on request: {req}")

    _sync_sase_beads(mixed, "pull")
    with open_bead_project_for_beads_dir(mixed.sase_op.beads_dir) as proj:
        drafted = proj.show(bead_id)

    if drafted.task_type != "bob":
        raise AssertionError(f"expected task_type='bob', got {drafted.task_type!r}")
    if _enum_value(drafted.size) != "large":
        raise AssertionError(f"expected size='large', got {drafted.size!r}")
    if drafted.task_type_fields.get("mode") != "plan":
        raise AssertionError(
            "expected task_type_fields['mode']=='plan', "
            f"got {drafted.task_type_fields!r}"
        )
    if not drafted.close_requires_return:
        raise AssertionError("expected close_requires_return=True on bob plan bead")
    if not drafted.close_on_delegated_child:
        raise AssertionError("expected close_on_delegated_child=True on bob plan bead")

    for snippet in (
        "through `/sase_plan`",
        "PlanApproval or EpicApproval",
        "sase bead return <this-bob-bead-id>",
        "A child epic's close does not replace the sponsoring bead's return.",
    ):
        if snippet not in (drafted.description or ""):
            raise AssertionError(
                f"planning instructions missing {snippet!r} in bead description"
            )

    launch_buf = io.StringIO()
    with (
        _in_cwd(mixed.sase_root),
        _intercepted_spawn(projects_root_dir=_projects_root(mixed)) as spawned,
        open_bead_project_for_beads_dir(mixed.sase_op.beads_dir) as proj,
        contextlib.redirect_stdout(launch_buf),
    ):
        launch_task_bead_work(
            proj,
            bead_id,
            dry_run=False,
            yes=True,
            no_push=False,
            bead_context=mixed.sase_op,
        )

    if len(spawned) != 1:
        raise AssertionError(f"expected 1 planner spawn, got {len(spawned)}")
    planner_spawn = spawned[0]
    if "#plan" not in str(planner_spawn["prompt"]):
        raise AssertionError(
            f"expected #plan in planner spawn prompt: {planner_spawn['prompt'][:300]!r}"
        )
    if str(planner_spawn["agent_name"]) != bead_id:
        raise AssertionError(
            f"expected bound planner {bead_id!r}, got {planner_spawn['agent_name']!r}"
        )

    _sync_sase_beads(mixed, "push")
    with open_bead_project_for_beads_dir(mixed.sase_op.beads_dir) as proj:
        bound_issue = proj.show(bead_id)
    if (
        _enum_value(bound_issue.status) != "in_progress"
        or bound_issue.assignee != bead_id
    ):
        raise AssertionError(
            f"expected bound planner {bead_id} in_progress, "
            f"got status={bound_issue.status!r} assignee={bound_issue.assignee!r}"
        )

    planner_ts = clock.next_ts()
    planner_pid = live_procs.spawn() if live_procs is not None else None
    planner_turn = _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=bead_id,
        workflow_name=bead_id,
        timestamp=planner_ts,
        state="running",
        pid=planner_pid,
        workspace_num=workspace_num if planner_pid is not None else None,
        live_claim=planner_pid is not None,
        extra_meta={"plan": True, "role_suffix": "--plan"},
    )
    if planner_turn["verdict"] != "running":
        raise AssertionError(
            f"expected planner host_completion running, got {planner_turn!r}"
        )

    mixed.tick()
    launch_note = _note_snapshot(mixed, bead_id)
    if launch_note["mode"] != "plan":
        raise AssertionError(f"expected agent note mode='plan', got {launch_note!r}")
    if launch_note["size"] != "large":
        raise AssertionError(f"expected agent note size='large', got {launch_note!r}")
    if launch_note["agent"] != bead_id:
        raise AssertionError(
            f"expected agent note bound to {bead_id!r}, got {launch_note!r}"
        )
    if launch_note["state"] != "running":
        raise AssertionError(
            f"expected agent note state='running', got {launch_note!r}"
        )

    return {
        "request_id": req.request_id,
        "bead_id": bead_id,
        "planner_spawn": planner_spawn,
        "planner_turn": planner_turn,
        "drafted": _cli_show_bead(mixed, bead_id),
        "launch_note": launch_note,
    }


def _create_real_plan_gate(
    mixed: MixedSaseWorld,
    *,
    bead_id: str,
    planner_turn: dict[str, Any],
    plan_path: Path,
    clock: _MonotonicClock,
) -> dict[str, Any]:
    """Create a real PlanApproval or EpicApproval gate turn in the planner session."""
    from sase.agent.host_completion import lookup as host_lookup
    from sase.agent.names import find_named_agent
    from sase.axe.run_agent_exec_types import AgentExecContext, LoopState
    from sase.gate_turn.store import list_gate_turns
    from sase.plan_gate_turn.create import create_plan_gate_turn

    assert mixed.sase_root is not None

    planner_dir = Path(planner_turn["artifacts_dir"])
    planner_ts = str(planner_turn["timestamp"])
    output_path = str(planner_dir / "output.txt")
    ctx = AgentExecContext(
        cl_name=SASE_KEY,
        project_file=str(_sase_project_file(mixed)),
        workspace_dir=str(mixed.sase_root),
        output_path=output_path,
        workspace_num=0,
        timestamp=planner_ts,
        update_target="",
        project_name=SASE_KEY,
        is_home_mode=False,
        artifacts_dir=str(planner_dir),
        artifacts_timestamp=planner_ts,
        vcs_tag="#gh:sase-lab",
        agent_name=bead_id,
        agent_model="opus",
        agent_llm_provider="claude",
        agent_vcs_provider="github",
        agent_hidden=False,
        agent_meta={"name": bead_id, "workflow_name": bead_id, "plan": True},
        local_macros={},
        workflow_name=bead_id,
    )
    state = LoopState(
        current_prompt=f"Plan work for {bead_id}",
        current_role_suffix="--plan",
        current_artifacts_dir=str(planner_dir),
        loop_outcome="completed",
        sdd_spec_path=None,
        original_prompt=f"Plan work for {bead_id}",
    )

    gate_env = {
        "SASE_AGENT_NAME": bead_id,
        "SASE_ARTIFACTS_DIR": str(planner_dir),
        "SASE_AGENT_PROJECT_FILE": str(_sase_project_file(mixed)),
        "SASE_AGENT_CL_NAME": SASE_KEY,
    }
    prev_env = {key: os.environ.get(key) for key in gate_env}
    os.environ.update(gate_env)
    try:
        with _in_cwd(mixed.sase_root):
            creation = create_plan_gate_turn(
                str(plan_path),
                session_id=f"plan-session-{uuid.uuid4().hex[:8]}",
                ctx=ctx,
                state=state,
                agent_runtime="claude",
                allow_auto=False,
            )
    finally:
        for key, prev_val in prev_env.items():
            if prev_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev_val

    member_dir = Path(creation.record.artifacts_dir)
    clock.advance_past(member_dir.name)
    clock.advance_past(planner_ts)

    # Confirm find_named_agent, host_completion.lookup, and gate_turn.store agree.
    named = find_named_agent(bead_id, include_dead=True)
    if named is None:
        raise AssertionError(
            f"find_named_agent({bead_id!r}) missed promoted planner session"
        )
    gate_rows = [
        g
        for g in list_gate_turns(project=SASE_KEY)
        if g.gate_id == creation.gate.request_id
    ]
    if not gate_rows:
        raise AssertionError(
            f"list_gate_turns missing {creation.gate.request_id!r} for {SASE_KEY}"
        )
    completion = host_lookup(bead_id)
    if completion is None or completion.verdict != "needs_you":
        raise AssertionError(
            f"expected needs_you from host_completion.lookup({bead_id!r}), "
            f"got {completion!r}"
        )
    return {
        "gate_id": creation.gate.request_id,
        "notification_id": creation.gate.notification_id,
        "gate_kind": creation.gate.kind,
        "bundle_path": creation.gate.bundle_path,
        "record": creation.record,
        "member_dir": member_dir,
        "member_name": creation.record.member_agent_name,
    }


def _settle_plan_gate(
    mixed: MixedSaseWorld,
    *,
    gate_info: dict[str, Any],
    choice: str = "approve",
    choices: Sequence[str] | None = None,
    input_data: dict[str, Any] | None = None,
    feedback: str | None = None,
    creator_live: bool = True,
) -> dict[str, Any]:
    """Answer and settle a real PlanApproval / EpicApproval gate."""
    from sase.gate_turn.settlement import settle_gate_turn
    from sase.notification_gates.executor import execute_gate_selection

    assert mixed.sase_root is not None
    bundle_path = Path(gate_info["bundle_path"])
    spawned: list[dict[str, Any]] = []
    selected = list(choices) if choices is not None else [choice]

    def settle() -> tuple[Any, Any]:
        execution = execute_gate_selection(
            bundle_path,
            selected,
            input_data or {},
            feedback=feedback,
            source="test_host",
        )
        settled = settle_gate_turn(
            gate_info["record"],
            gate_state="answered",
            reason=f"e2e-{'+'.join(selected)}",
            creator_live=creator_live,
        )
        return execution, settled

    with _in_cwd(mixed.sase_root):
        if creator_live:
            execution, settled = settle()
        else:
            from unittest.mock import patch

            import sase.agent.launcher as launcher
            from sase.gate_turn import followup

            from e2e.real_sase_research import _intercepted_spawn

            with _intercepted_spawn(
                projects_root_dir=mixed.sase_home / "projects"
            ) as captured:
                with patch.object(
                    followup, "spawn_agent_subprocess", launcher.spawn_agent_subprocess
                ):
                    execution, settled = settle()
                spawned.extend(captured)
    return {
        "response": dict(execution.response),
        "gate_state": settled.gate_state,
        "followup_agent": settled.followup_agent,
        "followup_outcome": settled.followup_outcome,
        "followup_error": settled.followup_error,
        "spawned": spawned,
    }


def _research_yaml_block(research: Sequence[tuple[str, str]]) -> str:
    if not research:
        return ""
    lines = ["research:"]
    for ref, why in research:
        lines.append(f"  - ref: {ref}")
        lines.append(f"    why: {why}")
    return "\n".join(lines) + "\n"


def _tale_plan_markdown(
    title: str = "Deliver tale implementation",
    *,
    bead: str | None = None,
    goal: str = "Implement and verify the requested tale change",
    research: Sequence[tuple[str, str]] = (),
) -> str:
    bead_line = f"bead: {bead}\n" if bead else ""
    research_block = _research_yaml_block(research)
    return (
        "---\n"
        "tier: tale\n"
        f"title: {title}\n"
        f"goal: {goal}\n"
        f"{bead_line}"
        f"{research_block}"
        "size: small\n"
        "---\n"
        "# Plan\n\n"
        "Implement the change directly and record the return.\n"
    )


def _epic_plan_markdown(
    *,
    parent_bead: str,
    title: str = "Deliver epic implementation",
    goal: str = "Deliver the requested feature in two phases",
    research: Sequence[tuple[str, str]] = (),
) -> str:
    research_block = _research_yaml_block(research)
    return (
        "---\n"
        "tier: epic\n"
        f"title: {title}\n"
        f"goal: {goal}\n"
        f"parent_bead: {parent_bead}\n"
        f"{research_block}"
        "phases:\n"
        "  - id: first\n"
        "    title: Build core module\n"
        "    depends_on: []\n"
        '    description: "first: implement and verify the first slice."\n'
        "    size: small\n"
        "  - id: second\n"
        "    title: Integrate and verify slice\n"
        "    depends_on: [first]\n"
        '    description: "second: integrate and verify the second slice."\n'
        "    size: small\n"
        "---\n"
        "# Plan\n\n"
        "Deliver both ordered slices under the sponsoring bead.\n"
    )


def _create_child_epic_via_source(
    mixed: MixedSaseWorld,
    *,
    parent_bead: str,
    filename: str = "epic_plan.md",
    title: str = "Deliver epic implementation",
    goal: str = "Deliver the requested feature in two phases",
    research: Sequence[tuple[str, str]] = (),
) -> dict[str, Any]:
    """Create the real child epic and two real phases via SASE's work_from_plan_file."""
    from sase.bead.cli_work_from_plan import work_from_plan_file
    from sase.bead.store_locator import open_bead_project_for_beads_dir
    from sase.bead.work import build_epic_work_plan_from_beads_dir

    assert mixed.sase_root is not None
    assert mixed.sase_op is not None

    plan_path = mixed.root / "plans_staging" / filename
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(
        _epic_plan_markdown(
            parent_bead=parent_bead,
            title=title,
            goal=goal,
            research=research,
        ),
        encoding="utf-8",
    )

    work_buf = io.StringIO()
    with (
        _in_cwd(mixed.sase_root),
        _intercepted_spawn(projects_root_dir=_projects_root(mixed)) as spawns,
        contextlib.redirect_stdout(work_buf),
    ):
        work_result = work_from_plan_file(
            str(plan_path),
            dry_run=False,
            yes=True,
            no_push=False,
            yes_to_all=True,
            render=False,
            expect_prompt_snapshot=False,
        )

    _sync_sase_beads(mixed, "push")
    epic_id = str(work_result.epic_id)
    phase_ids = tuple(str(pid) for pid in work_result.phase_bead_ids)
    if len(phase_ids) != 2:
        raise AssertionError(f"expected 2 created phases, got {phase_ids!r}")

    work_plan = build_epic_work_plan_from_beads_dir(mixed.sase_op.beads_dir, epic_id)
    with open_bead_project_for_beads_dir(mixed.sase_op.beads_dir) as proj:
        epic_issue = proj.show(epic_id)

    if epic_issue.parent_id != parent_bead:
        raise AssertionError(
            f"expected child epic parent_id={parent_bead!r}, "
            f"got {epic_issue.parent_id!r}"
        )
    if _enum_value(epic_issue.tier) != "epic":
        raise AssertionError(f"expected tier='epic', got {epic_issue.tier!r}")
    if len(work_plan.phase_bead_ids) != 2:
        raise AssertionError(f"expected 2 phases in EpicWorkPlan: {work_plan}")

    return {
        "plan_path": str(work_result.archived_plan_path),
        "epic_id": epic_id,
        "phase_ids": list(phase_ids),
        "phase_agent_names": [
            assignment.agent_name for wave in work_plan.waves for assignment in wave
        ],
        "land_agent_name": work_plan.land_agent_name,
        "spawns": spawns,
    }


def _record_return(
    mixed: MixedSaseWorld,
    *,
    bead_id: str,
    summary: str,
    verify: str,
    evidence: tuple[str, ...] = (),
    no_evidence: str | None = None,
) -> None:
    assert mixed.sase_root is not None
    cmd = ["sase", "bead", "return", bead_id, "-o", "done", "-s", summary, "-v", verify]
    for item in evidence:
        cmd.extend(["-e", item])
    if not evidence and no_evidence is not None:
        cmd.extend(["--no-evidence", no_evidence])
    proc = mixed._run(cmd, cwd=mixed.sase_root)
    if proc.returncode != 0:
        raise AssertionError(f"sase bead return failed: {proc.stderr or proc.stdout}")
    _sync_sase_beads(mixed, "push")


def _close_bead(
    mixed: MixedSaseWorld,
    bead_id: str,
    *,
    resolution: str | None = None,
    reason: str | None = None,
    force: bool = False,
) -> None:
    assert mixed.sase_root is not None
    cmd = ["sase", "bead", "close", bead_id]
    if resolution:
        cmd.extend(["-R", resolution])
    if reason:
        cmd.extend(["--reason", reason])
    if force:
        cmd.append("--force")
    proc = mixed._run(cmd, cwd=mixed.sase_root)
    if proc.returncode != 0:
        raise AssertionError(f"sase bead close failed: {proc.stderr or proc.stdout}")
    _sync_sase_beads(mixed, "push")


def run_tale_delivery_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove recipe-armed plan launch, PlanApproval, `--code`, and Review."""
    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    project_file = _sase_project_file(mixed)
    live = _LiveProcesses()
    try:
        launched = _dispatch_plan_task(
            mixed,
            title="Ship tale config fix",
            clock=clock,
            live_procs=live,
            workspace_num=7,
        )
        bead_id = launched["bead_id"]
        req_id = launched["request_id"]
        _assert_active_facts(launched["launch_note"])

        tale_plan = mixed.root / "plans_staging" / "tale_plan.md"
        tale_plan.parent.mkdir(parents=True, exist_ok=True)
        tale_plan.write_text(
            _tale_plan_markdown("Ship tale config fix"), encoding="utf-8"
        )

        # 1. Pending PlanApproval gate -> Needs you (plan approval), zero early Review.
        gate_info = _create_real_plan_gate(
            mixed,
            bead_id=bead_id,
            planner_turn=launched["planner_turn"],
            plan_path=tale_plan,
            clock=clock,
        )
        mixed.tick()
        gate_note = _note_snapshot(mixed, bead_id)
        if (
            gate_note["state"] != "needs_you"
            or gate_note["reason"] != "plan approval"
            or gate_note["gate_id"] != gate_info["notification_id"]
        ):
            raise AssertionError(
                f"expected Needs you (plan approval) with gate_id, got {gate_note!r}"
            )
        _assert_active_facts(gate_note)

        # 2. Detached approval -> capture exactly one `--code` spawn; poll Queued first.
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=bead_id,
            workflow_name=bead_id,
            agent_session=bead_id,
            timestamp=launched["planner_turn"]["timestamp"],
            state="gated",
            extra_meta={"plan": True, "role_suffix": "--plan"},
        )
        settle_result = _settle_plan_gate(
            mixed, gate_info=gate_info, choice="approve", creator_live=False
        )
        _release_live_workspace(project_file, workspace_num=7, workflow=None)
        coder_name = f"{bead_id}--code"
        if len(settle_result["spawned"]) != 1:
            raise AssertionError(
                f"expected 1 coder launch, got {settle_result['spawned']!r}"
            )
        spawned_name = settle_result["spawned"][0]["agent_name"]
        if spawned_name != coder_name:
            raise AssertionError(
                f"expected intercepted coder {coder_name!r}, got {spawned_name!r}"
            )
        mixed.tick()
        queued_after_answer = _note_snapshot(mixed, bead_id)
        if (
            queued_after_answer["state"] != "queued"
            or queued_after_answer["reason"]
            or queued_after_answer["gate_id"] is not None
        ):
            raise AssertionError(
                "expected Queued without gate_id after answer, "
                f"got {queued_after_answer!r}"
            )
        _assert_active_facts(queued_after_answer)

        # 2b. Queued coder (`waiting.json`) keeps Queued before live claim starts.
        coder_ts = clock.next_ts()
        coder_waiting = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=coder_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="code",
            role_suffix="--code",
            agent_session_role="code",
            timestamp=coder_ts,
            state="waiting",
        )
        if not coder_waiting["waiting"]:
            raise AssertionError(
                f"expected waiting=True for queued coder, got {coder_waiting!r}"
            )
        mixed.tick()
        queued_coder_note = _note_snapshot(mixed, bead_id)
        if queued_coder_note["state"] != "queued" or queued_coder_note["reason"]:
            raise AssertionError(
                f"expected Queued during waiting coder, got {queued_coder_note!r}"
            )
        _assert_active_facts(queued_coder_note)

        # 2c. Live coder proved via real project claim (no synthetic `running.json`).
        coder_pid = live.spawn()
        coder_running = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=coder_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="code",
            role_suffix="--code",
            agent_session_role="code",
            timestamp=coder_ts,
            state="running",
            pid=coder_pid,
            workspace_num=8,
            live_claim=True,
        )
        if (Path(coder_running["artifacts_dir"]) / "running.json").exists():
            raise AssertionError("live coder claim unexpectedly wrote running.json")
        if (
            coder_running["verdict"] != "running"
            or coder_running["latest_turn"] != coder_name
        ):
            raise AssertionError(
                f"expected running {coder_name} verdict, got {coder_running!r}"
            )

        mixed.tick()
        running_note = _note_snapshot(mixed, bead_id)
        if running_note["state"] != "running":
            raise AssertionError(
                f"expected Running after tale approval, got {running_note!r}"
            )
        _assert_active_facts(running_note)

        # 3. Record return without closing -> still Running (not Review).
        _record_return(
            mixed,
            bead_id=bead_id,
            summary="Updated config defaults cleanly",
            verify="Run just check in repo",
            evidence=("1234567",),
        )
        mixed.tick()
        after_return_note = _note_snapshot(mixed, bead_id)
        if after_return_note["state"] != "running":
            raise AssertionError(
                f"return alone without close+settled must not Review: "
                f"{after_return_note!r}"
            )
        _assert_active_facts(after_return_note)

        # 4. Close done with unsealed done.json (not settled) -> still not Review.
        _close_bead(mixed, bead_id)
        _release_live_workspace(project_file, workspace_num=8)
        unsealed = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=coder_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="code",
            role_suffix="--code",
            agent_session_role="code",
            timestamp=coder_running["timestamp"],
            state="unsealed_completed",
        )
        if unsealed["verdict"] == "settled":
            raise AssertionError(f"unsealed done unexpectedly settled: {unsealed!r}")
        mixed.tick()
        unsealed_note = _note_snapshot(mixed, bead_id)
        if unsealed_note["state"] == "review":
            raise AssertionError(
                "done close without settled host completion must not Review: "
                f"{unsealed_note!r}"
            )

        # 5. Seal coder completion (`settled`) -> transitions to Review with return.
        coder_settled = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=coder_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="code",
            role_suffix="--code",
            agent_session_role="code",
            timestamp=coder_running["timestamp"],
            state="settled",
        )
        if coder_settled["verdict"] != "settled":
            raise AssertionError(f"expected settled verdict, got {coder_settled!r}")
        mixed.tick()
        review_note = _note_snapshot(mixed, bead_id)
        if review_note["state"] != "review":
            raise AssertionError(
                f"expected Review after settled tale, got {review_note!r}"
            )
        if (
            review_note["ended_at"] is None
            or review_note["host_outcome"] != "completed"
        ):
            raise AssertionError(
                "expected persisted terminal completion facts on Review: "
                f"{review_note!r}"
            )
        if review_note["outcome"] != "done" or review_note["evidence"] != ["1234567"]:
            raise AssertionError(
                f"expected persisted return evidence in note: {review_note!r}"
            )
        from sase.bead.store_locator import open_bead_project_for_beads_dir

        assert mixed.sase_op is not None
        with open_bead_project_for_beads_dir(mixed.sase_op.beads_dir) as proj:
            children = proj.get_epic_children(bead_id)
        if children:
            raise AssertionError(
                f"approved tale must have no child epic, found {children!r}"
            )
        ledger_row = next(row for row in mixed.requests() if row.request_id == req_id)
        trips = _research_trips(mixed)
        if any(trips.values()):
            raise AssertionError(f"unexpected trips: {trips!r}")

        return (
            {
                "scenario": "tale_delivery",
                "bead_id": bead_id,
                "drafted": launched["drafted"],
                "gate_id": gate_info["gate_id"],
                "gate_kind": gate_info["gate_kind"],
                "gate_note": gate_note,
                "settle_selected": settle_result["response"].get("selected_option_ids"),
                "spawned_agents": [
                    item["agent_name"] for item in settle_result["spawned"]
                ],
                "queued_after_answer": queued_after_answer,
                "queued_coder_note": queued_coder_note,
                "running_note": running_note,
                "after_return_note": after_return_note,
                "unsealed_note": unsealed_note,
                "review_note": review_note,
                "ledger_state": ledger_row.state.value,
                "trips": trips,
            },
            mixed,
        )
    finally:
        live.close()


def run_plan_rejected_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove `plan_rejected` maps to Failed (`plan rejected`) with notification."""
    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    live = _LiveProcesses()
    try:
        launched = _dispatch_plan_task(
            mixed,
            title="Attempt rejected plan",
            clock=clock,
            live_procs=live,
            workspace_num=7,
        )
        bead_id = launched["bead_id"]
        req_id = launched["request_id"]

        plan_path = mixed.root / "plans_staging" / "rejected_plan.md"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(
            _tale_plan_markdown("Attempt rejected plan"), encoding="utf-8"
        )

        gate_info = _create_real_plan_gate(
            mixed,
            bead_id=bead_id,
            planner_turn=launched["planner_turn"],
            plan_path=plan_path,
            clock=clock,
        )
        mixed.tick()
        pending_note = _note_snapshot(mixed, bead_id)
        if (
            pending_note["state"] != "needs_you"
            or pending_note["reason"] != "plan approval"
        ):
            raise AssertionError(
                f"expected pending Needs you before rejection, got {pending_note!r}"
            )
        _assert_active_facts(pending_note)

        _settle_plan_gate(mixed, gate_info=gate_info, choice="reject")
        _release_live_workspace(
            _sase_project_file(mixed), workspace_num=7, workflow=None
        )
        from sase.agent.host_completion import lookup as host_lookup

        rejected_completion = host_lookup(bead_id)
        if (
            rejected_completion is None
            or rejected_completion.verdict != "failed"
            or rejected_completion.outcome != "plan_rejected"
        ):
            raise AssertionError(
                "expected the settled gate itself to prove failed/plan_rejected, "
                f"got {rejected_completion!r}"
            )

        mixed.tick()
        failed_note = _note_snapshot(mixed, bead_id)
        if failed_note["state"] != "failed" or failed_note["reason"] != "plan rejected":
            raise AssertionError(
                f"expected Failed (plan rejected), got {failed_note!r}"
            )
        if failed_note["ended_at"] is None or failed_note["host_outcome"] != "failed":
            raise AssertionError(
                f"expected terminal failed facts on rejection: {failed_note!r}"
            )
        failure_notifications = _failure_notification_count(
            mixed, req_id, reason="plan rejected"
        )
        trips = _research_trips(mixed)
        if any(trips.values()):
            raise AssertionError(f"unexpected trips: {trips!r}")

        return (
            {
                "scenario": "plan_rejected",
                "bead_id": bead_id,
                "pending_note": pending_note,
                "failed_note": failed_note,
                "failure_notifications": failure_notifications,
                "trips": trips,
            },
            mixed,
        )
    finally:
        live.close()


def run_epic_delivery_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove EpicApproval, 2-phase progress, waiting land, and parent close."""
    from sase.agent.host_completion import lookup as host_lookup

    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    project_file = _sase_project_file(mixed)
    live = _LiveProcesses()
    try:
        launched = _dispatch_plan_task(
            mixed,
            title="Ship delegated epic",
            clock=clock,
            live_procs=live,
            workspace_num=7,
        )
        bead_id = launched["bead_id"]
        req_id = launched["request_id"]
        _assert_active_facts(launched["launch_note"])

        epic_gate_plan = mixed.root / "plans_staging" / "epic_gate_preview.md"
        epic_gate_plan.parent.mkdir(parents=True, exist_ok=True)
        epic_gate_plan.write_text(
            _epic_plan_markdown(parent_bead=bead_id, title="Ship delegated epic"),
            encoding="utf-8",
        )

        # 1. Pending EpicApproval -> Needs you (plan approval) with real gate_id.
        gate_info = _create_real_plan_gate(
            mixed,
            bead_id=bead_id,
            planner_turn=launched["planner_turn"],
            plan_path=epic_gate_plan,
            clock=clock,
        )
        if gate_info["gate_kind"] != "epic_plan":
            raise AssertionError(f"expected epic_plan gate kind, got {gate_info!r}")
        mixed.tick()
        epic_gate_note = _note_snapshot(mixed, bead_id)
        if (
            epic_gate_note["state"] != "needs_you"
            or epic_gate_note["reason"] != "plan approval"
            or epic_gate_note["gate_id"] != gate_info["notification_id"]
        ):
            raise AssertionError(
                f"expected Needs you (plan approval) with gate_id: {epic_gate_note!r}"
            )
        _assert_active_facts(epic_gate_note)

        # 2. Approve EpicApproval (skipping real daemon) and create epic via source.
        _settle_plan_gate(
            mixed,
            gate_info=gate_info,
            choice="approve",
            input_data={"epic_launch_mode": "skip"},
        )
        mixed.tick()
        epic_answer_note = _note_snapshot(mixed, bead_id)
        if (
            epic_answer_note["state"] != "queued"
            or epic_answer_note["reason"]
            or epic_answer_note["gate_id"] is not None
        ):
            raise AssertionError(
                "expected Queued without gate_id after EpicApproval: "
                f"{epic_answer_note!r}"
            )
        _assert_active_facts(epic_answer_note)
        _release_live_workspace(project_file, workspace_num=7, workflow=None)
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=bead_id,
            workflow_name=bead_id,
            agent_session=bead_id,
            timestamp=launched["planner_turn"]["timestamp"],
            state="gated",
            extra_meta={"plan": True, "role_suffix": "--plan"},
        )
        created = _create_child_epic_via_source(
            mixed,
            parent_bead=bead_id,
            filename="epic_delivery.md",
            title="Ship delegated epic",
        )
        epic_id = created["epic_id"]
        phase_1_id, phase_2_id = created["phase_ids"]
        land_name = created["land_agent_name"]
        if land_name != f"{epic_id}.land":
            raise AssertionError(f"expected {epic_id}.land, got {land_name!r}")

        # The child graph can arrive before any phase workspace or worker record.
        mixed.tick()
        child_sync_note = _note_snapshot(mixed, bead_id)
        if (
            child_sync_note["state"] != "queued"
            or child_sync_note["progress"] != "Epic · 0/2"
            or child_sync_note["reason"]
        ):
            raise AssertionError(
                f"expected queued child progress before workers: {child_sync_note!r}"
            )
        _assert_active_facts(child_sync_note)

        # Exercise an indexed monitor with real monitor_id, monitor_state, and
        # `monitored` done data (`EPIC CREATED`).
        monitor_name = f"{bead_id}--monitor"
        monitor_ts = clock.next_ts()
        monitor_turn = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=monitor_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="monitor",
            role_suffix="--monitor",
            agent_session_role="monitor",
            timestamp=monitor_ts,
            state="monitored",
            monitor_id="mon-epic-1",
            monitor_state="running",
        )
        if (
            monitor_turn["verdict"] != "unknown"
            or not monitor_turn["waiting"]
            or monitor_turn["latest_turn"] != monitor_name
        ):
            raise AssertionError(
                f"expected indexed running monitor turn, got {monitor_turn!r}"
            )
        mixed.tick()
        monitor_wait_note = _note_snapshot(mixed, bead_id)
        if (
            monitor_wait_note["state"] != "queued"
            or monitor_wait_note["progress"] != "Epic · 0/2"
            or monitor_wait_note["reason"]
        ):
            raise AssertionError(
                "expected running monitor to keep queued child progress, got "
                f"{monitor_wait_note!r}"
            )
        _assert_active_facts(monitor_wait_note)

        monitor_completed = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=monitor_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="monitor",
            role_suffix="--monitor",
            agent_session_role="monitor",
            timestamp=monitor_ts,
            state="monitored",
            monitor_id="mon-epic-1",
            monitor_state="completed",
            monitor_stop_status="EPIC CREATED",
            monitor_supervisor_identity="sup:1",
            monitor_pgid=1234,
        )
        if (
            monitor_completed["verdict"] != "unknown"
            or not monitor_completed["waiting"]
            or monitor_completed["outcome"] != "monitored"
        ):
            raise AssertionError(
                f"expected completed monitored verdict, got {monitor_completed!r}"
            )
        mixed.tick()
        monitor_completed_note = _note_snapshot(mixed, bead_id)
        if (
            monitor_completed_note["state"] != "queued"
            or monitor_completed_note["progress"] != "Epic · 0/2"
            or monitor_completed_note["reason"]
        ):
            raise AssertionError(
                "expected completed EPIC CREATED monitor to stay queued 0/2: "
                f"{monitor_completed_note!r}"
            )
        _assert_active_facts(monitor_completed_note)

        # 3. 0/2 with phase 1 live claim (no running.json) and land waiting -> Running.
        p1_ts = clock.next_ts()
        p1_pid = live.spawn()
        p1_running = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=phase_1_id,
            workflow_name=phase_1_id,
            agent_session=phase_1_id,
            timestamp=p1_ts,
            state="running",
            pid=p1_pid,
            workspace_num=8,
            live_claim=True,
        )
        if (Path(p1_running["artifacts_dir"]) / "running.json").exists():
            raise AssertionError("live phase 1 claim unexpectedly wrote running.json")
        land_ts = clock.next_ts()
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=land_name,
            workflow_name=land_name,
            agent_session=land_name,
            timestamp=land_ts,
            state="waiting",
            waiting_for=(phase_1_id, phase_2_id),
        )
        mixed.tick()
        progress_0 = _note_snapshot(mixed, bead_id)
        if progress_0["state"] != "running" or progress_0["progress"] != "Epic · 0/2":
            raise AssertionError(f"expected Running Epic · 0/2, got {progress_0!r}")
        _assert_active_facts(progress_0)

        # 4. Phase 1 real question gate (`needs_you`), inconclusive poll preserving
        # observed_at & gate_id, then answer -> Queued without gate_id.
        _release_live_workspace(project_file, workspace_num=8)
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=phase_1_id,
            workflow_name=phase_1_id,
            agent_session=phase_1_id,
            timestamp=p1_ts,
            state="unclaimed",
        )
        p1_gate_ts = clock.next_ts()
        p1_gate_id = f"phase-gate-{p1_gate_ts}"
        p1_notif_id = f"notif-phase-{p1_gate_ts}"
        p1_gate_turn = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=f"{phase_1_id}--gate",
            workflow_name=phase_1_id,
            agent_session=phase_1_id,
            timestamp=p1_gate_ts,
            state="needs_you",
            gate_kind="question",
            gate_id=p1_gate_id,
            notification_id=p1_notif_id,
        )
        p1_gate_dir = Path(p1_gate_turn["artifacts_dir"])
        if (p1_gate_dir / "running.json").exists() or (
            p1_gate_dir / ".sase_gate_pending"
        ).exists():
            raise AssertionError(
                "real question gate unexpectedly wrote running.json or "
                ".sase_gate_pending"
            )
        mixed.tick()
        phase_gate_note = _note_snapshot(mixed, bead_id)
        if (
            phase_gate_note["state"] != "needs_you"
            or phase_gate_note["reason"] != "waiting"
            or phase_gate_note["progress"] != "Epic · 0/2"
            or phase_gate_note["gate_id"] != p1_notif_id
        ):
            raise AssertionError(
                f"expected phase Needs you with gate_id: {phase_gate_note!r}"
            )
        _assert_active_facts(phase_gate_note)

        # Inconclusive poll on phase 1 must preserve needs_you, gate_id, observed_at.
        p1_meta_path = p1_gate_dir / "agent_meta.json"
        saved_p1_meta = p1_meta_path.read_text(encoding="utf-8")
        try:
            p1_meta_path.write_text("{corrupt", encoding="utf-8")
            mixed.advance(30)
            mixed.tick()
            phase_gate_inconclusive_note = _note_snapshot(mixed, bead_id)
            inconclusive = host_lookup(phase_1_id)
            if (
                inconclusive is None
                or inconclusive.verdict != "unknown"
                or inconclusive.waiting
                or inconclusive.outcome is not None
            ):
                raise AssertionError(
                    "expected bare inconclusive lookup for corrupt phase meta, "
                    f"got {inconclusive!r}"
                )
        finally:
            p1_meta_path.write_text(saved_p1_meta, encoding="utf-8")
            upsert_agent_index_row(
                p1_gate_dir, context="restore phase 1 gate index row"
            )

        if (
            phase_gate_inconclusive_note["state"] != "needs_you"
            or phase_gate_inconclusive_note["reason"] != "waiting"
            or phase_gate_inconclusive_note["progress"] != "Epic · 0/2"
            or phase_gate_inconclusive_note["gate_id"] != p1_notif_id
            or phase_gate_inconclusive_note["observed_at"]
            != phase_gate_note["observed_at"]
        ):
            raise AssertionError(
                "inconclusive phase poll altered Needs you / gate_id / observed_at: "
                f"before={phase_gate_note!r} after={phase_gate_inconclusive_note!r}"
            )
        _assert_active_facts(phase_gate_inconclusive_note)

        # Answer phase 1 question -> clears gate_id and transitions to Queued.
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=f"{phase_1_id}--gate",
            workflow_name=phase_1_id,
            agent_session=phase_1_id,
            timestamp=p1_gate_ts,
            state="gated",
            gate_kind="question",
            gate_id=p1_gate_id,
            notification_id=p1_notif_id,
            gate_state="answered",
        )
        mixed.tick()
        phase_gate_answered_note = _note_snapshot(mixed, bead_id)
        if (
            phase_gate_answered_note["state"] != "queued"
            or phase_gate_answered_note["reason"]
            or phase_gate_answered_note["gate_id"] is not None
            or phase_gate_answered_note["progress"] != "Epic · 0/2"
        ):
            raise AssertionError(
                "expected Queued without gate_id after phase answer: "
                f"{phase_gate_answered_note!r}"
            )
        _assert_active_facts(phase_gate_answered_note)

        # 5. Phase 1 closes done, phase 2 runs live -> Running (`Epic · 1/2`).
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=phase_1_id,
            workflow_name=phase_1_id,
            agent_session=phase_1_id,
            timestamp=clock.next_ts(),
            state="settled",
        )
        _close_bead(mixed, phase_1_id)
        p2_ts = clock.next_ts()
        p2_pid = live.spawn()
        p2_running = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=phase_2_id,
            workflow_name=phase_2_id,
            agent_session=phase_2_id,
            timestamp=p2_ts,
            state="running",
            pid=p2_pid,
            workspace_num=9,
            live_claim=True,
        )
        if (Path(p2_running["artifacts_dir"]) / "running.json").exists():
            raise AssertionError("live phase 2 claim unexpectedly wrote running.json")
        mixed.tick()
        progress_1 = _note_snapshot(mixed, bead_id)
        if progress_1["state"] != "running" or progress_1["progress"] != "Epic · 1/2":
            raise AssertionError(f"expected Running Epic · 1/2, got {progress_1!r}")
        _assert_active_facts(progress_1)

        # 6. Phase 2 closes done, land still waiting -> Running (`Epic · 2/2`).
        _release_live_workspace(project_file, workspace_num=9)
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=phase_2_id,
            workflow_name=phase_2_id,
            agent_session=phase_2_id,
            timestamp=clock.next_ts(),
            state="settled",
        )
        _close_bead(mixed, phase_2_id)
        mixed.tick()
        progress_2 = _note_snapshot(mixed, bead_id)
        if progress_2["state"] != "running" or progress_2["progress"] != "Epic · 2/2":
            raise AssertionError(
                f"expected Running Epic · 2/2 with waiting land, got {progress_2!r}"
            )
        _assert_active_facts(progress_2)

        # 7. Land real question gate keeps `Epic · 2/2`, shows Needs you (`waiting`).
        land_gate_ts = clock.next_ts()
        land_gate_id = f"land-gate-{land_gate_ts}"
        land_notif_id = f"notif-land-{land_gate_ts}"
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=f"{land_name}--gate",
            workflow_name=land_name,
            agent_session=land_name,
            timestamp=land_gate_ts,
            state="needs_you",
            gate_kind="question",
            gate_id=land_gate_id,
            notification_id=land_notif_id,
        )
        mixed.tick()
        land_gate_note = _note_snapshot(mixed, bead_id)
        if (
            land_gate_note["state"] != "needs_you"
            or land_gate_note["reason"] != "waiting"
            or land_gate_note["progress"] != "Epic · 2/2"
            or land_gate_note["gate_id"] != land_notif_id
        ):
            raise AssertionError(
                f"expected land Needs you with gate_id: {land_gate_note!r}"
            )
        _assert_active_facts(land_gate_note)

        # 8. Answer land gate & resume running live; record return BEFORE closing epic.
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=f"{land_name}--gate",
            workflow_name=land_name,
            agent_session=land_name,
            timestamp=land_gate_ts,
            state="gated",
            gate_kind="question",
            gate_id=land_gate_id,
            notification_id=land_notif_id,
            gate_state="answered",
        )
        from sase.running_field import get_first_available_workspace

        land_ws = get_first_available_workspace(str(project_file))
        land_run_ts = clock.next_ts()
        land_pid = live.spawn()
        land_running = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=land_name,
            workflow_name=land_name,
            agent_session=land_name,
            timestamp=land_run_ts,
            state="running",
            pid=land_pid,
            workspace_num=land_ws,
            live_claim=True,
        )
        if (Path(land_running["artifacts_dir"]) / "running.json").exists():
            raise AssertionError("live land claim unexpectedly wrote running.json")
        _record_return(
            mixed,
            bead_id=bead_id,
            summary="Landed both epic phases cleanly",
            verify="Run just check and verify child commits",
            evidence=("def5678",),
        )
        parent_before_child_close = _cli_show_bead(mixed, bead_id)
        if parent_before_child_close["status"] == "closed":
            raise AssertionError("parent closed before child epic closed")

        # Close ONLY the child epic; never touch/close the fixture parent separately.
        _close_bead(mixed, epic_id)

        # 9. Reopen store in a separate MixedSaseWorld and inspect via CLI & API.
        from sase.bead.store_locator import open_bead_project_for_beads_dir

        reopened = MixedSaseWorld(mixed.root, mixed.bob_bin)
        try:
            reopened.reopen_mixed()
            assert reopened.beads is not None
            assert reopened.sase_op is not None
            reopened_parent = reopened.beads.bead(SASE_KEY, bead_id)
            reopened_epic = reopened.beads.bead(SASE_KEY, epic_id)
            with open_bead_project_for_beads_dir(reopened.sase_op.beads_dir) as proj:
                reopened_parent_issue = proj.show(bead_id)
        finally:
            reopened.close()

        if reopened_epic is None or not reopened_epic.closed_done:
            raise AssertionError(
                f"expected reopened child epic {epic_id} closed done, got "
                f"{reopened_epic!r}"
            )
        if reopened_parent is None or not reopened_parent.closed_done:
            raise AssertionError(
                f"expected child close to auto-close {bead_id} done, "
                f"got {reopened_parent!r}"
            )
        if reopened_parent_issue.close_reason != "delegated work landed":
            raise AssertionError(
                "expected close_reason='delegated work landed', "
                f"got {reopened_parent_issue.close_reason!r}"
            )

        cli_parent_after_cascade = _cli_show_bead(mixed, bead_id)
        if (
            cli_parent_after_cascade.get("status") != "closed"
            or cli_parent_after_cascade.get("resolution") != "done"
            or cli_parent_after_cascade.get("close_reason") != "delegated work landed"
        ):
            raise AssertionError(
                f"CLI store check failed after cascade: {cli_parent_after_cascade!r}"
            )

        # 10. While land runs (`not settled`), harvest keeps Running (`Epic · 2/2`).
        mixed.tick()
        before_land_settled = _note_snapshot(mixed, bead_id)
        if (
            before_land_settled["state"] != "running"
            or before_land_settled["progress"] != "Epic · 2/2"
            or before_land_settled["gate_id"] is not None
        ):
            raise AssertionError(
                "expected Running without gate_id until land settles: "
                f"{before_land_settled!r}"
            )
        _assert_active_facts(before_land_settled)

        # 11. Settle `<epic_id>.land` -> transitions to Review, keeping `Epic · 2/2`.
        _release_live_workspace(project_file, workspace_num=land_ws)
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=land_name,
            workflow_name=land_name,
            agent_session=land_name,
            timestamp=clock.next_ts(),
            state="settled",
        )
        mixed.tick()
        review_note = _note_snapshot(mixed, bead_id)
        if review_note["state"] != "review":
            raise AssertionError(
                f"expected Review after land settled, got {review_note!r}"
            )
        if (
            review_note["ended_at"] is None
            or review_note["host_outcome"] != "completed"
        ):
            raise AssertionError(
                f"expected terminal completion facts on Review: {review_note!r}"
            )
        if review_note["progress"] != "Epic · 2/2":
            raise AssertionError(
                f"expected final progress Epic · 2/2 on Review, got {review_note!r}"
            )
        if review_note["evidence"] != ["def5678"] or review_note["outcome"] != "done":
            raise AssertionError(
                f"expected return persisted on Review: {review_note!r}"
            )
        ledger_row = next(row for row in mixed.requests() if row.request_id == req_id)
        trips = _research_trips(mixed)
        if any(trips.values()):
            raise AssertionError(f"unexpected trips: {trips!r}")

        return (
            {
                "scenario": "epic_delivery",
                "bead_id": bead_id,
                "epic_id": epic_id,
                "phase_ids": [phase_1_id, phase_2_id],
                "land_name": land_name,
                "epic_gate_note": epic_gate_note,
                "epic_answer_note": epic_answer_note,
                "child_sync_note": child_sync_note,
                "monitor_wait_note": monitor_wait_note,
                "monitor_completed_note": monitor_completed_note,
                "monitor_turn": monitor_completed,
                "progress_0": progress_0,
                "phase_gate_note": phase_gate_note,
                "phase_gate_inconclusive_note": phase_gate_inconclusive_note,
                "phase_gate_answered_note": phase_gate_answered_note,
                "progress_1": progress_1,
                "progress_2": progress_2,
                "land_gate_note": land_gate_note,
                "before_land_settled": before_land_settled,
                "parent_close_reason": reopened_parent_issue.close_reason,
                "cli_parent_after_cascade": cli_parent_after_cascade,
                "review_note": review_note,
                "ledger_state": ledger_row.state.value,
                "trips": trips,
            },
            mixed,
        )
    finally:
        live.close()


def run_non_opted_in_control_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove an ordinary `bug` bead (no delegated opt-in) stays open on child close."""
    ctx = _setup_plans_world(world_root, bob_bin)
    mixed: MixedSaseWorld = ctx["mixed"]
    assert mixed.sase_root is not None
    assert mixed.sase_op is not None

    from sase.bead.store_locator import open_bead_project_for_beads_dir

    created_proc = mixed.cli(
        "bead",
        "create",
        "-T",
        "task(bug)",
        "-t",
        "Non-opted-in bug control parent",
        "-z",
        "small",
        "-w",
        "Verify non-opted-in bug stays open when child epic closes done",
        "-f",
        "location=src/app.py",
        "-f",
        "repro=Close child epic done",
        cwd=mixed.sase_root,
    )
    if created_proc.returncode != 0:
        raise AssertionError(
            f"`sase bead create` failed: {created_proc.stderr or created_proc.stdout}"
        )
    # Output format: "Created task: <id> — <title>"
    created_line = created_proc.stdout.strip().splitlines()[-1]
    bug_id = created_line.split(":", 1)[1].split("—", 1)[0].strip()
    _sync_sase_beads(mixed, "push")

    with open_bead_project_for_beads_dir(mixed.sase_op.beads_dir) as proj:
        bug_issue = proj.show(bug_id)
    if bug_issue.task_type != "bug":
        raise AssertionError(f"expected bug task_type, got {bug_issue.task_type!r}")
    if bug_issue.close_on_delegated_child:
        raise AssertionError(
            "ordinary bug bead unexpectedly opted into delegated close"
        )

    # Record a return anyway so lack of opt-in is the only difference.
    _record_return(
        mixed,
        bead_id=bug_id,
        summary="Control return recorded on bug parent",
        verify="Verify bug stays open after child epic done",
        no_evidence="control verification only",
    )

    child = _create_child_epic_via_source(
        mixed,
        parent_bead=bug_id,
        filename="control_epic.md",
        title="Control child epic",
    )
    epic_id = child["epic_id"]
    for phase_id in child["phase_ids"]:
        _close_bead(mixed, phase_id)
    _close_bead(mixed, epic_id)

    reopened = MixedSaseWorld(mixed.root, mixed.bob_bin)
    try:
        reopened.reopen_mixed()
        assert reopened.beads is not None
        bug_after = reopened.beads.bead(SASE_KEY, bug_id)
        epic_after = reopened.beads.bead(SASE_KEY, epic_id)
    finally:
        reopened.close()

    cli_bug_after = _cli_show_bead(mixed, bug_id)
    if epic_after is None or not epic_after.closed_done:
        raise AssertionError(
            f"expected closed done control child epic, got {epic_after!r}"
        )
    if bug_after is None or bug_after.status != "open":
        raise AssertionError(
            f"non-opted-in bug bead must remain open, got {bug_after!r}"
        )
    if cli_bug_after.get("status") != "open":
        raise AssertionError(f"expected CLI bug status open, got {cli_bug_after!r}")

    return (
        {
            "scenario": "non_opted_in_control",
            "bug_id": bug_id,
            "epic_id": epic_id,
            "close_on_delegated_child": bug_issue.close_on_delegated_child,
            "bug_status_after": cli_bug_after["status"],
            "epic_status_after": epic_after.status,
            "epic_resolution_after": epic_after.resolution,
        },
        mixed,
    )


def run_withheld_parent_return_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove closed child with missing parent return withholds close and fails."""
    ctx = _setup_plans_world(world_root, bob_bin)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None

    launched = _dispatch_plan_task(
        mixed, title="Ship epic without parent return", clock=clock
    )
    bead_id = launched["bead_id"]
    req_id = launched["request_id"]

    created = _create_child_epic_via_source(
        mixed,
        parent_bead=bead_id,
        filename="withheld_return_epic.md",
        title="Epic missing parent return",
    )
    epic_id = created["epic_id"]
    for phase_id in created["phase_ids"]:
        _close_bead(mixed, phase_id)

    land_settled = _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=created["land_agent_name"],
        timestamp=clock.next_ts(),
        state="settled",
    )
    # Close child epic `done` WITHOUT calling `sase bead return` on parent.
    _close_bead(mixed, epic_id)

    reopened = MixedSaseWorld(mixed.root, mixed.bob_bin)
    try:
        reopened.reopen_mixed()
        assert reopened.beads is not None
        parent_after = reopened.beads.bead(SASE_KEY, bead_id)
        epic_after = reopened.beads.bead(SASE_KEY, epic_id)
    finally:
        reopened.close()

    cli_parent_after = _cli_show_bead(mixed, bead_id)
    if epic_after is None or not epic_after.closed_done:
        raise AssertionError(f"expected closed done child epic, got {epic_after!r}")
    if parent_after is None or parent_after.status == "closed":
        raise AssertionError(
            f"parent without return must stay unclosed, got {parent_after!r}"
        )
    notes_parts = [
        str(n.get("text", "") if isinstance(n, dict) else n)
        for n in (cli_parent_after.get("notes") or [])
    ]
    if cli_parent_after.get("notes_text"):
        notes_parts.append(str(cli_parent_after["notes_text"]))
    notes_text = "\n".join(notes_parts)
    expected_note = (
        f"Delegated close withheld for {bead_id}: "
        "it requires a return before it can done-close"
    )
    if expected_note not in notes_text:
        raise AssertionError(
            f"missing withholding note {expected_note!r} in notes: {notes_text!r}"
        )

    mixed.tick()
    failed_note = _note_snapshot(mixed, bead_id)
    if (
        failed_note["state"] != "failed"
        or failed_note["reason"] != "ended without a return"
    ):
        raise AssertionError(
            f"expected Failed (ended without a return), got {failed_note!r}"
        )
    failure_notifications = _failure_notification_count(
        mixed, req_id, reason="ended without a return", turn=land_settled
    )
    trips = _research_trips(mixed)
    if any(trips.values()):
        raise AssertionError(f"unexpected trips: {trips!r}")

    return (
        {
            "scenario": "withheld_parent_return",
            "bead_id": bead_id,
            "epic_id": epic_id,
            "parent_status_after": cli_parent_after["status"],
            "withholding_note_found": True,
            "failed_note": failed_note,
            "failure_notifications": failure_notifications,
            "trips": trips,
        },
        mixed,
    )


def run_canceled_epic_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove canceled child epic keeps parent open and maps to `epic canceled`."""
    ctx = _setup_plans_world(world_root, bob_bin)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]

    launched = _dispatch_plan_task(mixed, title="Ship canceled epic", clock=clock)
    bead_id = launched["bead_id"]
    req_id = launched["request_id"]

    created = _create_child_epic_via_source(
        mixed,
        parent_bead=bead_id,
        filename="canceled_epic.md",
        title="Canceled child epic",
    )
    epic_id = created["epic_id"]
    _close_bead(
        mixed, epic_id, resolution="canceled", reason="canceled plan", force=True
    )

    cli_epic_after = _cli_show_bead(mixed, epic_id)
    cli_parent_after = _cli_show_bead(mixed, bead_id)
    if (
        cli_epic_after.get("status") != "closed"
        or cli_epic_after.get("resolution") != "canceled"
    ):
        raise AssertionError(f"expected canceled epic, got {cli_epic_after!r}")
    if cli_parent_after.get("status") == "closed":
        raise AssertionError(
            f"canceled child must keep parent unclosed: {cli_parent_after!r}"
        )

    mixed.tick()
    failed_note = _note_snapshot(mixed, bead_id)
    if failed_note["state"] != "failed" or failed_note["reason"] != "epic canceled":
        raise AssertionError(f"expected Failed (epic canceled), got {failed_note!r}")
    failure_notifications = _failure_notification_count(
        mixed, req_id, reason="epic canceled"
    )
    trips = _research_trips(mixed)
    if any(trips.values()):
        raise AssertionError(f"unexpected trips: {trips!r}")

    return (
        {
            "scenario": "canceled_epic",
            "bead_id": bead_id,
            "epic_id": epic_id,
            "parent_status_after": cli_parent_after["status"],
            "failed_note": failed_note,
            "failure_notifications": failure_notifications,
            "trips": trips,
        },
        mixed,
    )


def run_land_finalizer_failed_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove failed land finalization maps to `finalizer failed` without Review."""
    ctx = _setup_plans_world(world_root, bob_bin)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None

    launched = _dispatch_plan_task(
        mixed, title="Ship epic with failing land finalizer", clock=clock
    )
    bead_id = launched["bead_id"]
    req_id = launched["request_id"]

    created = _create_child_epic_via_source(
        mixed,
        parent_bead=bead_id,
        filename="land_fail_epic.md",
        title="Failing land epic",
    )
    epic_id = created["epic_id"]
    for phase_id in created["phase_ids"]:
        _close_bead(mixed, phase_id)
    _record_return(
        mixed,
        bead_id=bead_id,
        summary="Recorded return before land finalizer failed",
        verify="Confirm harvest marks Failed instead of Review",
        evidence=("fedcba9",),
    )
    _close_bead(mixed, epic_id)

    land_failed = _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=created["land_agent_name"],
        timestamp=clock.next_ts(),
        state="finalizer_failed",
    )
    if land_failed["verdict"] != "finalizer_failed":
        raise AssertionError(
            f"expected finalizer_failed land verdict, got {land_failed!r}"
        )

    mixed.tick()
    failed_note = _note_snapshot(mixed, bead_id)
    if failed_note["state"] != "failed" or failed_note["reason"] != "finalizer failed":
        raise AssertionError(f"expected Failed (finalizer failed), got {failed_note!r}")
    failure_notifications = _failure_notification_count(
        mixed, req_id, reason="finalizer failed", turn=land_failed
    )
    trips = _research_trips(mixed)
    if any(trips.values()):
        raise AssertionError(f"unexpected trips: {trips!r}")

    cli_parent_after = _cli_show_bead(mixed, bead_id)
    if cli_parent_after.get("status") != "closed":
        raise AssertionError(
            f"expected closed parent before land finalizer failed: {cli_parent_after!r}"
        )

    return (
        {
            "scenario": "land_finalizer_failed",
            "bead_id": bead_id,
            "epic_id": epic_id,
            "parent_status_after": cli_parent_after["status"],
            "land_verdict": land_failed["verdict"],
            "failed_note": failed_note,
            "failure_notifications": failure_notifications,
            "trips": trips,
        },
        mixed,
    )


def run_suppressed_and_feedback_replan_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove live-creator suppression (`gate_answered`) then feedback -> replan."""
    from sase.agent.host_completion import lookup as host_lookup

    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    project_file = _sase_project_file(mixed)
    live = _LiveProcesses()
    try:
        launched = _dispatch_plan_task(
            mixed,
            title="Replan via live-creator suppression and feedback",
            clock=clock,
            live_procs=live,
            workspace_num=7,
        )
        bead_id = launched["bead_id"]
        req_id = launched["request_id"]
        _assert_active_facts(launched["launch_note"])

        plan_v1 = mixed.root / "plans_staging" / "replan_v1.md"
        plan_v1.parent.mkdir(parents=True, exist_ok=True)
        plan_v1.write_text(_tale_plan_markdown("Initial plan v1"), encoding="utf-8")

        # 1. Pending Gate #1 -> Needs you (`plan approval`) with real gate_id.
        gate1 = _create_real_plan_gate(
            mixed,
            bead_id=bead_id,
            planner_turn=launched["planner_turn"],
            plan_path=plan_v1,
            clock=clock,
        )
        mixed.tick()
        gate1_note = _note_snapshot(mixed, bead_id)
        if (
            gate1_note["state"] != "needs_you"
            or gate1_note["reason"] != "plan approval"
            or gate1_note["gate_id"] != gate1["notification_id"]
        ):
            raise AssertionError(
                f"expected Needs you on Gate #1 with gate_id: {gate1_note!r}"
            )
        _assert_active_facts(gate1_note)

        # 2. Live-creator suppression -> `gate_answered`, clears to Queued cleanly,
        # and second poll keeps observed_at unchanged.
        settle1 = _settle_plan_gate(
            mixed, gate_info=gate1, choice="approve", creator_live=True
        )
        if settle1["spawned"]:
            raise AssertionError(
                f"creator_live=True must not spawn successor: {settle1!r}"
            )
        if settle1["followup_outcome"] != "suppressed":
            raise AssertionError(
                f"expected followup_outcome='suppressed', got {settle1!r}"
            )
        suppressed_completion = host_lookup(bead_id)
        if (
            suppressed_completion is None
            or suppressed_completion.outcome != "gate_answered"
        ):
            raise AssertionError(
                f"expected outcome='gate_answered', got {suppressed_completion!r}"
            )
        mixed.tick()
        suppressed_note1 = _note_snapshot(mixed, bead_id)
        if (
            suppressed_note1["state"] != "queued"
            or suppressed_note1["reason"]
            or suppressed_note1["gate_id"] is not None
        ):
            raise AssertionError(
                f"expected Queued without gate_id/reason: {suppressed_note1!r}"
            )
        _assert_active_facts(suppressed_note1)

        mixed.advance(30)
        mixed.tick()
        suppressed_note2 = _note_snapshot(mixed, bead_id)
        if (
            suppressed_note2["state"] != "queued"
            or suppressed_note2["observed_at"] != suppressed_note1["observed_at"]
        ):
            raise AssertionError(
                "repeated poll after gate_answered refreshed observed_at: "
                f"first={suppressed_note1!r} second={suppressed_note2!r}"
            )

        # 3. Planner stays live and emits Gate #2 -> human requests feedback -> replan.
        _release_live_workspace(project_file, workspace_num=7, workflow=None)
        _claim_live_workspace(
            project_file,
            workspace_num=7,
            pid=launched["planner_turn"]["pid"],
            timestamp=launched["planner_turn"]["timestamp"],
        )
        plan_v2 = mixed.root / "plans_staging" / "replan_v2.md"
        plan_v2.write_text(_tale_plan_markdown("Revised plan v2"), encoding="utf-8")
        gate2 = _create_real_plan_gate(
            mixed,
            bead_id=bead_id,
            planner_turn=launched["planner_turn"],
            plan_path=plan_v2,
            clock=clock,
        )
        if gate2["notification_id"] == gate1["notification_id"]:
            raise AssertionError(f"expected fresh gate2 notification_id: {gate2!r}")
        mixed.tick()
        gate2_note = _note_snapshot(mixed, bead_id)
        if (
            gate2_note["state"] != "needs_you"
            or gate2_note["gate_id"] != gate2["notification_id"]
        ):
            raise AssertionError(f"expected Needs you on Gate #2: {gate2_note!r}")
        _assert_active_facts(gate2_note)

        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=bead_id,
            workflow_name=bead_id,
            agent_session=bead_id,
            timestamp=launched["planner_turn"]["timestamp"],
            state="gated",
            extra_meta={"plan": True, "role_suffix": "--plan"},
        )
        settle2 = _settle_plan_gate(
            mixed,
            gate_info=gate2,
            choice="feedback",
            feedback="Split validation helper before landing",
            creator_live=False,
        )
        _release_live_workspace(project_file, workspace_num=7, workflow=None)
        if len(settle2["spawned"]) != 1:
            raise AssertionError(
                f"expected 1 replanner spawn after feedback, got {settle2!r}"
            )
        replanner_name = str(settle2["spawned"][0]["agent_name"])
        if f"{bead_id}--plan" not in replanner_name:
            raise AssertionError(
                f"expected replanner name under {bead_id}--plan, got {replanner_name!r}"
            )

        # Poll BEFORE replanner appears -> Queued cleanly.
        mixed.tick()
        queued_after_feedback = _note_snapshot(mixed, bead_id)
        if (
            queued_after_feedback["state"] != "queued"
            or queued_after_feedback["reason"]
            or queued_after_feedback["gate_id"] is not None
        ):
            raise AssertionError(
                f"expected Queued before replanner visible: {queued_after_feedback!r}"
            )
        _assert_active_facts(queued_after_feedback)

        # 4. Replanner runs live -> Gate #3 -> detached approve -> `--code` -> Review.
        replanner_ts = clock.next_ts()
        replanner_pid = live.spawn()
        replanner_turn = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=replanner_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="plan",
            role_suffix="--plan-1",
            agent_session_role="plan",
            timestamp=replanner_ts,
            state="running",
            pid=replanner_pid,
            workspace_num=8,
            live_claim=True,
            extra_meta={"plan": True},
        )
        if (Path(replanner_turn["artifacts_dir"]) / "running.json").exists():
            raise AssertionError("live replanner claim wrote synthetic running.json")
        mixed.tick()
        replanner_running_note = _note_snapshot(mixed, bead_id)
        if (
            replanner_running_note["state"] != "running"
            or replanner_running_note["gate_id"] is not None
        ):
            raise AssertionError(
                f"expected Running during replanning: {replanner_running_note!r}"
            )
        _assert_active_facts(replanner_running_note)

        plan_v3 = mixed.root / "plans_staging" / "replan_v3.md"
        plan_v3.write_text(_tale_plan_markdown("Approved replan v3"), encoding="utf-8")
        gate3 = _create_real_plan_gate(
            mixed,
            bead_id=bead_id,
            planner_turn=replanner_turn,
            plan_path=plan_v3,
            clock=clock,
        )
        if gate3["notification_id"] == gate2["notification_id"]:
            raise AssertionError(f"expected distinct gate3 notification_id: {gate3!r}")
        mixed.tick()
        gate3_note = _note_snapshot(mixed, bead_id)
        if (
            gate3_note["state"] != "needs_you"
            or gate3_note["reason"] != "plan approval"
            or gate3_note["gate_id"] != gate3["notification_id"]
        ):
            raise AssertionError(f"expected Needs you on Gate #3: {gate3_note!r}")
        _assert_active_facts(gate3_note)

        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=replanner_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="plan",
            role_suffix="--plan-1",
            agent_session_role="plan",
            timestamp=replanner_ts,
            state="gated",
            extra_meta={"plan": True},
        )
        settle3 = _settle_plan_gate(
            mixed, gate_info=gate3, choice="approve", creator_live=False
        )
        _release_live_workspace(project_file, workspace_num=8, workflow=None)
        coder_name = f"{bead_id}--code"
        if (
            len(settle3["spawned"]) != 1
            or settle3["spawned"][0]["agent_name"] != coder_name
        ):
            raise AssertionError(
                f"expected 1 coder launch {coder_name!r}, got {settle3!r}"
            )
        mixed.tick()
        queued_after_approve = _note_snapshot(mixed, bead_id)
        if (
            queued_after_approve["state"] != "queued"
            or queued_after_approve["reason"]
            or queued_after_approve["gate_id"] is not None
        ):
            raise AssertionError(
                f"expected Queued before coder visible: {queued_after_approve!r}"
            )
        _assert_active_facts(queued_after_approve)

        coder_ts = clock.next_ts()
        coder_pid = live.spawn()
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=coder_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="code",
            role_suffix="--code",
            agent_session_role="code",
            timestamp=coder_ts,
            state="running",
            pid=coder_pid,
            workspace_num=9,
            live_claim=True,
        )
        mixed.tick()
        coder_running_note = _note_snapshot(mixed, bead_id)
        if coder_running_note["state"] != "running":
            raise AssertionError(
                f"expected Running for replanned coder: {coder_running_note!r}"
            )
        _assert_active_facts(coder_running_note)

        _record_return(
            mixed,
            bead_id=bead_id,
            summary="Shipped replanned helper cleanly",
            verify="Run just check in repo",
            evidence=("abc9876",),
        )
        _close_bead(mixed, bead_id)
        _release_live_workspace(project_file, workspace_num=9)
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=coder_name,
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="code",
            role_suffix="--code",
            agent_session_role="code",
            timestamp=coder_ts,
            state="settled",
        )
        mixed.tick()
        review_note = _note_snapshot(mixed, bead_id)
        if (
            review_note["state"] != "review"
            or review_note["ended_at"] is None
            or review_note["host_outcome"] != "completed"
        ):
            raise AssertionError(
                f"expected Review with terminal facts: {review_note!r}"
            )
        ledger_row = next(row for row in mixed.requests() if row.request_id == req_id)
        trips = _research_trips(mixed)
        if any(trips.values()):
            raise AssertionError(f"unexpected trips: {trips!r}")

        return (
            {
                "scenario": "suppressed_and_feedback_replan",
                "bead_id": bead_id,
                "gate1_note": gate1_note,
                "suppressed_note1": suppressed_note1,
                "suppressed_note2": suppressed_note2,
                "gate2_note": gate2_note,
                "queued_after_feedback": queued_after_feedback,
                "replanner_name": replanner_name,
                "replanner_running_note": replanner_running_note,
                "gate3_note": gate3_note,
                "queued_after_approve": queued_after_approve,
                "coder_running_note": coder_running_note,
                "review_note": review_note,
                "ledger_state": ledger_row.state.value,
                "trips": trips,
            },
            mixed,
        )
    finally:
        live.close()


def run_graph_after_running_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove child epic arriving after Running transitions to Queued (`Epic · 0/2`)."""
    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    project_file = _sase_project_file(mixed)
    live = _LiveProcesses()
    try:
        launched = _dispatch_plan_task(
            mixed,
            title="Child graph after running planner",
            clock=clock,
            live_procs=live,
            workspace_num=7,
        )
        bead_id = launched["bead_id"]
        running_note = launched["launch_note"]
        _assert_active_facts(running_note)

        # Planner finishes planning cleanly with EPIC CREATED monitor, child graph
        # lands with ready phases and no workers yet -> Queued (`Epic · 0/2`),
        # replacing the prior Running observation.
        _release_live_workspace(project_file, workspace_num=7)
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=bead_id,
            workflow_name=bead_id,
            agent_session=bead_id,
            timestamp=launched["planner_turn"]["timestamp"],
            state="gated",
            extra_meta={"plan": True, "role_suffix": "--plan"},
        )
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=f"{bead_id}--monitor",
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="monitor",
            role_suffix="--monitor",
            agent_session_role="monitor",
            timestamp=clock.next_ts(),
            state="monitored",
            monitor_id="mon-graph-1",
            monitor_state="completed",
            monitor_stop_status="EPIC CREATED",
            monitor_supervisor_identity="sup:graph",
            monitor_pgid=3456,
        )
        created = _create_child_epic_via_source(
            mixed,
            parent_bead=bead_id,
            filename="graph_after_running.md",
            title="Child graph after running planner",
        )
        phase_1_id = created["phase_ids"][0]
        mixed.tick()
        queued_graph_note = _note_snapshot(mixed, bead_id)
        if (
            queued_graph_note["state"] != "queued"
            or queued_graph_note["progress"] != "Epic · 0/2"
            or queued_graph_note["reason"]
        ):
            raise AssertionError(
                "expected Queued Epic · 0/2 when child graph arrives after Running: "
                f"{queued_graph_note!r}"
            )
        _assert_active_facts(queued_graph_note)

        # Once Phase 1 starts running with a live project claim -> Running again.
        p1_pid = live.spawn()
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=phase_1_id,
            workflow_name=phase_1_id,
            agent_session=phase_1_id,
            timestamp=clock.next_ts(),
            state="running",
            pid=p1_pid,
            workspace_num=8,
            live_claim=True,
        )
        mixed.tick()
        phase_running_note = _note_snapshot(mixed, bead_id)
        if (
            phase_running_note["state"] != "running"
            or phase_running_note["progress"] != "Epic · 0/2"
        ):
            raise AssertionError(
                "expected Running Epic · 0/2 once phase 1 starts: "
                f"{phase_running_note!r}"
            )
        _assert_active_facts(phase_running_note)
        _release_live_workspace(project_file, workspace_num=8)
        trips = _research_trips(mixed)
        if any(trips.values()):
            raise AssertionError(f"unexpected trips: {trips!r}")

        return (
            {
                "scenario": "graph_after_running",
                "bead_id": bead_id,
                "epic_id": created["epic_id"],
                "running_note": running_note,
                "queued_graph_note": queued_graph_note,
                "phase_running_note": phase_running_note,
                "trips": trips,
            },
            mixed,
        )
    finally:
        live.close()


def run_failed_monitor_without_worker_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove failed indexed monitor with child graph and no worker maps to Failed."""
    from sase.agent.host_completion import lookup as host_lookup

    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    project_file = _sase_project_file(mixed)
    live = _LiveProcesses()
    try:
        launched = _dispatch_plan_task(
            mixed,
            title="Failed monitor with child graph and no workers",
            clock=clock,
            live_procs=live,
            workspace_num=7,
        )
        bead_id = launched["bead_id"]
        req_id = launched["request_id"]

        _release_live_workspace(project_file, workspace_num=7)
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=bead_id,
            workflow_name=bead_id,
            agent_session=bead_id,
            timestamp=launched["planner_turn"]["timestamp"],
            state="gated",
            extra_meta={"plan": True, "role_suffix": "--plan"},
        )
        created = _create_child_epic_via_source(
            mixed,
            parent_bead=bead_id,
            filename="failed_monitor_epic.md",
            title="Failed monitor child epic",
        )
        monitor_failed = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=f"{bead_id}--monitor",
            workflow_name=bead_id,
            agent_session=bead_id,
            turn_kind="monitor",
            role_suffix="--monitor",
            agent_session_role="monitor",
            timestamp=clock.next_ts(),
            state="monitored",
            monitor_id="mon-fail-1",
            monitor_state="failed",
            monitor_stop_status="EPIC CREATED",
            monitor_supervisor_identity="sup:fail",
            monitor_pgid=2345,
        )
        if (
            monitor_failed["verdict"] != "failed"
            or monitor_failed["outcome"] != "failed"
        ):
            raise AssertionError(
                f"expected failed/failed verdict, got {monitor_failed!r}"
            )
        completion = host_lookup(bead_id)
        if completion is None or completion.verdict != "failed":
            raise AssertionError(f"expected host failed verdict, got {completion!r}")

        mixed.tick()
        failed_note = _note_snapshot(mixed, bead_id)
        if (
            failed_note["state"] != "failed"
            or failed_note["reason"] != "run failed"
            or failed_note["progress"] != "Epic · 0/2"
            or failed_note["ended_at"] is None
            or failed_note["host_outcome"] != "failed"
        ):
            raise AssertionError(
                f"expected Failed (run failed) Epic · 0/2: {failed_note!r}"
            )
        failure_notifications = _failure_notification_count(
            mixed, req_id, reason="run failed"
        )
        trips = _research_trips(mixed)
        if any(trips.values()):
            raise AssertionError(f"unexpected trips: {trips!r}")

        return (
            {
                "scenario": "failed_monitor_without_worker",
                "bead_id": bead_id,
                "epic_id": created["epic_id"],
                "monitor_failed": monitor_failed,
                "failed_note": failed_note,
                "failure_notifications": failure_notifications,
                "trips": trips,
            },
            mixed,
        )
    finally:
        live.close()


@contextmanager
def _capture_approved_plan_launches() -> Iterator[list[tuple[str, str]]]:
    """Enable approved-plan worker dispatch and capture ``(project_key, plan_ref)``."""
    from unittest.mock import patch

    from sase.sdd import approved_plan_links

    captured: list[tuple[str, str]] = []
    prev_disabled = os.environ.pop("SASE_DISABLE_APPROVED_PLAN_WORKER", None)
    try:
        with patch.object(
            approved_plan_links,
            "_launch",
            side_effect=lambda project_key, plan_ref: captured.append(
                (str(project_key), str(plan_ref))
            ),
        ):
            yield captured
    finally:
        if prev_disabled is None:
            os.environ.pop("SASE_DISABLE_APPROVED_PLAN_WORKER", None)
        else:
            os.environ["SASE_DISABLE_APPROVED_PLAN_WORKER"] = prev_disabled


@contextmanager
def _sandbox_remote_visibility(
    overrides: Mapping[str, str] | None = None,
) -> Iterator[None]:
    """Answer SASE remote visibility probes for sandbox SSH remotes without network."""
    from sase.bead.attachments.remote_visibility import set_remote_visibility_prober

    def _probe(origin_url: str) -> str:
        if overrides:
            for pattern, visibility in overrides.items():
                if pattern in origin_url:
                    return visibility
        if SASE_SLUG in origin_url:
            return "public"
        if BODY_SLUG in origin_url:
            return "private"
        return "unknown"

    set_remote_visibility_prober(_probe)
    try:
        yield
    finally:
        set_remote_visibility_prober(None)


def _run_approved_plan_worker(project_key: str, plan_ref: str) -> int:
    """Run ``approved_plan_links.main`` inline with sandbox visibility and sync push."""
    from unittest.mock import patch

    import sase.bead.sync as bead_sync
    from sase.sdd import approved_plan_links

    def _push_inline(repo_root: Path, *_args: Any, **_kwargs: Any) -> None:
        outcome = bead_sync.push_bead_work_launch(repo_root)
        if not outcome.pushed and not outcome.skipped_no_remote:
            raise AssertionError(
                f"inline bead push failed for {repo_root}: {outcome!r}"
            )

    with (
        _sandbox_remote_visibility(),
        patch.object(
            bead_sync, "push_bead_work_launch_async", side_effect=_push_inline
        ),
    ):
        return approved_plan_links.main([project_key, plan_ref])


def _clone_second_checkout(mixed: MixedSaseWorld, dest: Path) -> Path:
    """Create a disjoint second checkout synced only through the sandbox remotes."""
    from sase.sdd.store import SDD_STORE_RECORD_FILENAME

    assert mixed.sase_root is not None
    assert mixed.sase_bare is not None
    if dest.exists():
        shutil.rmtree(dest)
    mixed._run(["git", "clone", "-q", str(mixed.sase_bare), str(dest)], cwd=mixed.root)
    for rel in (
        Path(".git/info/exclude"),
        Path("sase/sase.yml"),
        Path(".sase") / SDD_STORE_RECORD_FILENAME,
    ):
        src = mixed.sase_root / rel
        if not src.is_file():
            raise AssertionError(f"missing expected checkout metadata file: {src}")
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    for role in ("plans", "beads"):
        role_dir = dest / "sase" / "repos" / role
        role_dir.parent.mkdir(parents=True, exist_ok=True)
        ssh_url = f"git@github.com:{SASE_SLUG}--{role}.git"
        mixed._run(["git", "clone", "-q", ssh_url, str(role_dir)], cwd=dest)
    return dest


def _sync_checkout_sidecars(mixed: MixedSaseWorld, checkout: Path) -> None:
    """Pull ``plans`` and ``beads`` sidecars in *checkout* from their remotes."""
    for role in ("plans", "beads"):
        role_dir = checkout / "sase" / "repos" / role
        mixed._run(["git", "pull", "--ff-only", "-q", "origin", "main"], cwd=role_dir)


def _read_bead_in_checkout(
    mixed: MixedSaseWorld,
    checkout: Path,
    bead_id: str,
    reason: str,
    *,
    env_overrides: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run audited ``sase bead read`` in text and JSON formats from *checkout*."""
    prev_env: dict[str, str | None] = {}
    if env_overrides:
        prev_env = {k: mixed.env.get(k) for k in env_overrides}
        mixed.env.update(env_overrides)
    try:
        text_proc = mixed.cli(
            "bead", "read", bead_id, "-r", reason, "--pager", "never", cwd=checkout
        )
        if text_proc.returncode != 0:
            raise AssertionError(
                f"`sase bead read {bead_id}` failed in {checkout}: "
                f"{text_proc.stderr or text_proc.stdout}"
            )
        json_proc = mixed.cli(
            "bead",
            "read",
            bead_id,
            "-r",
            f"{reason} (json)",
            "--pager",
            "never",
            "-f",
            "json",
            cwd=checkout,
        )
        if json_proc.returncode != 0:
            raise AssertionError(
                f"`sase bead read {bead_id} -f json` failed in {checkout}: "
                f"{json_proc.stderr or json_proc.stdout}"
            )
    finally:
        for key, old in prev_env.items():
            if old is None:
                mixed.env.pop(key, None)
            else:
                mixed.env[key] = old
    payload = json.loads(json_proc.stdout)
    if not isinstance(payload, dict):
        raise AssertionError(f"unexpected bead read json payload: {payload!r}")
    return text_proc.stdout, payload


def _draft_linked_task(
    mixed: MixedSaseWorld,
    *,
    title: str,
    target_block: str,
    block_id: str,
) -> dict[str, Any]:
    """Append a task linking to *target_block*, settle it, and read its drafted bead."""
    assert mixed.vault is not None
    note_path = mixed.vault / "areas" / "sase-lab.md"
    line = f"- [ ] #task {title} [[#^{target_block}]] #agent ^{block_id}\n"
    note_path.write_text(note_path.read_text(encoding="utf-8") + line, encoding="utf-8")
    t1 = mixed.tick()
    if t1.errors:
        raise AssertionError(f"observe tick failed for {block_id}: {t1.errors}")
    mixed.advance(61)
    t2 = mixed.tick()
    if t2.errors:
        raise AssertionError(f"dispatch tick failed for {block_id}: {t2.errors}")
    req = next((r for r in mixed.requests() if r.block_id == block_id), None)
    if req is None or not req.bead_id:
        raise AssertionError(
            f"expected drafted bead for {block_id}, got {mixed.requests()!r}"
        )
    bead = mixed.beads.bead(SASE_KEY, req.bead_id)
    if bead is None:
        raise AssertionError(f"could not read drafted bead {req.bead_id}")
    return {
        "bead_id": req.bead_id,
        "linked_tasks": str(bead.fields.get("linked_tasks") or ""),
        "description": str(bead.description or ""),
        "bob_task": str(bead.fields.get("bob_task") or ""),
    }


def run_approved_plans_proof_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove approved tale/epic plan publication, second-checkout reads, and B rows."""
    from bob_sase.linked_section import PLAN_RULE

    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    project_file = _sase_project_file(mixed)
    live = _LiveProcesses()
    try:
        launched = _dispatch_plan_task(
            mixed,
            title="Copy a task as a capture draft",
            clock=clock,
            live_procs=live,
            workspace_num=7,
            block_id="task-a",
        )
        task_a_id = launched["bead_id"]
        second_checkout = _clone_second_checkout(mixed, mixed.root / "second-checkout")

        # 1. Unapproved proposal naming task A in `bead:` (local proposal + feedback
        #    gate): never starts the worker and appears on neither A nor B.
        proposal_title = "Unapproved proposal for task A"
        proposal_stem = "unapproved_proposal.md"
        proposal_plan = mixed.root / "plans_staging" / proposal_stem
        proposal_plan.parent.mkdir(parents=True, exist_ok=True)
        proposal_markdown = _tale_plan_markdown(
            proposal_title,
            bead=task_a_id,
            goal="Draft proposal that must never surface before approval",
        )
        proposal_plan.write_text(proposal_markdown, encoding="utf-8")
        local_proposal = (
            mixed.sase_home
            / "plans"
            / datetime.now(UTC).strftime("%Y%m")
            / proposal_stem
        )
        local_proposal.parent.mkdir(parents=True, exist_ok=True)
        local_proposal.write_text(proposal_markdown, encoding="utf-8")

        proposal_gate = _create_real_plan_gate(
            mixed,
            bead_id=task_a_id,
            planner_turn=launched["planner_turn"],
            plan_path=proposal_plan,
            clock=clock,
        )
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=task_a_id,
            workflow_name=task_a_id,
            agent_session=task_a_id,
            timestamp=launched["planner_turn"]["timestamp"],
            state="gated",
            extra_meta={"plan": True, "role_suffix": "--plan"},
        )
        with _capture_approved_plan_launches() as proposal_launches:
            proposal_settle = _settle_plan_gate(
                mixed,
                gate_info=proposal_gate,
                choice="feedback",
                feedback="Revise before approval",
                creator_live=False,
            )
        _release_live_workspace(project_file, workspace_num=7, workflow=None)
        if proposal_launches:
            raise AssertionError(
                f"unapproved proposal must not launch worker: {proposal_launches!r}"
            )
        if len(proposal_settle["spawned"]) != 1:
            raise AssertionError(
                f"expected 1 replanner spawn after feedback, got {proposal_settle!r}"
            )
        replanner_name = str(proposal_settle["spawned"][0]["agent_name"])
        replanner_ts = clock.next_ts()
        replanner_pid = live.spawn()
        replanner_turn = _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=replanner_name,
            workflow_name=task_a_id,
            agent_session=task_a_id,
            turn_kind="plan",
            role_suffix="--plan-1",
            agent_session_role="plan",
            timestamp=replanner_ts,
            state="running",
            pid=replanner_pid,
            workspace_num=8,
            live_claim=True,
            extra_meta={"plan": True},
        )
        _sync_checkout_sidecars(mixed, second_checkout)
        before_text, before_json = _read_bead_in_checkout(
            mixed, second_checkout, task_a_id, "Check unapproved proposal absent"
        )
        if (
            "APPROVED PLANS" in before_text
            or proposal_title in before_text
            or proposal_stem in before_text
            or before_json.get("approved_plans")
        ):
            raise AssertionError(
                f"unapproved proposal leaked onto A before approval: {before_text!r}"
            )

        # 2. Approve tale with `bead: <task_a_id>`, capture worker launch, run inline.
        tale_title = "Copy a task as a capture draft"
        tale_goal = "Copy task words and drawers without original metadata"
        tale_plan = mixed.root / "plans_staging" / "approved_tale.md"
        tale_plan.write_text(
            _tale_plan_markdown(tale_title, bead=task_a_id, goal=tale_goal),
            encoding="utf-8",
        )
        tale_gate = _create_real_plan_gate(
            mixed,
            bead_id=task_a_id,
            planner_turn=replanner_turn,
            plan_path=tale_plan,
            clock=clock,
        )
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=project_file,
            workspace_dir=mixed.sase_root,
            agent_name=replanner_name,
            workflow_name=task_a_id,
            agent_session=task_a_id,
            turn_kind="plan",
            role_suffix="--plan-1",
            agent_session_role="plan",
            timestamp=replanner_ts,
            state="gated",
            extra_meta={"plan": True},
        )
        with _capture_approved_plan_launches() as tale_launches:
            _settle_plan_gate(
                mixed,
                gate_info=tale_gate,
                choices=("approve", "commit"),
                creator_live=False,
            )
        _release_live_workspace(project_file, workspace_num=8, workflow=None)
        if len(tale_launches) != 1:
            raise AssertionError(
                f"expected 1 tale worker launch capture, got {tale_launches!r}"
            )
        tale_project_key, tale_plan_ref = tale_launches[0]
        if tale_project_key != SASE_KEY or not tale_plan_ref.endswith(
            "/approved_tale.md"
        ):
            raise AssertionError(
                f"unexpected captured tale launch args: {tale_launches[0]!r}"
            )
        tale_worker_rc = _run_approved_plan_worker(tale_project_key, tale_plan_ref)
        if tale_worker_rc != 0:
            raise AssertionError(
                f"tale approved_plan_links.main failed with rc={tale_worker_rc}"
            )

        # 3. Sync second checkout, read A there, check title & command, then draft B.
        _sync_checkout_sidecars(mixed, second_checkout)
        tale_read_text, tale_read_json = _read_bead_in_checkout(
            mixed, second_checkout, task_a_id, "Read approved tale on A"
        )
        tale_cmd = f'sase artifact read {tale_plan_ref} "<why>"'
        for expected in ("APPROVED PLANS (1)", tale_title, tale_goal, f"→ {tale_cmd}"):
            if expected not in tale_read_text:
                raise AssertionError(
                    f"missing {expected!r} in second-checkout read of A:\n"
                    f"{tale_read_text}"
                )
        if proposal_title in tale_read_text or proposal_stem in tale_read_text:
            raise AssertionError(
                f"unapproved proposal appeared on A after tale approval:\n"
                f"{tale_read_text}"
            )
        tale_artifact_proc = mixed.cli(
            "artifact",
            "read",
            tale_plan_ref,
            "Verify printed read command opens tale",
            cwd=second_checkout,
            check=True,
        )
        if "Implement the change directly and record the return." not in (
            tale_artifact_proc.stdout
        ):
            raise AssertionError(
                "artifact read command omitted tale body: "
                f"{tale_artifact_proc.stdout!r}"
            )

        bead_b = _draft_linked_task(
            mixed,
            title="Follow up on capture draft task",
            target_block="task-a",
            block_id="task-b",
        )
        expected_b_fragment = f"bead:{task_a_id} · approved {tale_plan_ref}"
        if expected_b_fragment not in bead_b["linked_tasks"]:
            raise AssertionError(
                f"missing {expected_b_fragment!r} on B Linked Tasks:\n"
                f"{bead_b['linked_tasks']}"
            )
        if PLAN_RULE not in bead_b["description"]:
            raise AssertionError(
                f"missing PLAN_RULE on B description:\n{bead_b['description']}"
            )
        if (
            proposal_title in bead_b["linked_tasks"]
            or proposal_stem in bead_b["linked_tasks"]
        ):
            raise AssertionError(
                f"unapproved proposal leaked onto B:\n{bead_b['linked_tasks']}"
            )

        # 4. Repeat with an epic naming A in `parent_bead:`.
        _sync_checkout_sidecars(mixed, mixed.sase_root)
        epic_title = "Follow-up epic for capture draft"
        epic_goal = "Split the follow-up capture work into two ordered phases"
        epic_plan = mixed.root / "plans_staging" / "approved_epic.md"
        epic_plan.write_text(
            _epic_plan_markdown(
                parent_bead=task_a_id, title=epic_title, goal=epic_goal
            ),
            encoding="utf-8",
        )
        epic_gate = _create_real_plan_gate(
            mixed,
            bead_id=task_a_id,
            planner_turn=replanner_turn,
            plan_path=epic_plan,
            clock=clock,
        )
        _settle_plan_gate(
            mixed,
            gate_info=epic_gate,
            choice="approve",
            input_data={"epic_launch_mode": "skip"},
        )
        with _capture_approved_plan_launches() as epic_launches:
            created = _create_child_epic_via_source(
                mixed,
                parent_bead=task_a_id,
                filename="approved_epic.md",
                title=epic_title,
                goal=epic_goal,
            )
        epic_id = str(created["epic_id"])
        if len(epic_launches) != 1:
            raise AssertionError(
                f"expected 1 epic worker launch capture, got {epic_launches!r}"
            )
        epic_project_key, epic_plan_ref = epic_launches[0]
        if epic_project_key != SASE_KEY or not epic_plan_ref.endswith(
            "/approved_epic.md"
        ):
            raise AssertionError(
                f"unexpected captured epic launch args: {epic_launches[0]!r}"
            )
        epic_worker_rc = _run_approved_plan_worker(epic_project_key, epic_plan_ref)
        if epic_worker_rc != 0:
            raise AssertionError(
                f"epic approved_plan_links.main failed with rc={epic_worker_rc}"
            )

        _sync_checkout_sidecars(mixed, second_checkout)
        epic_read_text, epic_read_json = _read_bead_in_checkout(
            mixed, second_checkout, task_a_id, "Read approved tale and epic on A"
        )
        epic_cmd = f'sase artifact read {epic_plan_ref} "<why>"'
        for expected in (
            "APPROVED PLANS (2)",
            tale_title,
            f"→ {tale_cmd}",
            epic_title,
            epic_goal,
            f"epic {epic_id} [",
            f"→ {epic_cmd}",
        ):
            if expected not in epic_read_text:
                raise AssertionError(
                    f"missing {expected!r} in second-checkout read of A after epic:\n"
                    f"{epic_read_text}"
                )
        if proposal_title in epic_read_text or proposal_stem in epic_read_text:
            raise AssertionError(
                f"unapproved proposal appeared on A after epic approval:\n"
                f"{epic_read_text}"
            )
        epic_artifact_proc = mixed.cli(
            "artifact",
            "read",
            epic_plan_ref,
            "Verify printed read command opens epic",
            cwd=second_checkout,
            check=True,
        )
        if "Deliver both ordered slices under the sponsoring bead." not in (
            epic_artifact_proc.stdout
        ):
            raise AssertionError(
                "artifact read command omitted epic body: "
                f"{epic_artifact_proc.stdout!r}"
            )

        bead_c = _draft_linked_task(
            mixed,
            title="Second follow up after epic approval",
            target_block="task-a",
            block_id="task-c",
        )
        expected_both = ", ".join(sorted((tale_plan_ref, epic_plan_ref)))
        expected_c_fragment = f"bead:{task_a_id} · approved {expected_both}"
        if expected_c_fragment not in bead_c["linked_tasks"]:
            raise AssertionError(
                f"missing {expected_c_fragment!r} on C Linked Tasks:\n"
                f"{bead_c['linked_tasks']}"
            )
        if PLAN_RULE not in bead_c["description"]:
            raise AssertionError(
                f"missing PLAN_RULE on C description:\n{bead_c['description']}"
            )
        if (
            proposal_title in bead_c["linked_tasks"]
            or proposal_stem in bead_c["linked_tasks"]
        ):
            raise AssertionError(
                f"unapproved proposal leaked onto C:\n{bead_c['linked_tasks']}"
            )

        trips = _research_trips(mixed)
        if any(trips.values()):
            raise AssertionError(f"unexpected trips: {trips!r}")

        return (
            {
                "scenario": "approved_plans_proof",
                "task_a_id": task_a_id,
                "epic_id": epic_id,
                "proposal_launches": proposal_launches,
                "tale_launch": [tale_project_key, tale_plan_ref],
                "tale_worker_rc": tale_worker_rc,
                "tale_read_text": tale_read_text,
                "tale_approved_plans": tale_read_json.get("approved_plans"),
                "tale_read_command": tale_cmd,
                "bead_b": bead_b,
                "epic_launch": [epic_project_key, epic_plan_ref],
                "epic_worker_rc": epic_worker_rc,
                "epic_read_text": epic_read_text,
                "epic_approved_plans": epic_read_json.get("approved_plans"),
                "epic_read_command": epic_cmd,
                "bead_c": bead_c,
                "proposal_title": proposal_title,
                "proposal_stem": proposal_stem,
                "trips": trips,
            },
            mixed,
        )
    finally:
        live.close()


_SCENARIOS = {
    "approved_plans_proof": run_approved_plans_proof_scenario,
    "tale_delivery": run_tale_delivery_scenario,
    "plan_rejected": run_plan_rejected_scenario,
    "epic_delivery": run_epic_delivery_scenario,
    "suppressed_and_feedback_replan": run_suppressed_and_feedback_replan_scenario,
    "graph_after_running": run_graph_after_running_scenario,
    "failed_monitor_without_worker": run_failed_monitor_without_worker_scenario,
    "non_opted_in_control": run_non_opted_in_control_scenario,
    "withheld_parent_return": run_withheld_parent_return_scenario,
    "canceled_epic": run_canceled_epic_scenario,
    "land_finalizer_failed": run_land_finalizer_failed_scenario,
}


def run_plans_driver(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Dispatch the requested plan-mode E2E proof scenario."""
    from e2e.real_sase_research_reasons import (
        run_research_plan_and_bead_proof_scenario,
        run_research_plan_macro_proof_scenario,
        run_research_private_refusal_proof_scenario,
        run_research_redo_proof_scenario,
    )

    scenarios = {
        **_SCENARIOS,
        "research_plan_and_bead_proof": run_research_plan_and_bead_proof_scenario,
        "research_redo_proof": run_research_redo_proof_scenario,
        "research_private_refusal_proof": run_research_private_refusal_proof_scenario,
        "research_plan_macro_proof": run_research_plan_macro_proof_scenario,
    }
    scenario = os.environ.get("E2E_PLANS_SCENARIO", "tale_delivery").strip()
    runner = scenarios.get(scenario)
    if runner is None:
        raise ValueError(f"unknown plans scenario: {scenario!r}")
    return runner(world_root, bob_bin)


__all__ = [
    "run_approved_plans_proof_scenario",
    "run_canceled_epic_scenario",
    "run_epic_delivery_scenario",
    "run_failed_monitor_without_worker_scenario",
    "run_graph_after_running_scenario",
    "run_land_finalizer_failed_scenario",
    "run_non_opted_in_control_scenario",
    "run_plan_rejected_scenario",
    "run_plans_driver",
    "run_suppressed_and_feedback_replan_scenario",
    "run_tale_delivery_scenario",
    "run_withheld_parent_return_scenario",
]
