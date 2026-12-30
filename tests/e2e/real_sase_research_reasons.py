"""Real-SASE end-to-end proofs for research reasons on plans, beads, redos, and prompts.

Follows ``run_approved_plans_proof_scenario`` in ``real_sase_plans.py``, using
source builds of ``sase``, ``sase-core``, ``sase-research-artifacts``, and
``sase-bob``, sandbox remotes, and the fake remote-visibility prober.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import textwrap
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from e2e.real_sase_plans import (
    _capture_approved_plan_launches,
    _close_bead,
    _create_child_epic_via_source,
    _create_real_plan_gate,
    _dispatch_plan_task,
    _draft_linked_task,
    _epic_plan_markdown,
    _in_cwd,
    _LiveProcesses,
    _materialize_turn,
    _MonotonicClock,
    _note_snapshot,
    _read_bead_in_checkout,
    _record_return,
    _release_live_workspace,
    _run_approved_plan_worker,
    _sandbox_remote_visibility,
    _sase_project_file,
    _settle_plan_gate,
    _setup_plans_world,
    _sync_checkout_sidecars,
    _tale_plan_markdown,
)
from e2e.real_sase_redo import FEEDBACK as REDO_FEEDBACK
from e2e.real_sase_redo import _redo_command
from e2e.real_sase_research import _research_trips, _sync_sase_beads
from e2e.real_sase_sandbox import SASE_KEY, SASE_SLUG, MixedSaseWorld


@contextmanager
def _temp_env(updates: Mapping[str, str | None]) -> Iterator[None]:
    prev = {key: os.environ.get(key) for key in updates}
    for key, value in updates.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for key, old in prev.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def _publish_research_report(
    mixed: MixedSaseWorld,
    *,
    relpath: str,
    title: str,
    body: str = "Detailed findings from the research swarm.\n",
) -> str:
    """Commit and push one report into the ``sase-lab`` research sidecar."""
    assert mixed.sase_root is not None
    research_dir = mixed.sase_root / "sase" / "repos" / "research"
    report_path = research_dir / relpath
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(f"# {title}\n\n{body}", encoding="utf-8")
    mixed._run(["git", "add", relpath], cwd=research_dir)
    mixed._run(["git", "commit", "-q", "-m", f"Publish {relpath}"], cwd=research_dir)
    mixed._run(["git", "push", "-q", "origin", "main"], cwd=research_dir)
    return f"research:{relpath}"


def _run_link_add_in_process(
    mixed: MixedSaseWorld,
    *,
    source_ref: str,
    relation: str,
    target_ref: str,
    why: str,
    visibility_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run ``sase.artifact_cli.link_ops.handle_link_add`` with fake visibility."""
    from sase.artifact_cli.link_ops import handle_link_add

    assert mixed.sase_root is not None
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    args = argparse.Namespace(
        source_ref=source_ref,
        relation=relation,
        target_ref=target_ref,
        why=why,
    )
    with (
        _in_cwd(mixed.sase_root),
        _sandbox_remote_visibility(visibility_overrides),
        contextlib.redirect_stdout(out_buf),
        contextlib.redirect_stderr(err_buf),
    ):
        rc = handle_link_add(args)
    return {
        "returncode": rc,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
    }


def _run_plan_propose_in_process(
    mixed: MixedSaseWorld,
    *,
    plan_path: Path,
    agent_name: str,
    artifacts_dir: Path,
    visibility_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run ``handle_plan_propose_command`` with fake visibility and capture output."""
    from sase.main.plan_propose_handler import handle_plan_propose_command

    assert mixed.sase_root is not None
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    rc = 0
    with (
        _in_cwd(mixed.sase_root),
        _temp_env(
            {
                "SASE_AGENT": "1",
                "SASE_AGENT_NAME": agent_name,
                "SASE_ARTIFACTS_DIR": str(artifacts_dir),
                "SASE_PROJECT_DIR": str(mixed.sase_root),
            }
        ),
        _sandbox_remote_visibility(visibility_overrides),
        contextlib.redirect_stdout(out_buf),
        contextlib.redirect_stderr(err_buf),
    ):
        try:
            handle_plan_propose_command(str(plan_path))
        except SystemExit as exc:
            rc = int(exc.code) if isinstance(exc.code, int) else 1
    return {
        "returncode": rc,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
    }


def _run_plan_validate_in_process(
    mixed: MixedSaseWorld,
    *,
    plan_path: Path,
    agent_name: str,
    artifacts_dir: Path,
    visibility_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run ``handle_plan_validate_command --json`` with fake visibility."""
    from sase.main.plan_validate_handler import handle_plan_validate_command

    assert mixed.sase_root is not None
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    args = argparse.Namespace(
        plan_file=str(plan_path),
        json=True,
        quiet=False,
        explain=False,
    )
    rc = 0
    with (
        _in_cwd(mixed.sase_root),
        _temp_env(
            {
                "SASE_AGENT": "1",
                "SASE_AGENT_NAME": agent_name,
                "SASE_ARTIFACTS_DIR": str(artifacts_dir),
                "SASE_PROJECT_DIR": str(mixed.sase_root),
            }
        ),
        _sandbox_remote_visibility(visibility_overrides),
        contextlib.redirect_stdout(out_buf),
        contextlib.redirect_stderr(err_buf),
    ):
        try:
            handle_plan_validate_command(args)
        except SystemExit as exc:
            rc = int(exc.code) if isinstance(exc.code, int) else 1
    stdout = out_buf.getvalue()
    payload = json.loads(stdout) if stdout.strip() else None
    return {
        "returncode": rc,
        "stdout": stdout,
        "stderr": err_buf.getvalue(),
        "payload": payload,
    }


def _clone_second_checkout_without_research(mixed: MixedSaseWorld, dest: Path) -> Path:
    """Create a second checkout synced from sandbox remotes with no research repo."""
    from e2e.real_sase_plans import _clone_second_checkout

    checkout = _clone_second_checkout(mixed, dest)
    research_dir = checkout / "sase" / "repos" / "research"
    if research_dir.exists():
        raise AssertionError(f"second checkout unexpectedly has {research_dir}")
    return checkout


def _store_contains_marker(
    mixed: MixedSaseWorld, *, role: str, marker: str
) -> list[str]:
    """Scan working trees, hidden clones, and bare remotes of *role* for *marker*."""
    from sase.linked_repos import hidden_sidecar_clone_dir

    assert mixed.sase_root is not None
    hits: list[str] = []
    candidates: list[Path] = [
        mixed.sase_root / "sase" / "repos" / role,
        Path(hidden_sidecar_clone_dir(SASE_KEY, role)),
        mixed.root / "sidecar-bares" / SASE_KEY / f"{role}.git",
    ]
    if role == "beads" and mixed.sase_beads_dir is not None:
        candidates.append(mixed.sase_beads_dir)

    seen: set[Path] = set()
    for root in candidates:
        resolved = root.resolve()
        if resolved in seen or not resolved.exists():
            continue
        seen.add(resolved)
        if resolved.is_dir():
            for path in sorted(resolved.rglob("*")):
                if ".git" in path.parts and not str(resolved).endswith(".git"):
                    continue
                if marker in path.name:
                    hits.append(f"path:{path}")
                if path.is_file():
                    try:
                        text = path.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    if marker in text:
                        hits.append(f"file:{path}")
            is_git = (resolved / ".git").exists() or (resolved / "HEAD").is_file()
            if is_git:
                log = subprocess.run(
                    ["git", "log", "--all", "-p"],
                    cwd=resolved,
                    env=dict(mixed.env),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                if marker in log.stdout:
                    hits.append(f"git-log:{resolved}")
    return hits


def run_research_plan_and_bead_proof_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove cases 1, 2, and 3: direct vs tale, epic + phase, and second checkout."""
    from bob_sase.linked_section import PLAN_RULE

    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    project_file = _sase_project_file(mixed)
    live = _LiveProcesses()
    try:
        tale_report_title = "Letting a new agent finish a failed Bob task"
        tale_report_ref = _publish_research_report(
            mixed,
            relpath="202612/takeover_rules/takeover_rules__final.md",
            title=tale_report_title,
            body="Defines the takeover lifecycle and both refusal boundaries.\n",
        )
        epic_report_title = "Staging multi-phase rollouts safely"
        epic_report_ref = _publish_research_report(
            mixed,
            relpath="202612/phase_rollout/phase_rollout__final.md",
            title=epic_report_title,
            body="Documents wave ordering and rollback safeguards for epics.\n",
        )

        launched = _dispatch_plan_task(
            mixed,
            title="Implement failed-run takeover rules",
            clock=clock,
            live_procs=live,
            workspace_num=7,
            block_id="task-a",
        )
        task_a_id = launched["bead_id"]

        # Case 1a: direct research link shows direct reason before approval.
        direct_why = "Initial lead findings before a plan exists"
        link_result = _run_link_add_in_process(
            mixed,
            source_ref=f"bead:{task_a_id}",
            relation="derives-from",
            target_ref=tale_report_ref,
            why=direct_why,
        )
        if link_result["returncode"] != 0:
            raise AssertionError(f"direct link add failed: {link_result!r}")

        _sync_checkout_sidecars(mixed, mixed.sase_root)
        before_text, before_json = _read_bead_in_checkout(
            mixed, mixed.sase_root, task_a_id, "Read direct research before approval"
        )
        expected_tale_read_cmd = f'sase artifact read {tale_report_ref} "<why>"'
        for snippet in (
            "RESEARCH (1)",
            f"∴ {tale_report_title}",
            direct_why,
            f"→ {expected_tale_read_cmd}",
        ):
            if snippet not in before_text:
                raise AssertionError(
                    f"missing {snippet!r} before approval:\n{before_text}"
                )
        if "from plan:" in before_text or "LINKS (" in before_text:
            raise AssertionError(
                f"unexpected plan source or duplicate link before approval:\n"
                f"{before_text}"
            )

        # Unapproved proposal citing the same report with a draft reason must not
        # replace the direct link's reason.
        unapproved_why = "Draft proposal reason that must stay hidden before approval"
        proposal_plan = mixed.root / "plans_staging" / "unapproved_research_tale.md"
        proposal_plan.parent.mkdir(parents=True, exist_ok=True)
        proposal_plan.write_text(
            _tale_plan_markdown(
                "Unapproved takeover tale",
                bead=task_a_id,
                goal="Draft proposal",
                research=[(tale_report_ref, unapproved_why)],
            ),
            encoding="utf-8",
        )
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
                feedback="Tighten the takeover rules",
                creator_live=False,
            )
        _release_live_workspace(project_file, workspace_num=7, workflow=None)
        if proposal_launches:
            raise AssertionError(
                f"unapproved proposal launched worker: {proposal_launches!r}"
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
        _sync_checkout_sidecars(mixed, mixed.sase_root)
        unapproved_text, unapproved_json = _read_bead_in_checkout(
            mixed,
            mixed.sase_root,
            task_a_id,
            "Read direct research while proposal is unapproved",
        )
        if unapproved_why in unapproved_text or direct_why not in unapproved_text:
            raise AssertionError(
                f"unapproved proposal leaked into RESEARCH:\n{unapproved_text}"
            )

        # Case 1b: approving a tale naming the same report deduplicates to one
        # entry with the plan's reason.
        tale_why = "Sets the takeover rules and the two refusals this tale builds"
        tale_plan = mixed.root / "plans_staging" / "approved_research_tale.md"
        tale_plan.write_text(
            _tale_plan_markdown(
                "Implement failed-run takeover rules",
                bead=task_a_id,
                goal="Deliver the takeover lifecycle and both refusal checks",
                research=[(tale_report_ref, tale_why)],
            ),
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
            raise AssertionError(f"expected 1 tale launch, got {tale_launches!r}")
        tale_project_key, tale_plan_ref = tale_launches[0]
        tale_worker_rc = _run_approved_plan_worker(tale_project_key, tale_plan_ref)
        if tale_worker_rc != 0:
            raise AssertionError(
                f"tale approved_plan_links failed: rc={tale_worker_rc}"
            )

        _sync_checkout_sidecars(mixed, mixed.sase_root)
        after_tale_text, after_tale_json = _read_bead_in_checkout(
            mixed, mixed.sase_root, task_a_id, "Read approved tale research on task A"
        )
        for snippet in (
            "APPROVED PLANS (1)",
            "RESEARCH (1)",
            f"∴ {tale_report_title}",
            tale_why,
            f"from {tale_plan_ref}",
            f"→ {expected_tale_read_cmd}",
        ):
            if snippet not in after_tale_text:
                raise AssertionError(
                    f"missing {snippet!r} after tale approval:\n{after_tale_text}"
                )
        if direct_why in after_tale_text or "LINKS (" in after_tale_text:
            raise AssertionError(
                f"direct reason or duplicate link survived tale approval:\n"
                f"{after_tale_text}"
            )

        bead_b = _draft_linked_task(
            mixed,
            title="Follow up on failed-run takeover rules",
            target_block="task-a",
            block_id="task-b",
        )
        if PLAN_RULE not in bead_b["description"]:
            raise AssertionError(
                f"missing updated PLAN_RULE on linked task B:\n{bead_b['description']}"
            )

        # Case 2: approved epic and its phase bead show epic plan's research
        # without `(legend plan)`.
        _sync_checkout_sidecars(mixed, mixed.sase_root)
        epic_why = "Sets the two-phase rollout boundary and rollback safeguard"
        epic_plan = mixed.root / "plans_staging" / "approved_research_epic.md"
        epic_plan.write_text(
            _epic_plan_markdown(
                parent_bead=task_a_id,
                title="Roll out takeover phases safely",
                goal="Deliver both ordered rollout slices under task A",
                research=[(epic_report_ref, epic_why)],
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
                filename="approved_research_epic.md",
                title="Roll out takeover phases safely",
                goal="Deliver both ordered rollout slices under task A",
                research=[(epic_report_ref, epic_why)],
            )
        epic_id = str(created["epic_id"])
        phase_id = str(created["phase_ids"][0])
        if len(epic_launches) != 1:
            raise AssertionError(f"expected 1 epic launch, got {epic_launches!r}")
        epic_project_key, epic_plan_ref = epic_launches[0]
        epic_worker_rc = _run_approved_plan_worker(epic_project_key, epic_plan_ref)
        if epic_worker_rc != 0:
            raise AssertionError(
                f"epic approved_plan_links failed: rc={epic_worker_rc}"
            )

        _sync_checkout_sidecars(mixed, mixed.sase_root)
        expected_epic_read_cmd = f'sase artifact read {epic_report_ref} "<why>"'
        epic_text, epic_json = _read_bead_in_checkout(
            mixed, mixed.sase_root, epic_id, "Read epic research"
        )
        phase_text, phase_json = _read_bead_in_checkout(
            mixed, mixed.sase_root, phase_id, "Read phase research"
        )
        for label, text in (("epic", epic_text), ("phase", phase_text)):
            for snippet in (
                "RESEARCH (1)",
                f"∴ {epic_report_title}",
                epic_why,
                f"from {epic_plan_ref}",
                f"→ {expected_epic_read_cmd}",
            ):
                if snippet not in text:
                    raise AssertionError(f"missing {snippet!r} on {label}:\n{text}")
            if "(legend plan)" in text:
                raise AssertionError(f"unexpected (legend plan) on {label}:\n{text}")

        # Case 3: a second checkout without the report (and with its own clean
        # SASE_HOME holding no hidden research clone) shows the ref and reason
        # without fetching.
        second_checkout = _clone_second_checkout_without_research(
            mixed, mixed.root / "second-checkout"
        )
        _sync_checkout_sidecars(mixed, second_checkout)
        second_sase_home = mixed.root / "second-sase-home"
        second_sase_home.mkdir(parents=True, exist_ok=True)
        second_env = {"SASE_HOME": str(second_sase_home)}

        second_task_text, second_task_json = _read_bead_in_checkout(
            mixed,
            second_checkout,
            task_a_id,
            "Read task A in second checkout without research",
            env_overrides=second_env,
        )
        second_epic_text, second_epic_json = _read_bead_in_checkout(
            mixed,
            second_checkout,
            epic_id,
            "Read epic in second checkout without research",
            env_overrides=second_env,
        )
        second_phase_text, second_phase_json = _read_bead_in_checkout(
            mixed,
            second_checkout,
            phase_id,
            "Read phase in second checkout without research",
            env_overrides=second_env,
        )
        for snippet in (
            "RESEARCH (2)",
            f"∴ {tale_report_ref}",
            tale_why,
            f"∴ {epic_report_ref}",
            epic_why,
        ):
            if snippet not in second_task_text:
                raise AssertionError(
                    f"missing {snippet!r} in second checkout task read:\n"
                    f"{second_task_text}"
                )
        for title in (tale_report_title, epic_report_title):
            if title in second_task_text:
                raise AssertionError(
                    f"second checkout unexpectedly resolved title {title!r}:\n"
                    f"{second_task_text}"
                )
        for label, text in (("epic", second_epic_text), ("phase", second_phase_text)):
            for snippet in (
                "RESEARCH (1)",
                f"∴ {epic_report_ref}",
                epic_why,
                f"from {epic_plan_ref}",
            ):
                if snippet not in text:
                    raise AssertionError(
                        f"missing {snippet!r} in second checkout {label}:\n{text}"
                    )
            if epic_report_title in text or "(legend plan)" in text:
                raise AssertionError(
                    f"unexpected title or (legend plan) in second checkout {label}:\n"
                    f"{text}"
                )
        fetched_research = list(second_sase_home.rglob("*research*"))
        if (
            fetched_research
            or (second_checkout / "sase" / "repos" / "research").exists()
        ):
            raise AssertionError(
                f"bead read in second checkout fetched research: {fetched_research!r}"
            )

        trips = _research_trips(mixed)
        if any(trips.values()):
            raise AssertionError(f"unexpected trips: {trips!r}")

        return (
            {
                "scenario": "research_plan_and_bead_proof",
                "task_a_id": task_a_id,
                "epic_id": epic_id,
                "phase_id": phase_id,
                "tale_plan_ref": tale_plan_ref,
                "epic_plan_ref": epic_plan_ref,
                "tale_report_ref": tale_report_ref,
                "tale_report_title": tale_report_title,
                "epic_report_ref": epic_report_ref,
                "epic_report_title": epic_report_title,
                "direct_why": direct_why,
                "unapproved_why": unapproved_why,
                "tale_why": tale_why,
                "epic_why": epic_why,
                "before_text": before_text,
                "before_research": before_json.get("research"),
                "unapproved_text": unapproved_text,
                "unapproved_research": unapproved_json.get("research"),
                "after_tale_text": after_tale_text,
                "after_tale_research": after_tale_json.get("research"),
                "bead_b_description": bead_b["description"],
                "epic_text": epic_text,
                "epic_research": epic_json.get("research"),
                "phase_text": phase_text,
                "phase_research": phase_json.get("research"),
                "second_task_text": second_task_text,
                "second_task_research": second_task_json.get("research"),
                "second_epic_text": second_epic_text,
                "second_epic_research": second_epic_json.get("research"),
                "second_phase_text": second_phase_text,
                "second_phase_research": second_phase_json.get("research"),
                "second_fetched_research": [str(p) for p in fetched_research],
                "trips": trips,
            },
            mixed,
        )
    finally:
        live.close()


def _dispatch_direct_sase_task(
    mixed: MixedSaseWorld, *, title: str, block_id: str
) -> dict[str, Any]:
    """Dispatch one direct ``#agent`` task in ``sase-lab`` through its Launch gate."""
    assert mixed.vault is not None
    note_path = mixed.vault / "areas" / "sase-lab.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    line = f"- [ ] #task {title} #agent ^{block_id}\n"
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
    if t1.errors:
        raise AssertionError(f"observe tick failed: {t1.errors}")
    mixed.advance(61)
    t2 = mixed.tick()
    if t2.errors:
        raise AssertionError(f"dispatch tick failed: {t2.errors}")
    reqs = [r for r in mixed.requests() if r.generation == 1]
    if len(reqs) != 1 or not reqs[0].gate_request_id:
        raise AssertionError(f"expected pending Launch gate for gen 1, got {reqs!r}")
    outcome = mixed.answer_launch(reqs[0].gate_request_id)
    if outcome.status != "ok":
        raise AssertionError(f"gen 1 Launch answer failed: {outcome.to_json()}")
    t3 = mixed.tick()
    if t3.errors:
        raise AssertionError(f"post-launch tick failed: {t3.errors}")
    req = next(r for r in mixed.requests() if r.generation == 1)
    if not req.bead_id:
        raise AssertionError(f"gen 1 has no bound bead_id: {req!r}")
    return {"request_id": req.request_id, "bead_id": req.bead_id}


def run_research_redo_proof_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove case 4: interrupted redo recovers when its bead already links research."""
    from unittest.mock import patch

    from sase.bead.project import BeadProject
    from sase.bead.store_locator import open_bead_project_for_beads_dir
    from sase.bead.sync import bead_store_git_root

    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    assert mixed.sase_beads_dir is not None
    assert mixed.sase_op is not None

    report_title = "Diagnosing irrigation timer drift"
    report_why = "Explains why the timer check failed on retries"
    report_ref = _publish_research_report(
        mixed,
        relpath="202612/timer_drift/timer_drift__final.md",
        title=report_title,
        body="Documents the drift window and retry verification steps.\n",
    )

    gen1 = _dispatch_direct_sase_task(
        mixed, title="Repair the irrigation timer", block_id="redo-research"
    )
    prior_id = str(gen1["bead_id"])

    # Move gen 1 to settled Review in Bob.
    _sync_sase_beads(mixed, "pull")
    _sync_checkout_sidecars(mixed, mixed.sase_root)
    upd = mixed.cli(
        "bead", "update", prior_id, "-s", "in_progress", cwd=mixed.sase_root
    )
    if upd.returncode != 0:
        raise AssertionError(
            f"failed to move {prior_id} in_progress: {upd.stderr or upd.stdout}"
        )
    _sync_checkout_sidecars(mixed, mixed.sase_root)
    _record_return(
        mixed,
        bead_id=prior_id,
        summary="Repaired timer drift",
        verify="Checked timer schedule",
        evidence=("abcdef1",),
    )
    _close_bead(mixed, prior_id)
    _materialize_turn(
        project_key=SASE_KEY,
        project_file=_sase_project_file(mixed),
        workspace_dir=mixed.sase_root,
        agent_name=prior_id,
        workflow_name=prior_id,
        timestamp=clock.next_ts(),
        state="settled",
    )
    for _ in range(2):
        tick = mixed.tick()
        if tick.errors:
            raise AssertionError(f"gen 1 review tick failed: {tick.errors}")
    prior_note = _note_snapshot(mixed, prior_id)
    if prior_note["state"] != "review":
        raise AssertionError(f"gen 1 did not reach Review: {prior_note!r}")

    # Request redo via real debug bob.
    redo_out = _redo_command(mixed, prior_id)
    change_id = str(redo_out["payload"]["change_request"]["id"])

    # Interrupt generation 2 right after create, before writing derives-from bead:.
    real_add_link = BeadProject.add_link
    interrupted: list[tuple[str, str, str, str]] = []
    interrupted_dirs: list[Path] = []

    def _interrupt_link(
        project: Any,
        issue_id: str,
        target_ref: str,
        relation: str,
        description: str,
        *,
        origin: str = "manual",
    ) -> Any:
        if relation == "derives-from":
            interrupted.append((issue_id, target_ref, relation, origin))
            interrupted_dirs.append(Path(project.beads_dir).resolve())
            raise RuntimeError("fixture interruption before derived link write")
        return real_add_link(
            project, issue_id, target_ref, relation, description, origin=origin
        )

    with patch.object(BeadProject, "add_link", _interrupt_link):
        mixed.tick()

    if len(interrupted) != 1 or len(interrupted_dirs) != 1:
        raise AssertionError(
            f"expected 1 interrupted link write, got {interrupted!r} "
            f"in {interrupted_dirs!r}"
        )
    reserved = next(r for r in mixed.requests() if r.generation == 2)
    if (
        reserved.state.value != "reserved"
        or reserved.bead_id is not None
        or reserved.redo_change_id != change_id
    ):
        raise AssertionError(f"unexpected gen 2 state after interrupt: {reserved!r}")

    # Locate the orphan gen 2 bead in the machine store where create wrote it,
    # then commit and push it so real `link add` can attach a research link
    # before redo recovery runs.
    machine_beads_dir = interrupted_dirs[0]
    with open_bead_project_for_beads_dir(machine_beads_dir) as proj:
        matches = [
            issue
            for issue in proj.list_issues()
            if issue.external_ref == reserved.external_ref
        ]
    if len(matches) != 1:
        raise AssertionError(f"expected 1 orphan redo bead, got {matches!r}")
    next_id = str(matches[0].id)
    if interrupted[0] != (next_id, f"bead:{prior_id}", "derives-from", "derived"):
        raise AssertionError(f"unexpected interrupted link args: {interrupted!r}")

    op_git_root = bead_store_git_root(machine_beads_dir)
    assert op_git_root is not None
    status = mixed._run(["git", "status", "--porcelain"], cwd=op_git_root)
    if status.stdout.strip():
        mixed._run(["git", "add", "-A"], cwd=op_git_root)
        mixed._run(
            ["git", "commit", "-q", "-m", f"chore(beads): orphan redo bead {next_id}"],
            cwd=op_git_root,
        )
        mixed._run(["git", "push", "-q", "origin", "main"], cwd=op_git_root)

    # Sync the checkout sidecar, then link the orphan redo bead to the research
    # report via real `link add`.
    _sync_sase_beads(mixed, "pull")
    _sync_checkout_sidecars(mixed, mixed.sase_root)
    link_result = _run_link_add_in_process(
        mixed,
        source_ref=f"bead:{next_id}",
        relation="derives-from",
        target_ref=report_ref,
        why=report_why,
    )
    if link_result["returncode"] != 0:
        raise AssertionError(f"link add on orphan redo bead failed: {link_result!r}")
    mixed._run(["git", "pull", "-q", "--ff-only", "origin", "main"], cwd=op_git_root)
    _sync_sase_beads(mixed, "pull")
    _sync_checkout_sidecars(mixed, mixed.sase_root)

    with open_bead_project_for_beads_dir(machine_beads_dir) as proj:
        orphan_issue = proj.show(next_id)
        if not any(
            link.relation == "derives-from"
            and link.direction == "out"
            and link.target_ref == report_ref
            for link in orphan_issue.links
        ):
            raise AssertionError(
                f"machine store missing research link on {next_id}: "
                f"{orphan_issue.links!r}"
            )

    before_recovery_text, before_recovery_json = _read_bead_in_checkout(
        mixed,
        mixed.sase_root,
        next_id,
        "Verify research link exists before redo recovery",
    )
    if report_why not in before_recovery_text:
        raise AssertionError(
            f"research link missing on orphan {next_id}:\n{before_recovery_text}"
        )

    # Recovery tick must ignore the research link, repair derives-from bead:<prior>,
    # and bind generation 2 cleanly.
    link_writes: list[tuple[str, str, str, str]] = []

    def _record_link(
        project: Any,
        issue_id: str,
        target_ref: str,
        relation: str,
        description: str,
        *,
        origin: str = "manual",
    ) -> Any:
        if relation == "derives-from":
            link_writes.append((issue_id, target_ref, relation, origin))
        return real_add_link(
            project, issue_id, target_ref, relation, description, origin=origin
        )

    with patch.object(BeadProject, "add_link", _record_link):
        recovered_tick = mixed.tick()

    if recovered_tick.errors:
        raise AssertionError(
            f"redo recovery failed with existing research link: {recovered_tick.errors}"
        )
    if link_writes != [(next_id, f"bead:{prior_id}", "derives-from", "derived")]:
        raise AssertionError(f"unexpected recovery link writes: {link_writes!r}")

    recovered_req = next(r for r in mixed.requests() if r.generation == 2)
    if recovered_req.bead_id != next_id or recovered_req.redo_change_id != change_id:
        raise AssertionError(f"gen 2 did not bind after recovery: {recovered_req!r}")

    # One more tick confirms idempotency once both research + bead links exist.
    replay_tick = mixed.tick()
    if replay_tick.errors:
        raise AssertionError(f"post-recovery tick failed: {replay_tick.errors}")

    _sync_sase_beads(mixed, "pull")
    _sync_checkout_sidecars(mixed, mixed.sase_root)
    after_text, after_json = _read_bead_in_checkout(
        mixed,
        mixed.sase_root,
        next_id,
        "Verify both research and bead redo lineage after recovery",
    )
    for snippet in (
        "RESEARCH (1)",
        f"∴ {report_title}",
        report_why,
        "LINKS (1)",
        f"bead:{prior_id}",
    ):
        if snippet not in after_text:
            raise AssertionError(
                f"missing {snippet!r} on recovered redo bead {next_id}:\n{after_text}"
            )
    issue_payload = after_json.get("issue") or {}
    if REDO_FEEDBACK not in str(
        (issue_payload.get("task_type_fields") or {}).get("requested_changes") or ""
    ):
        raise AssertionError(f"redo feedback missing on {next_id}: {after_json!r}")

    trips = _research_trips(mixed)
    if any(trips.values()):
        raise AssertionError(f"unexpected trips: {trips!r}")

    return (
        {
            "scenario": "research_redo_proof",
            "prior_id": prior_id,
            "next_id": next_id,
            "change_id": change_id,
            "report_ref": report_ref,
            "report_title": report_title,
            "report_why": report_why,
            "interrupted_write": list(interrupted[0]),
            "recovered_link_write": list(link_writes[0]),
            "recovered_state": recovered_req.state.value,
            "before_recovery_research": before_recovery_json.get("research"),
            "after_text": after_text,
            "after_research": after_json.get("research"),
            "after_links": after_json.get("artifact_links"),
            "trips": trips,
        },
        mixed,
    )


def run_research_private_refusal_proof_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove case 5: private report refused by propose and link add on public stores."""
    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None
    live = _LiveProcesses()
    try:
        marker = "private_board_briefing_7419"
        private_ref = _publish_research_report(
            mixed,
            relpath=f"202612/{marker}/{marker}__final.md",
            title="Confidential board briefing",
            body="Private staffing analysis that must never leak to public repos.\n",
        )

        launched = _dispatch_plan_task(
            mixed,
            title="Public task with private research refusal",
            clock=clock,
            live_procs=live,
            workspace_num=7,
            block_id="task-priv",
        )
        task_id = str(launched["bead_id"])
        planner_dir = Path(launched["planner_turn"]["artifacts_dir"])
        _release_live_workspace(
            _sase_project_file(mixed), workspace_num=7, workflow=None
        )

        private_plan = mixed.root / "plans_staging" / "private_report_tale.md"
        private_plan.parent.mkdir(parents=True, exist_ok=True)
        private_plan.write_text(
            _tale_plan_markdown(
                "Public plan referencing private report",
                bead=task_id,
                goal="Must be refused before archiving or linking",
                research=[(private_ref, "Sets the confidential constraints")],
            ),
            encoding="utf-8",
        )

        # Fake visibility prober: research is private while plans and beads are public.
        private_research_visibility = {f"{SASE_SLUG}--research": "private"}

        propose_result = _run_plan_propose_in_process(
            mixed,
            plan_path=private_plan,
            agent_name=task_id,
            artifacts_dir=planner_dir,
            visibility_overrides=private_research_visibility,
        )
        if propose_result["returncode"] == 0:
            raise AssertionError(
                f"propose unexpectedly accepted private report: {propose_result!r}"
            )
        if "research-private" not in propose_result["stderr"]:
            raise AssertionError(
                f"propose refusal missing research-private: {propose_result!r}"
            )
        if marker in propose_result["stdout"] or marker in propose_result["stderr"]:
            raise AssertionError(
                f"propose refusal leaked private report name: {propose_result!r}"
            )
        from sase.agent.staged_handoff import read_staged_handoff

        if read_staged_handoff(str(planner_dir)) is not None:
            raise AssertionError("refused propose unexpectedly wrote a staged handoff")
        staged_files = [
            p.name
            for p in planner_dir.iterdir()
            if ("staged" in p.name or "handoff" in p.name)
            and not p.name.endswith(".lock")
        ]
        if staged_files:
            raise AssertionError(
                f"refused propose unexpectedly wrote staged files: {staged_files!r}"
            )

        link_result = _run_link_add_in_process(
            mixed,
            source_ref=f"bead:{task_id}",
            relation="derives-from",
            target_ref=private_ref,
            why="Sets the confidential constraints",
            visibility_overrides=private_research_visibility,
        )
        if link_result["returncode"] == 0:
            raise AssertionError(
                f"link add unexpectedly accepted private report: {link_result!r}"
            )
        if (
            "private" not in link_result["stderr"]
            or "public" not in link_result["stderr"]
        ):
            raise AssertionError(
                f"link add refusal missing private/public detail: {link_result!r}"
            )
        if marker in link_result["stdout"] or marker in link_result["stderr"]:
            raise AssertionError(
                f"link add refusal leaked private report name: {link_result!r}"
            )

        _sync_checkout_sidecars(mixed, mixed.sase_root)
        bead_text, bead_json = _read_bead_in_checkout(
            mixed, mixed.sase_root, task_id, "Verify refused private report absent"
        )
        if marker in bead_text or marker in json.dumps(bead_json):
            raise AssertionError(
                f"private report leaked into bead read output:\n{bead_text}"
            )

        plans_hits = _store_contains_marker(mixed, role="plans", marker=marker)
        beads_hits = _store_contains_marker(mixed, role="beads", marker=marker)
        if plans_hits or beads_hits:
            raise AssertionError(
                f"private report name leaked into public store(s): "
                f"plans={plans_hits!r}, beads={beads_hits!r}"
            )

        trips = _research_trips(mixed)
        if any(trips.values()):
            raise AssertionError(f"unexpected trips: {trips!r}")

        return (
            {
                "scenario": "research_private_refusal_proof",
                "task_id": task_id,
                "marker": marker,
                "propose_returncode": propose_result["returncode"],
                "propose_stderr": propose_result["stderr"],
                "propose_stdout": propose_result["stdout"],
                "link_returncode": link_result["returncode"],
                "link_stderr": link_result["stderr"],
                "link_stdout": link_result["stdout"],
                "plans_hits": plans_hits,
                "beads_hits": beads_hits,
                "bead_research": bead_json.get("research"),
                "trips": trips,
            },
            mixed,
        )
    finally:
        live.close()


def run_research_plan_macro_proof_scenario(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    """Prove case 6: shipped ``#research/plan`` entry validates cleanly."""
    import sase_research_artifacts
    from sase.core.agent_artifact_paths import canonical_agent_artifact_path
    from sase.macro.loader_sources_plugins import load_macros_from_plugins
    from sase.main._plan_propose_validation import validate_plan_text

    ctx = _setup_plans_world(world_root, bob_bin, gateway_gate_id=True)
    mixed: MixedSaseWorld = ctx["mixed"]
    clock: _MonotonicClock = ctx["clock"]
    assert mixed.sase_root is not None

    report_ref = _publish_research_report(
        mixed,
        relpath="202612/macro_contract/macro_contract__final.md",
        title="Shipped research plan macro contract",
        body="Verifies the YAML snippet in #research/plan validates cleanly.\n",
    )

    macros = load_macros_from_plugins()
    if "research/plan" not in macros:
        raise AssertionError(
            f"shipped #research/plan macro not loaded; got {sorted(macros)!r}"
        )
    macro_content = macros["research/plan"].content
    match = re.search(r"```yaml\n(.*?)\n[ \t]*```", macro_content, re.DOTALL)
    if match is None:
        raise AssertionError("shipped #research/plan macro missing YAML entry block")
    raw_snippet = textwrap.dedent(match.group(1)).strip()
    if (
        "<research label>" not in raw_snippet
        or "<what this plan takes from the report>" not in raw_snippet
    ):
        raise AssertionError(f"unexpected #research/plan YAML template:\n{raw_snippet}")

    why = "Sets the takeover rules and the two refusals"
    research_yaml = raw_snippet.replace("<research label>", report_ref).replace(
        "<what this plan takes from the report>", why
    )

    # Record an audited read in the planner's session so validate sees a clean read.
    planner_name = "macro-planner"
    planner_ts = clock.next_ts()
    planner_dir = Path(canonical_agent_artifact_path(SASE_KEY, "ace-run", planner_ts))
    planner_dir.mkdir(parents=True, exist_ok=True)
    read_env = {
        "SASE_AGENT": "1",
        "SASE_AGENT_NAME": planner_name,
        "SASE_ARTIFACTS_DIR": str(planner_dir),
        "SASE_PROJECT_DIR": str(mixed.sase_root),
    }
    prev_env = {k: mixed.env.get(k) for k in read_env}
    mixed.env.update(read_env)
    try:
        read_proc = mixed.cli(
            "artifact",
            "read",
            report_ref,
            "Read report before validating #research/plan entry",
            cwd=mixed.sase_root,
            check=True,
        )
    finally:
        for k, v in prev_env.items():
            if v is None:
                mixed.env.pop(k, None)
            else:
                mixed.env[k] = v
    if "Shipped research plan macro contract" not in read_proc.stdout:
        raise AssertionError(f"artifact read missed report body: {read_proc.stdout!r}")

    tale_text = (
        "---\n"
        "tier: tale\n"
        "title: Validate shipped research plan snippet\n"
        "goal: Confirm #research/plan entry validates with no inert warning\n"
        f"{research_yaml}\n"
        "size: small\n"
        "---\n"
        "# Plan\n\n"
        "Implement the change directly.\n"
    )
    epic_text = (
        "---\n"
        "tier: epic\n"
        "title: Validate shipped research plan epic snippet\n"
        "goal: Confirm #research/plan entry validates on epics too\n"
        f"{research_yaml}\n"
        "phases:\n"
        "  - id: first\n"
        "    title: First phase\n"
        "    depends_on: []\n"
        '    description: "first: deliver the first slice."\n'
        "    size: small\n"
        "---\n"
        "# Plan\n\n"
        "Deliver the epic.\n"
    )

    staging = mixed.root / "plans_staging"
    staging.mkdir(parents=True, exist_ok=True)
    tale_path = staging / "macro_tale.md"
    epic_path = staging / "macro_epic.md"
    tale_path.write_text(tale_text, encoding="utf-8")
    epic_path.write_text(epic_text, encoding="utf-8")

    tale_cli = _run_plan_validate_in_process(
        mixed,
        plan_path=tale_path,
        agent_name=planner_name,
        artifacts_dir=planner_dir,
    )
    epic_cli = _run_plan_validate_in_process(
        mixed,
        plan_path=epic_path,
        agent_name=planner_name,
        artifacts_dir=planner_dir,
    )
    for label, res in (("tale", tale_cli), ("epic", epic_cli)):
        if res["returncode"] != 0:
            raise AssertionError(f"{label} validate failed: {res!r}")
        payload = res["payload"]
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise AssertionError(f"{label} validate payload not ok: {payload!r}")
        if payload.get("diagnostics"):
            raise AssertionError(
                f"{label} validate emitted diagnostics: {payload['diagnostics']!r}"
            )
        if (
            "research-inert-field" in res["stdout"]
            or "research-inert-field" in res["stderr"]
        ):
            raise AssertionError(
                f"{label} validate emitted research-inert-field: {res!r}"
            )

    with (
        _in_cwd(mixed.sase_root),
        _temp_env(read_env),
        _sandbox_remote_visibility(),
    ):
        tale_validated = validate_plan_text(tale_text, "tale", str(planner_dir))
        epic_validated = validate_plan_text(epic_text, "epic", str(planner_dir))
    for label, result in (("tale", tale_validated), ("epic", epic_validated)):
        if not result.ok or result.plan is None or result.diagnostics:
            raise AssertionError(
                f"{label} validate_plan_text failed or warned: {result!r}"
            )
        if result.plan.research_entries != ((report_ref, why),):
            raise AssertionError(
                f"{label} research_entries mismatch: {result.plan.research_entries!r}"
            )

    trips = _research_trips(mixed)
    if any(trips.values()):
        raise AssertionError(f"unexpected trips: {trips!r}")

    assert tale_validated.plan is not None and epic_validated.plan is not None
    return (
        {
            "scenario": "research_plan_macro_proof",
            "research_provider_file": str(
                Path(sase_research_artifacts.__file__).resolve()
            ),
            "report_ref": report_ref,
            "why": why,
            "raw_snippet": raw_snippet,
            "tale_payload": tale_cli["payload"],
            "epic_payload": epic_cli["payload"],
            "tale_entries": [
                list(item) for item in tale_validated.plan.research_entries
            ],
            "epic_entries": [
                list(item) for item in epic_validated.plan.research_entries
            ],
            "trips": trips,
        },
        mixed,
    )


__all__ = [
    "run_research_plan_and_bead_proof_scenario",
    "run_research_plan_macro_proof_scenario",
    "run_research_private_refusal_proof_scenario",
    "run_research_redo_proof_scenario",
]
