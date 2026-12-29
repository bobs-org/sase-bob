"""Several runs on one task with a real SASE: ``d``, settling, and the next bead.

Runs in the isolated driver. Bob files each run itself, the beads are in Git-backed
stores, and SASE's own stop pass ends the agents. Only the launch of an agent's process
is intercepted.

- ``chain``: research, a build and a review on one task.
- ``leftover``: a run failed, and one of its agents still works as the next one waits.
- ``projects``: a private project's task goes on in a public one, and then comes back.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from bob_sase.harvest import dispatch_status
from bob_sase.ledger import LedgerState, Request
from bob_sase.sase_api import SaseBeadCancels
from e2e.real_sase_blocks import _fenced_block, _settle, _tick, _write_note
from e2e.real_sase_completion import (
    materialize_enforced_completion,
    upsert_agent_index_row,
)
from e2e.real_sase_plans import _in_cwd, _projects_root, _setup_plans_world
from e2e.real_sase_research import _intercepted_spawn, run_delivery_scenario
from e2e.real_sase_sandbox import BODY_KEY, SASE_KEY, MixedSaseWorld

LOG = "🤖 **AGENT LOG**"
#: A result that no public bead may ever hold.
SECRET = "ZX9Q_PRIVATE_RESULT"


class Task:
    """The one task of a note, and its runs in order."""

    def __init__(self, world: MixedSaseWorld, note: Path) -> None:
        self.world = world
        self.note = note
        world.run_log = True
        world.set_writer("athena")
        world.cancels = SaseBeadCancels()

    # The note ---------------------------------------------------------------

    @property
    def line(self) -> str:
        (line,) = [
            row for row in self.note.read_text().splitlines() if row.startswith("- [")
        ]
        return line

    def replace(self, old: str, new: str) -> None:
        text = self.note.read_text()
        assert text.count(old) == 1, text
        self.note.write_text(text.replace(old, new))

    def ask(self, recipe: str) -> None:
        """A new recipe and the tag, as the Task Card writes them."""
        before, anchor, block_id = self.line.rpartition(" ^")
        tagged = f"{before} #agent{anchor}{block_id}\n"
        self.replace(f"{self.line}\n", _fenced_block(tagged, f"{recipe}\n"))

    def entries(self) -> list[str]:
        log = self.note.read_text().partition(LOG)[2]
        return re.findall(r"^\s+- [*_].*\[\[agents/\d{4}/([^|\]]+)", log, re.M)

    # The stores -------------------------------------------------------------

    def _root(self, key: str) -> Path:
        w = self.world
        root = w.sase_root if key == SASE_KEY else w.body_root
        assert root is not None
        return root

    def sync(self, key: str, *args: str) -> None:
        from sase.bead.sync import bead_store_git_root

        w = self.world
        store = w.sase_beads_dir if key == SASE_KEY else w.body_beads_dir
        assert store is not None
        root = bead_store_git_root(store)
        assert root is not None
        w._run(["git", *args, "-q", "origin", "main"], cwd=root)

    def bead(self, key: str, bead_id: str) -> dict[str, Any]:
        """What the run's agent gets from ``sase bead read``."""
        self.sync(key, "pull", "--ff-only")
        args = ("bead", "read", bead_id, "-r", "Read the run's own bead")
        cli = self.world.cli
        raw = json.loads(
            cli(*args, "--format", "json", cwd=self._root(key), check=True).stdout
        )
        text = cli(*args, cwd=self._root(key), check=True).stdout
        issue: dict[str, Any] = raw.get("issue", raw)
        fields = issue["task_type_fields"]
        links = [
            link["target_ref"]
            for link in issue.get("links", [])
            if link["relation"] == "derives-from"
        ]
        return {
            "id": bead_id,
            "links": links,
            "previous_run": fields.get("previous_run"),
            "task": f"{issue['title']}\n{fields['bob_task']}",
            "all": json.dumps(raw, ensure_ascii=False) + text,
        }

    # The runs ---------------------------------------------------------------

    def last(self) -> Request:
        return max(self.world.requests(), key=lambda row: row.generation)

    def launch(self, key: str) -> tuple[str, Path]:
        """Approve the last run, and let SASE work it up to the agent's process."""
        from sase.bead.cli_work_task import launch_task_bead_work
        from sase.bead.store_locator import open_bead_project_for_beads_dir

        w, run = self.world, self.last()
        assert run.destination.key == key and run.gate_request_id, (
            run,
            self.note.read_text(),
            w.ticks[-1].to_json(),
        )
        assert run.bead_id
        outcome = w.answer_launch(run.gate_request_id)
        assert outcome.status == "ok", outcome
        self.sync(key, "pull", "--ff-only")
        op = w.sase_op if key == SASE_KEY else w.body_op
        assert op is not None
        with (
            _in_cwd(self._root(key)),
            _intercepted_spawn(projects_root_dir=_projects_root(w)) as spawned,
            open_bead_project_for_beads_dir(op.beads_dir) as project,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            launch_task_bead_work(
                project,
                run.bead_id,
                dry_run=False,
                yes=True,
                no_push=False,
                bead_context=op,
            )
        (spawn,) = spawned
        self.sync(key, "push")
        self.prompt = str(spawn["prompt"])
        return run.bead_id, Path(spawn["artifacts_dir"])

    def finish(self, key: str, bead_id: str, artifacts: Path, summary: str) -> None:
        """The agent returns, closes its bead, and its finalizers pass."""
        returned = ("-o", "done", "-s", summary, "-v", f"Check: {summary}")
        for args in (
            ("bead", "return", bead_id, *returned, "-e", "abcdef1"),
            ("bead", "close", bead_id),
        ):
            self.world.cli(*args, cwd=self._root(key), check=True)
        self.sync(key, "push")
        self.end(bead_id, artifacts, "success")
        assert self.state(bead_id) == "review", self.world.requests()

    def end(self, bead_id: str, artifacts: Path, status: str) -> None:
        materialize_enforced_completion(
            self.world,
            bead_id,
            timestamp=artifacts.name,
            artifacts=artifacts,
            finalizer_status=status,
        )
        for _ in range(2):
            _tick(self.world, "harvest")

    def state(self, bead_id: str) -> str:
        return self.world.bob().show_agent(bead_id).state

    def is_settled(self, bead_id: str) -> bool:
        note = self.world.bob().show_agent(bead_id)
        settled = note.log_settled_at is not None
        assert settled is (note.state == "dropped")
        return settled

    def log(self, bead_id: str) -> dict[str, Any]:
        reply = self.world.drop_and_log(bead_id)
        assert "🤖" not in self.line
        assert self.entries()[0] == bead_id
        log: dict[str, Any] = reply["log"]
        return log


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


def _chain(root: Path, bob_bin: Path) -> tuple[dict[str, Any], MixedSaseWorld]:
    first, w = run_delivery_scenario(root, bob_bin, authority="gate", linker=False)
    task = Task(w, w.vault / "areas" / "sase-lab.md")
    research = str(first["dispatch"]["bead_id"])
    beads = [task.bead(SASE_KEY, research)]
    logs = [task.log(research)]
    _tick(w, "settle the research")
    assert task.is_settled(research)

    # Each result is told once: to the next run, and as what it is.
    prompts = []
    for recipe, summary in (
        ("Build what the report recommends", "The build keeps every key"),
        ("Review the last build", "The review found nothing"),
    ):
        task.ask(recipe)
        _settle(w, recipe)
        bead_id, artifacts = task.launch(SASE_KEY)
        prompts.append(task.prompt)
        beads.append(task.bead(SASE_KEY, bead_id))
        task.finish(SASE_KEY, bead_id, artifacts, summary)
        if summary.startswith("The build"):
            logs.append(task.log(bead_id))
            _tick(w, "settle the build")
            assert task.is_settled(bead_id)
    report = {
        "beads": beads,
        "logs": logs,
        "prompts": prompts,
        "entries": task.entries(),
        "line": task.line,
        "note": task.note.read_text(),
        "states": [task.state(bead["id"]) for bead in beads],
        "submits": [row["bead_id"] for row in w.submit_attempts],
    }
    return report, w


def _live_agent(w: MixedSaseWorld, run: str, name: str) -> tuple[Any, Path]:
    """An agent of the run that is really at work, in a process that can be stopped."""
    from sase.core.agent_artifact_paths import canonical_agent_artifact_path
    from sase.core.process_identity import process_identity_token

    child = subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(180)"]
    )
    artifacts = Path(
        canonical_agent_artifact_path(SASE_KEY, "ace-run", "20261215174500")
    )
    artifacts.mkdir(parents=True)
    w._require_inside_sandbox(artifacts)
    meta = {
        "name": name,
        "launch_bead_id": run,
        "pid": child.pid,
        "process_identity": process_identity_token(child.pid),
        "lifecycle_phase": "provider_running",
        "run_started_at": "2026-12-15T17:45:00Z",
    }
    (artifacts / "agent_meta.json").write_text(json.dumps(meta))
    (artifacts / "running.json").write_text(json.dumps({"pid": child.pid}))
    upsert_agent_index_row(artifacts)
    return child, artifacts


def _leftover(root: Path, bob_bin: Path) -> tuple[dict[str, Any], MixedSaseWorld]:
    w = _setup_plans_world(root, bob_bin)["mixed"]
    line = _fenced_block("- [ ] #task Fix timer #agent ^timer\n", "Fix it\n")
    note = _write_note(w, stem="sase-lab", project_name=w.sase_name, lines=[line])
    task = Task(w, note)
    _settle(w, "first run")
    first, artifacts = task.launch(SASE_KEY)
    _tick(w, "running")
    child, helper = _live_agent(w, first, f"{first}.fix")
    try:
        task.end(first, artifacts, "failed")
        assert task.state(first) == "failed" and child.poll() is None
        log = task.log(first)
        task.ask("Fix it again")

        # Nobody can stop it yet, so the early tag waits, for as long as that takes.
        class NotNow(SaseBeadCancels):
            def ready(self) -> bool:
                return False

        w.cancels = NotNow()
        for _ in range(3):
            _settle(w, "nobody stops it")
        assert child.poll() is None and len(w.requests()) == 1
        assert not task.is_settled(first) and "#agent" in task.line
        stopping = dispatch_status(w.config(), env=w.env).stopping
        bead = w.beads.bead(SASE_KEY, first)
        assert bead is not None and not bead.is_closed

        w.cancels = SaseBeadCancels()
        for _ in range(4):
            _settle(w, "stop and go on")
            if len(w.requests()) > 1:
                break
            assert "#agent" in task.line
        assert child.wait(timeout=5) != 0
        stopped = json.loads((helper / "done.json").read_text())["outcome"]
        assert task.is_settled(first)
    finally:
        child.kill()
        child.wait()
    second = task.last()
    assert second.bead_id and second.state is LedgerState.GATED
    closed = w.beads.bead(SASE_KEY, first)
    assert closed is not None
    report = {
        "first": first,
        "log": log,
        "stopping": stopping,
        "stopped": stopped,
        "closed": [closed.status, closed.resolution],
        "bead": task.bead(SASE_KEY, second.bead_id),
        "entries": task.entries(),
        "line": task.line,
    }
    return report, w


def _projects(root: Path, bob_bin: Path) -> tuple[dict[str, Any], MixedSaseWorld]:
    w = _setup_plans_world(root, bob_bin)["mixed"]
    line = _fenced_block("- [ ] #task Compare soils #agent ^soils\n", "Compare them\n")
    note = _write_note(w, stem="soils", project_name=w.body_name, lines=[line])
    task = Task(w, note)
    beads = []
    _settle(w, "private run")
    for key, name, summary in (
        (BODY_KEY, w.sase_name, f"Clay wins {SECRET}"),
        (SASE_KEY, w.body_name, "Sand wins"),
        (BODY_KEY, "", ""),
    ):
        bead_id, artifacts = task.launch(key)
        beads.append(task.bead(key, bead_id))
        if not name:
            break
        task.finish(key, bead_id, artifacts, summary)
        task.log(bead_id)
        _tick(w, "settle")
        assert task.is_settled(bead_id)
        # The note belongs to the other project now, and so does the next run.
        other = w.body_name if name == w.sase_name else w.sase_name
        task.replace(f"sase_project: {other}\n", f"sase_project: {name}\n")
        task.ask(f"Compare them for {name}")
        _settle(w, f"run in {name}")
    assert w.sase_beads_dir is not None
    public = "".join(
        path.read_text(errors="replace")
        for path in sorted(w.sase_beads_dir.rglob("*"))
        if path.is_file() and ".git" not in path.parts
    )
    report = {
        "beads": beads,
        "entries": task.entries(),
        "secret_is_public": SECRET in public,
        "secret_is_logged": SECRET in note.read_text(),
    }
    return report, w


SCENARIOS = {"chain": _chain, "leftover": _leftover, "projects": _projects}


def run_agent_log_driver(
    root: Path, bob_bin: Path, scenario: str
) -> tuple[dict[str, Any], MixedSaseWorld]:
    report, world = SCENARIOS[scenario](root, bob_bin)
    world.assert_paths_isolated()
    return report, world


__all__ = ["SECRET", "run_agent_log_driver"]
