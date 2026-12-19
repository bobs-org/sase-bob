"""Real-SASE proofs for plan-mode (#agent_plan) delivery and parent closure.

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
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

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
    """Strictly increasing 14-digit timestamps guaranteed newer than prior turns.

    ``create_plan_gate_turn`` creates gate turns with current wall-clock time;
    starting from max(wall_clock_now, last_ts) prevents simulated follow-up turns
    (``--code``, rejected planner turn) from ordering behind the wall-clock gate
    turn under ``host_completion_verdict``.
    """

    def __init__(self) -> None:
        self._current = datetime.now(UTC).replace(microsecond=0)

    def advance_past(self, timestamp: str | None = None) -> None:
        if not timestamp or len(timestamp) != 14 or not timestamp.isdigit():
            return
        parsed = datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        if parsed >= self._current:
            self._current = parsed

    def next_ts(self) -> str:
        now = datetime.now(UTC).replace(microsecond=0)
        if now > self._current:
            self._current = now
        self._current += timedelta(seconds=2)
        return self._current.strftime("%Y%m%d%H%M%S")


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


def _setup_plans_world(world_root: Path, bob_bin: Path) -> dict[str, Any]:
    """Initialize an enforced mixed sandbox with sidecars and baseline intake."""
    from sase.sdd._store_records import (
        SddSidecar,
        SddStoreRecord,
        read_sdd_store_record,
        write_sdd_store_record,
    )

    mixed = MixedSaseWorld(world_root, bob_bin)
    mixed.setup_mixed(enforcement=True)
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
    return _projects_root(mixed) / SASE_KEY / f"{SASE_KEY}.gp"


def _failure_notification_count(
    mixed: MixedSaseWorld, req_id: str, *, reason: str
) -> int:
    """Assert one ``launch_failed`` notification carrying *reason* and count matches."""
    items = _assert_failure_notification(mixed, req_id, reason=reason)
    key = f"launch_failed:{req_id}"
    return sum(1 for item in items if item.get("dedup_key") == key)


def _note_snapshot(mixed: MixedSaseWorld, bead_id: str) -> dict[str, Any]:
    """Return the persisted Bob Agent Note fields via `bob agents show`."""
    shown = mixed.bob().show_agent(bead_id)
    raw = dict(shown.raw)
    req = next((r for r in mixed.requests() if r.bead_id == bead_id), None)
    reason = (
        raw.get("reason")
        or raw.get("state_reason")
        or (req.note_reason if req is not None else None)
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
        "body": _agent_note_body(mixed, bead_id),
    }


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
        "waiting",
        "needs_you",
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
    error_message: str | None = None,
    waiting_for: tuple[str, ...] = (),
    model: str = "opus",
    started_at: str = "2026-12-18T02:00:00+00:00",
) -> dict[str, Any]:
    """Create or update an indexed agent artifact directory using real SASE schema."""
    from sase.agent.host_completion import lookup as host_lookup
    from sase.core.agent_artifact_paths import canonical_agent_artifact_path

    artifacts = Path(canonical_agent_artifact_path(project_key, "ace-run", timestamp))
    artifacts.mkdir(parents=True, exist_ok=True)
    _remove_lifecycle_markers(artifacts)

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
    if extra_meta:
        meta.update(extra_meta)

    if state == "running":
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        (artifacts / "running.json").write_text(
            json.dumps({"name": agent_name, "started_at": started_at}, sort_keys=True)
            + "\n",
            encoding="utf-8",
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
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        (artifacts / "running.json").write_text(
            json.dumps({"name": agent_name, "started_at": started_at}, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        gid = gate_id or f"gate-{timestamp}"
        meta["gate_id"] = gid
        (artifacts / "agent_meta.json").write_text(
            json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8"
        )
        (artifacts / ".sase_gate_pending").write_text(
            json.dumps({"gate_id": gid}), encoding="utf-8"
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
        done: dict[str, Any] = {
            "outcome": outcome,
            "finished_at": now + 5.0,
            "model": model,
            "name": agent_name,
        }
        if error_message and state == "failed":
            done["error"] = error_message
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
        "verdict": getattr(completion, "verdict", None),
        "outcome": getattr(completion, "outcome", None),
        "waiting": bool(getattr(completion, "waiting", False)),
        "latest_turn": getattr(completion, "latest_turn", None),
        "gate_id": meta.get("gate_id"),
    }


def _dispatch_plan_task(
    mixed: MixedSaseWorld,
    *,
    title: str,
    clock: _MonotonicClock,
) -> dict[str, Any]:
    """Dispatch an `#agent_plan` Bob task through real LaunchApproval and launch."""
    from sase.bead.cli_work_task import launch_task_bead_work
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    assert mixed.vault is not None
    assert mixed.sase_root is not None
    assert mixed.sase_beads_dir is not None
    assert mixed.sase_op is not None

    note_path = mixed.vault / "areas" / "sase-lab.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    line = f"- [ ] #task {title} #agent_plan\n"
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

    # A real gate gets the current wall-clock second. Dating its creator
    # in the future can overwrite the planner when a tick takes two seconds.
    planner_ts = (datetime.now(UTC) - timedelta(seconds=2)).strftime("%Y%m%d%H%M%S")
    clock.advance_past(planner_ts)
    planner_turn = _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=bead_id,
        workflow_name=bead_id,
        timestamp=planner_ts,
        state="running",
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

    prev_agent_name = os.environ.get("SASE_AGENT_NAME")
    prev_artifacts_dir = os.environ.get("SASE_ARTIFACTS_DIR")
    os.environ["SASE_AGENT_NAME"] = bead_id
    os.environ["SASE_ARTIFACTS_DIR"] = str(planner_dir)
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
        if prev_agent_name is None:
            os.environ.pop("SASE_AGENT_NAME", None)
        else:
            os.environ["SASE_AGENT_NAME"] = prev_agent_name
        if prev_artifacts_dir is None:
            os.environ.pop("SASE_ARTIFACTS_DIR", None)
        else:
            os.environ["SASE_ARTIFACTS_DIR"] = prev_artifacts_dir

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
    input_data: dict[str, Any] | None = None,
    creator_live: bool = True,
) -> dict[str, Any]:
    """Answer and settle a real PlanApproval / EpicApproval gate."""
    from sase.gate_turn.settlement import settle_gate_turn
    from sase.notification_gates.executor import execute_gate_selection

    assert mixed.sase_root is not None
    bundle_path = Path(gate_info["bundle_path"])
    spawned: list[dict[str, Any]] = []

    def settle() -> tuple[Any, Any]:
        execution = execute_gate_selection(
            bundle_path,
            [choice],
            input_data or {},
            source="test_host",
        )
        settled = settle_gate_turn(
            gate_info["record"],
            gate_state="answered",
            reason=f"e2e-{choice}",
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
        "spawned": spawned,
    }


def _tale_plan_markdown(title: str = "Deliver tale implementation") -> str:
    return (
        "---\n"
        "tier: tale\n"
        f"title: {title}\n"
        "goal: Implement and verify the requested tale change\n"
        "size: small\n"
        "---\n"
        "# Plan\n\n"
        "Implement the change directly and record the return.\n"
    )


def _epic_plan_markdown(
    *,
    parent_bead: str,
    title: str = "Deliver epic implementation",
) -> str:
    return (
        "---\n"
        "tier: epic\n"
        f"title: {title}\n"
        "goal: Deliver the requested feature in two phases\n"
        f"parent_bead: {parent_bead}\n"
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
        _epic_plan_markdown(parent_bead=parent_bead, title=title),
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
    """Prove `#agent_plan` launch, PlanApproval, `--code`, and gated Review."""
    ctx = _setup_plans_world(world_root, bob_bin)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None

    launched = _dispatch_plan_task(mixed, title="Ship tale config fix", clock=clock)
    bead_id = launched["bead_id"]
    req_id = launched["request_id"]

    tale_plan = mixed.root / "plans_staging" / "tale_plan.md"
    tale_plan.parent.mkdir(parents=True, exist_ok=True)
    tale_plan.write_text(_tale_plan_markdown("Ship tale config fix"), encoding="utf-8")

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
    if gate_note["state"] != "needs_you" or gate_note["reason"] != "plan approval":
        raise AssertionError(f"expected Needs you (plan approval), got {gate_note!r}")

    # 2. Approve tale gate -> spawn successor `<bead_id>--code` running, no child epic.
    settle_result = _settle_plan_gate(
        mixed, gate_info=gate_info, choice="approve", creator_live=False
    )
    mixed.tick()
    queued_after_answer = _note_snapshot(mixed, bead_id)
    if queued_after_answer["state"] != "queued" or queued_after_answer["reason"]:
        raise AssertionError(
            "expected Queued after gate answer and before a successor appears, "
            f"got {queued_after_answer!r}"
        )
    coder_name = f"{bead_id}--code"
    if settle_result["spawned"]:
        spawned_name = settle_result["spawned"][0]["agent_name"]
        if spawned_name != coder_name:
            raise AssertionError(
                f"expected intercepted coder {coder_name!r}, got {spawned_name!r}"
            )
    coder_running = _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=coder_name,
        workflow_name=bead_id,
        agent_session=bead_id,
        turn_kind="code",
        role_suffix="--code",
        agent_session_role="code",
        timestamp=clock.next_ts(),
        state="running",
    )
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
            f"return alone without close+settled must not Review: {after_return_note!r}"
        )

    # 4. Close done with unsealed done.json (not settled) -> still not Review.
    _close_bead(mixed, bead_id)
    unsealed = _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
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
        project_file=_sase_project_file(mixed),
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
        raise AssertionError(f"expected Review after settled tale, got {review_note!r}")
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
            "queued_after_answer": queued_after_answer,
            "running_note": running_note,
            "after_return_note": after_return_note,
            "unsealed_note": unsealed_note,
            "review_note": review_note,
            "ledger_state": ledger_row.state.value,
            "trips": trips,
        },
        mixed,
    )


def run_plan_rejected_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove `plan_rejected` maps to Failed (`plan rejected`) with notification."""
    ctx = _setup_plans_world(world_root, bob_bin)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None

    launched = _dispatch_plan_task(mixed, title="Attempt rejected plan", clock=clock)
    bead_id = launched["bead_id"]
    req_id = launched["request_id"]

    plan_path = mixed.root / "plans_staging" / "rejected_plan.md"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(_tale_plan_markdown("Attempt rejected plan"), encoding="utf-8")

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

    _settle_plan_gate(mixed, gate_info=gate_info, choice="reject")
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
        raise AssertionError(f"expected Failed (plan rejected), got {failed_note!r}")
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


def run_epic_delivery_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove EpicApproval, 2-phase progress, waiting land, and parent close."""
    ctx = _setup_plans_world(world_root, bob_bin)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None

    launched = _dispatch_plan_task(mixed, title="Ship delegated epic", clock=clock)
    bead_id = launched["bead_id"]
    req_id = launched["request_id"]

    epic_gate_plan = mixed.root / "plans_staging" / "epic_gate_preview.md"
    epic_gate_plan.parent.mkdir(parents=True, exist_ok=True)
    epic_gate_plan.write_text(
        _epic_plan_markdown(parent_bead=bead_id, title="Ship delegated epic"),
        encoding="utf-8",
    )

    # 1. Pending EpicApproval -> Needs you (plan approval).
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
    ):
        raise AssertionError(
            f"expected Needs you (plan approval) for EpicApproval: {epic_gate_note!r}"
        )

    # 2. Approve EpicApproval (skipping real daemon) and create epic via source.
    _settle_plan_gate(
        mixed,
        gate_info=gate_info,
        choice="approve",
        input_data={"epic_launch_mode": "skip"},
    )
    mixed.tick()
    epic_answer_note = _note_snapshot(mixed, bead_id)
    if epic_answer_note["state"] != "queued" or epic_answer_note["reason"]:
        raise AssertionError(
            f"expected Queued immediately after EpicApproval, got {epic_answer_note!r}"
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
            f"expected queued child progress before workers, got {child_sync_note!r}"
        )

    # Include an indexed monitor while child execution is still pending. This
    # exercises the real host lookup monitor shape instead of relying only on
    # epic_launch_mode=skip to represent post-approval startup.
    monitor_name = f"{bead_id}--monitor"
    monitor_turn = _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=monitor_name,
        workflow_name=bead_id,
        agent_session=bead_id,
        turn_kind="monitor",
        role_suffix="--monitor",
        agent_session_role="monitor",
        timestamp=clock.next_ts(),
        state="waiting",
        waiting_for=tuple(created["phase_ids"]),
    )
    if monitor_turn["latest_turn"] != monitor_name:
        raise AssertionError(f"expected indexed monitor turn, got {monitor_turn!r}")
    mixed.tick()
    monitor_wait_note = _note_snapshot(mixed, bead_id)
    if (
        monitor_wait_note["state"] != "queued"
        or monitor_wait_note["progress"] != "Epic · 0/2"
    ):
        raise AssertionError(
            "expected monitor wait to preserve queued child progress, got "
            f"{monitor_wait_note!r}"
        )

    # 3. 0/2 with phase 1 running and land waiting -> Running (`Epic · 0/2`).
    p1_ts = clock.next_ts()
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=phase_1_id,
        timestamp=p1_ts,
        state="running",
    )
    land_ts = clock.next_ts()
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=land_name,
        timestamp=land_ts,
        state="waiting",
        waiting_for=(phase_1_id, phase_2_id),
    )
    mixed.tick()
    progress_0 = _note_snapshot(mixed, bead_id)
    if progress_0["state"] != "running" or progress_0["progress"] != "Epic · 0/2":
        raise AssertionError(f"expected Running Epic · 0/2, got {progress_0!r}")

    # 4. Phase 1 pending gate keeps `Epic · 0/2` and shows Needs you (`waiting`).
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=phase_1_id,
        timestamp=p1_ts,
        state="needs_you",
        gate_id=f"phase-gate-{p1_ts}",
    )
    mixed.tick()
    phase_gate_note = _note_snapshot(mixed, bead_id)
    if (
        phase_gate_note["state"] != "needs_you"
        or phase_gate_note["reason"] != "waiting"
        or phase_gate_note["progress"] != "Epic · 0/2"
    ):
        raise AssertionError(
            f"expected phase Needs you preserving Epic · 0/2, got {phase_gate_note!r}"
        )

    # 5. Phase 1 finishes & closes done, phase 2 runs -> Running (`Epic · 1/2`).
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=phase_1_id,
        timestamp=clock.next_ts(),
        state="settled",
    )
    _close_bead(mixed, phase_1_id)
    p2_ts = clock.next_ts()
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=phase_2_id,
        timestamp=p2_ts,
        state="running",
    )
    mixed.tick()
    progress_1 = _note_snapshot(mixed, bead_id)
    if progress_1["state"] != "running" or progress_1["progress"] != "Epic · 1/2":
        raise AssertionError(f"expected Running Epic · 1/2, got {progress_1!r}")

    # 6. Phase 2 closes done, land still waiting -> Running (`Epic · 2/2`).
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=phase_2_id,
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

    # 7. Land pending gate keeps `Epic · 2/2`, shows Needs you (`waiting`).
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=land_name,
        timestamp=land_ts,
        state="needs_you",
        gate_id=f"land-gate-{land_ts}",
    )
    mixed.tick()
    land_gate_note = _note_snapshot(mixed, bead_id)
    if (
        land_gate_note["state"] != "needs_you"
        or land_gate_note["reason"] != "waiting"
        or land_gate_note["progress"] != "Epic · 2/2"
    ):
        raise AssertionError(
            f"expected land Needs you preserving Epic · 2/2, got {land_gate_note!r}"
        )

    # 8. Land resumes running; record parent return BEFORE closing ONLY child epic done.
    land_run_ts = clock.next_ts()
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=land_name,
        timestamp=land_run_ts,
        state="running",
    )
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
            f"expected reopened child epic {epic_id} closed done, got {reopened_epic!r}"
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

    # 10. While land still runs (`not settled`), harvest keeps Running (`Epic · 2/2`).
    mixed.tick()
    before_land_settled = _note_snapshot(mixed, bead_id)
    if (
        before_land_settled["state"] != "running"
        or before_land_settled["progress"] != "Epic · 2/2"
    ):
        raise AssertionError(
            f"expected Running until land settles, got {before_land_settled!r}"
        )

    # 11. Settle `<epic_id>.land` -> transitions to Review, keeps final `Epic · 2/2`.
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=land_name,
        timestamp=clock.next_ts(),
        state="settled",
    )
    mixed.tick()
    review_note = _note_snapshot(mixed, bead_id)
    if review_note["state"] != "review":
        raise AssertionError(f"expected Review after land settled, got {review_note!r}")
    if review_note["progress"] != "Epic · 2/2":
        raise AssertionError(
            f"expected final progress Epic · 2/2 on Review, got {review_note!r}"
        )
    if review_note["evidence"] != ["def5678"] or review_note["outcome"] != "done":
        raise AssertionError(f"expected return persisted on Review: {review_note!r}")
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
            "monitor_turn": monitor_turn,
            "progress_0": progress_0,
            "phase_gate_note": phase_gate_note,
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

    _materialize_turn(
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
        mixed, req_id, reason="ended without a return"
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
        mixed, req_id, reason="finalizer failed"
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


_SCENARIOS = {
    "tale_delivery": run_tale_delivery_scenario,
    "plan_rejected": run_plan_rejected_scenario,
    "epic_delivery": run_epic_delivery_scenario,
    "non_opted_in_control": run_non_opted_in_control_scenario,
    "withheld_parent_return": run_withheld_parent_return_scenario,
    "canceled_epic": run_canceled_epic_scenario,
    "land_finalizer_failed": run_land_finalizer_failed_scenario,
}


def run_plans_driver(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Dispatch the requested plan-mode E2E proof scenario."""
    scenario = os.environ.get("E2E_PLANS_SCENARIO", "tale_delivery").strip()
    runner = _SCENARIOS.get(scenario)
    if runner is None:
        raise ValueError(f"unknown plans scenario: {scenario!r}")
    return runner(world_root, bob_bin)


__all__ = [
    "run_canceled_epic_scenario",
    "run_epic_delivery_scenario",
    "run_land_finalizer_failed_scenario",
    "run_non_opted_in_control_scenario",
    "run_plan_rejected_scenario",
    "run_plans_driver",
    "run_tale_delivery_scenario",
    "run_withheld_parent_return_scenario",
]
