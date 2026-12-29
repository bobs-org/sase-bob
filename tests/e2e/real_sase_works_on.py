"""Source-backed dispatch on a pre-existing task. Runs in the isolated driver."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

from bob_sase.sase_api import BeadRecord, SaseBeadCancels, WorksOn
from e2e.real_sase_blocks import (
    _fenced_block,
    _settle,
    _tick,
    _write_note,
)
from e2e.real_sase_completion import (
    materialize_enforced_completion,
    upsert_agent_index_row,
)
from e2e.real_sase_live import _launch as launch_worker
from e2e.real_sase_plans import (
    _close_bead,
    _create_child_epic_via_source,
    _materialize_turn,
    _MonotonicClock,
    _sase_project_file,
    _setup_plans_world,
)
from e2e.real_sase_redo import _redo_command
from e2e.real_sase_research import _sync_sase_beads
from e2e.real_sase_sandbox import SASE_KEY, SASE_SLUG, MixedSaseWorld


def _create_target(w: MixedSaseWorld) -> str:
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    w.cli(
        "bead",
        "create",
        "-T",
        "task(bug)",
        "-t",
        "Repair irrigation timer",
        "-z",
        "small",
        "-w",
        "Reproduce timer failure",
        "-f",
        "location=src/timer.py",
        "-f",
        "repro=Start the timer",
        cwd=w.sase_root,
        check=True,
    )
    _sync_sase_beads(w, "push")
    with open_bead_project_for_beads_dir(w.sase_beads_dir) as store:
        (bug,) = store.list_issues()
        assert bug.task_type == "bug"
        return bug.id


def _task(w: MixedSaseWorld, target: str, case: str) -> Path:
    block = f"#for({target}, keep=true)" if case == "keep" else f"#for:{target}"
    if case == "epic":
        block += "\n#plan"
    tasks = [_fenced_block("- [ ] #task Fix timer #agent ^timer\n", block + "\n")]
    if case in ("same_host", "race", "apollo"):
        tasks.append(
            _fenced_block("- [ ] #task Reset timer #agent ^reset\n", block + "\n")
        )
        if case != "same_host":
            w.set_machines("athena", "apollo")
            tasks[1] = tasks[1].replace("```sase", "```sase @apollo")
    return _write_note(
        w,
        stem="sase-lab",
        project_name=w.sase_name,
        lines=tasks,
    )


def _launch_pending(w: MixedSaseWorld) -> list[str]:
    # answer_launch invokes the handler directly. Only the ledger knows which
    # requests have already consumed their approval.
    launched = []
    for request in w.requests():
        if request.gate_state == "pending":
            assert request.gate_request_id and request.bead_id
            outcome = w.answer_launch(request.gate_request_id)
            assert outcome.status == "ok", outcome
            launched.append(request.bead_id)
    return launched


def _launch(w: MixedSaseWorld, target: str, case: str) -> tuple[str, Path]:
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    # Read through a different clone before approving. A dependency committed
    # only in the bridge's machine clone cannot protect a running worker.
    _sync_sase_beads(w, "pull")
    with open_bead_project_for_beads_dir(w.sase_beads_dir) as store:
        named = BeadRecord.of(store.show(target))
        assert not named.is_closed
        (run,) = named.dependencies
        blocker = BeadRecord.of(store.show(run))
    assert not blocker.is_closed
    assert blocker.works_on == WorksOn(
        target, "never" if case == "keep" else "when_done"
    )
    assert f"sase bead read {target}" in blocker.description
    assert not w.submit_attempts
    assert _launch_pending(w) == [run]
    assert [row["bead_id"] for row in w.submit_attempts] == [run]
    artifacts = launch_worker(w, run)
    w._require_inside_sandbox(artifacts)
    return run, artifacts


def _finish(w: MixedSaseWorld, target: str, run: str, case: str) -> None:
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    land = run
    if case == "epic":
        child = _create_child_epic_via_source(w, parent_bead=run)
        for phase in child["phase_ids"]:
            _close_bead(w, phase)
        land = child["epic_id"]
    outcome = case if case in {"partial", "declined"} else "done"
    summary = f"Timer repair outcome {outcome}"
    w.cli(
        "bead",
        "return",
        run,
        "-o",
        outcome,
        "-s",
        summary,
        "-v",
        "Check the timer",
        "-e",
        "abcdef1",
        cwd=w.sase_root,
        check=True,
    )
    _sync_sase_beads(w, "push")
    _close_bead(w, land)
    if case == "epic":
        # Review waits for the land agent's finalizers as well as the close.
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=_sase_project_file(w),
            workspace_dir=w.sase_root,
            agent_name=child["land_agent_name"],
            timestamp=_MonotonicClock().next_ts(),
            state="settled",
        )
    with open_bead_project_for_beads_dir(w.sase_beads_dir) as store:
        closed = store.show(run)
        bug = store.show(target)
        assert closed.close_event_id and closed.return_record.outcome.value == outcome
        if case in {"done", "epic", "redo"}:
            assert bug.close_reason == f"delivered by {run}"
            # Both close events (and the epic's, if any) were added by one commit.
            diff = w._run(
                ["git", "show", "--format=", "HEAD", "--", "events"],
                cwd=w.sase_beads_dir,
            ).stdout
            for issue in (bug, closed, store.show(land)):
                assert issue.close_event_id in diff, diff
        elif outcome != "done":
            assert any(summary in note.text for note in bug.notes)


def run_works_on(
    root: Path, bob_bin: Path, case: str
) -> tuple[dict[str, Any], MixedSaseWorld]:
    from e2e.real_sase_attach import apollo, compete, interrupt, resume

    if case == "apollo":
        w, target = apollo(root, bob_bin)
        _task(w, target, case)
        _settle(w, "younger run")
        run, _ = _launch(w, target, case)
        return {"run": run}, w

    if case == "resume":
        w, target = resume(root, bob_bin)
        run, _ = _launch(w, target, case)
        _tick(w, "after restart")
        named = w.beads.named_bead(SASE_KEY, target)
        assert named and [b.id for b in named.blockers] == [run]
        return {"run": run, "submits": w.submit_attempts}, w
    w = _setup_plans_world(root, bob_bin)["mixed"]
    w.cancels = SaseBeadCancels()
    if case == "review":
        return _review(w), w
    target = _create_target(w)
    if case == "add":
        return _add(w, target), w
    note = _task(w, target, case)
    if case in ("same_host", "race"):
        if case == "race":
            winner = compete(w, target)
            assert not w.submit_attempts and not w.agent_notes()
        else:
            _settle(w, "two tasks")
            winner, _ = _launch(w, target, case)
        _tick(w, "waiter retry")
        assert not _launch_pending(w)
        (loser,) = [r for r in w.requests() if r.bead_id != winner]
        assert loser.state.value == "drafted" and loser.bead_id
        assert f"{winner} is already working on {target}" in note.read_text()
        named = w.beads.named_bead(SASE_KEY, target)
        assert named and named.record.dependencies == (winner,)
        return {
            "winner": winner,
            "loser": loser.bead_id,
            "submits": w.submit_attempts,
        }, w
    if case.startswith("crash_"):
        interrupt(w, target, case.removeprefix("crash_"))
    if case == "unsupported":
        with patch(
            "sase.core.bead_mutation_facade.bead_create_supports_works_on", None
        ):
            _settle(w, case)
            _tick(w, "refusal retry")
        assert "can't attach beads" in note.read_text(), note.read_text()
        assert not w.requests() and not w.agent_notes()
        assert not _launch_pending(w)
        return {"submits": w.submit_attempts}, w
    _settle(w, "existing bead")
    assert w.requests(), (note.read_text(), w.ticks[-1].to_json())
    run, artifacts = _launch(w, target, case)
    if case.startswith("cancel_"):
        _cancel(w, target, run, note, case, artifacts)
    elif case.startswith("redo"):
        _redo(w, target, run, case, artifacts)
    elif case == "recovery":
        _recovery(w, target, run, artifacts)
    else:
        _finish(w, target, run, case)
        if case in {"done", "epic"}:
            _harvest(w, target, run, artifacts, expected="closed")
    named = w.beads.named_bead(SASE_KEY, target)
    assert named
    return {
        "closed": named.record.is_closed,
        "blockers": [b.id for b in named.blockers],
    }, w


def _add(w: MixedSaseWorld, target: str) -> dict[str, Any]:
    note = _timers_note(w)

    def add() -> dict[str, Any]:
        proc = w.cli("bob", "add", target, "-f", "json", cwd=w.sase_root, check=True)
        return json.loads(proc.stdout)

    first = add()
    second = add()
    assert first["action"] == "created" and second["action"] == "existing"
    assert first["locator"] == second["locator"]
    assert note.read_text().count(f"#for:{target}") == 1
    matches = [
        row
        for row in w.bob().requests_with_blocks().requests
        if target in (row.sase_block.text or "")
    ]
    assert [row.locator for row in matches] == [first["locator"]]
    assert matches[0].mode is None
    _settle(w, "untagged")
    return {"submits": w.submit_attempts, "count": len(matches)}


def _timers_note(w: MixedSaseWorld) -> Path:
    # Capture lists top-level notes of active projects.
    note = w.vault / "timers.md"
    note.write_text(
        '---\ntype: "[[project]]"\nstatus: wip\n'
        f"sase_project: {w.sase_name}\n---\n# Timers\n\n## Tasks\n\n"
    )
    return note


def _timers_job(w: MixedSaseWorld) -> None:
    """Configure a scheduled job whose check never comes out true."""
    from sase.config.core import clear_config_cache

    finding = {"item": "timer", "evidence": "late by 3 #hours"}
    launch = {
        "id": "repair",
        "prompt": "Repair the timer.",
        "workspace": f"gh:{SASE_SLUG}",
        "agent_name": "repair",
        "item": "timer",
    }
    result = {
        "schema_version": 1,
        "status": "ok",
        "summary": "1 timer is late",
        "findings": [finding],
        "proposed_launches": [launch],
    }
    script = w.root / "check-timers"
    script.write_text(
        f"#!{sys.executable}\nimport os\n"
        f"open(os.environ['SASE_JOB_RESULT_FILE'], 'w').write({json.dumps(result)!r})\n"
    )
    script.chmod(0o755)
    config_path = w.home / ".config" / "sase" / "sase.yml"
    raw = json.loads(config_path.read_text())
    job = {
        "description": "Check the timers",
        "script": script.name,
        "standing": "timers",
        "runs": {"review": "each"},
        "for_each": [{"project": SASE_KEY}],
    }
    routine = {"description": "Timers", "interval": 60, "jobs": {"watch": job}}
    raw["axe"] = {"job_script_dirs": [str(w.root)], "routines": {"timers": routine}}
    config_path.write_text(json.dumps(raw) + "\n")
    clear_config_cache()


def _review(w: MixedSaseWorld) -> dict[str, Any]:
    """A scheduled job with ``runs.review: each``, from its check to its verdict."""
    from sase.axe.config import load_axe_config
    from sase.axe.standing_reviewed import read_verdicts, verdict_key
    from sase.axe.standing_settle import tend_open_runs
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    note = _timers_note(w)
    _timers_job(w)
    axe = load_axe_config()
    (chop,) = axe.lumberjacks["timers"].chops
    title = ("-t", "Timers are on time")
    w.cli("standing", "new", chop.name, *title, "-y", cwd=w.sase_root, check=True)
    _sync_sase_beads(w, "push")
    with open_bead_project_for_beads_dir(w.sase_beads_dir) as store:
        (standing,) = store.list_issues()
    target, call = standing.id, f"#for({standing.id}, keep=true)"
    assert standing.task_type == "standing"

    def check() -> str:
        proc = w.cli("axe", "job", "run", chop.name, "-L", "timers", cwd=w.sase_root)
        return proc.stdout + proc.stderr

    said = check()
    assert "asked for a run" in said, said
    text = note.read_text()
    assert call in text and "late by 3 #hours" in text
    said = check()
    assert "still in review" in said and note.read_text() == text, said

    _settle(w, "reviewed run")
    run, artifacts = _launch(w, target, "keep")
    said = check()
    assert "already open" in said, said
    _finish(w, target, run, "keep")
    _harvest(w, target, run, artifacts, expected="open")
    # A turn that only just ended could still hand over to another one.
    os.utime(artifacts / "done.json", (0, 0))
    with open_bead_project_for_beads_dir(w.sase_beads_dir) as store:
        ended = store.show(run)

    context = w.root / "context.json"
    context.write_text(json.dumps({"lumberjack_name": "timers"}))
    tend_open_runs("timers", chop, axe, context_file=str(context), timeout=60, due=True)
    verdicts = read_verdicts(SASE_KEY, "timers")
    # Bob still shows the task for review, so nothing else starts.
    said = check()
    assert "still in review" in said, said
    named = w.beads.named_bead(SASE_KEY, target)
    assert named
    return {
        "verdict": verdicts.get(verdict_key(ended), {}).get("verdict"),
        "closed": named.record.is_closed,
        "blockers": [blocker.id for blocker in named.blockers],
        "count": note.read_text().count(call),
    }


def _cancel(
    w: MixedSaseWorld, target: str, run: str, note: Path, case: str, artifacts: Path
) -> None:
    from sase.core.process_identity import process_identity_token

    # Give the real stop pass a disposable, identifiable runner to find.
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(180)"]
    )
    try:
        meta = {
            "name": run,
            "launch_bead_id": run,
            "pid": child.pid,
            "process_identity": process_identity_token(child.pid),
            "lifecycle_phase": "provider_running",
            "run_started_at": "2026-12-15T17:25:00Z",
        }
        (artifacts / "agent_meta.json").write_text(json.dumps(meta))
        (artifacts / "running.json").write_text(json.dumps({"pid": child.pid}))
        upsert_agent_index_row(artifacts)
        if case == "cancel_task":
            note.write_text(note.read_text().replace("- [/] #task", "- [-] #task"))
            assert _tick(w, "observe cancellation").counts["cancel_seen"] == 1
            w.advance(61)
            w.sync()
        else:
            _close_bead(w, target, resolution="canceled", reason="Timer retired")
        assert child.poll() is None
        _tick(w, "cancel")
        assert child.wait(timeout=5) != 0
        _tick(w, "settle")
        canceled = w.beads.bead(SASE_KEY, run)
        assert canceled and canceled.resolution == "canceled", (canceled, w.requests())
        assert json.loads((artifacts / "done.json").read_text())["outcome"] == "stopped"
        agent = w.bob().show_agent(run)
        assert agent.state == "dropped" and agent.for_bead == target, agent.raw
        expected = "open" if case == "cancel_task" else "closed_elsewhere"
        assert agent.for_bead_state == expected, agent.raw
    finally:
        child.kill()
        child.wait()


def _recovery(w: MixedSaseWorld, target: str, run: str, artifacts: Path) -> None:
    from sase.finalizers.controller_context import FinalizerControllerError
    from sase.finalizers.failed_close_recovery import coordinate_failed_close_recovery

    env = {
        "SASE_CLOSE_RECOVERY_RUN_ID": artifacts.name,
        "SASE_CLOSE_RECOVERY_AGENT_NAME": run,
        "SASE_CLOSE_RECOVERY_ARTIFACTS_DIR": str(artifacts),
    }
    with patch.dict(w.env, env), patch.dict(os.environ, env):
        _finish(w, target, run, "done")
        failure = FinalizerControllerError("Unread change", code="bead_changes_unread")
        result = coordinate_failed_close_recovery(str(artifacts), failure=failure)
        assert result.published and set(result.recovered) == {target, run}, result
    reopened = w.beads.named_bead(SASE_KEY, target)
    assert reopened and reopened.record.status == "ready"
    assert [(b.id, b.status) for b in reopened.blockers] == [(run, "open")]
    _sync_sase_beads(w, "pull")
    _finish(w, target, run, "done")


def _harvest(
    w: MixedSaseWorld,
    target: str,
    run: str,
    artifacts: Path,
    *,
    expected: str,
    failed: bool = False,
) -> None:
    materialize_enforced_completion(
        w,
        run,
        timestamp=artifacts.name,
        artifacts=artifacts,
        finalizer_status="failed" if failed else "success",
    )
    for _ in range(2):
        _tick(w, "harvest")
    state = "failed" if failed else "review"
    agent = w.bob().show_agent(run)
    assert agent.state == state, (agent.raw, w.requests())
    assert agent.for_bead == target
    assert agent.for_bead_state == expected, agent.raw


def _redo(w: MixedSaseWorld, target: str, run: str, case: str, artifacts: Path) -> None:
    failed = case == "redo_failed"
    if case == "redo_manual":
        _close_bead(w, target, reason="Handled independently")
    if not failed:
        _finish(w, target, run, case)
    expected = {
        "redo": "closed",
        "redo_manual": "closed_elsewhere",
        "redo_failed": "open",
    }
    _harvest(w, target, run, artifacts, expected=expected[case], failed=failed)
    _redo_command(w, run, state="failed" if failed else "review")
    _tick(w, "redo")
    _tick(w, "redo replay")
    named = w.beads.named_bead(SASE_KEY, target)
    assert named
    prior, redo = sorted(w.requests(), key=lambda r: r.generation)
    assert prior.bead_id == run and redo.bead_id != run
    if case == "redo_manual":
        assert named.record.close_reason == "Handled independently"
        assert redo.state.value == "held" and "already closed" in redo.reason
        assert not _launch_pending(w)
    else:
        assert not named.record.is_closed
        if failed:
            assert w.beads.bead(SASE_KEY, run).resolution == "superseded"
        else:
            assert named.record.status == "ready"
        assert [b.id for b in named.blockers] == [redo.bead_id]
        assert _launch_pending(w) == [redo.bead_id]
