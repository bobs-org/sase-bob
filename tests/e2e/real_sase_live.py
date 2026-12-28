"""Edited tasks and their agents, with nothing faked but the launch of the agent.

Two scenarios run on source SASE, a real bead store, and a real Bob:

- ``direct``: a server and an enrolled Mac share a vault through a Git remote. The Mac
  tags a task and keeps editing while the server claims it. Then the task changes under
  a running agent, moves under a private note, and is marked done, and the bridge is
  stopped once between commit and push.
- ``epic``: the task of a plan changes while the plan's epic is running.

In both, the agent is a real SASE session: SASE reminds it, refuses its finish until it
has read its bead, and says so to the bridge.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bob_sase import sase_api
from bob_sase.lane import run_lane
from bob_sase.ledger.rows import iso
from bob_sase.tick import Clients
from e2e.real_sase_close_helpers import build_close_manifest
from e2e.real_sase_plans import (
    _create_child_epic_via_source,
    _dispatch_plan_task,
    _in_cwd,
    _materialize_turn,
    _projects_root,
    _sase_project_file,
    _setup_plans_world,
)
from e2e.real_sase_research import _intercepted_spawn, _sync_sase_beads
from e2e.real_sase_sandbox import SASE_KEY, MixedSaseWorld

NOTE = "areas/live-e2e.md"
PRIVATE_NOTE = "body.md"
BLOCK = "ferns"
#: Words written while the task sits under a private note. No bead may ever hold them.
SECRET = "ZX9Q_LIVE_PRIVATE"
#: What the shared vault tracks, as in Bryan's own.
GITIGNORE = "*\n!*/\n!.gitignore\n!*.md\n!_conflicts/**\n"


class _Killed(BaseException):
    """The bridge's process ended here."""


def _enable_live_updates(mixed: MixedSaseWorld) -> None:
    from sase.config.core import clear_config_cache

    path = mixed.home / ".config" / "sase" / "sase.yml"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["bob_sase"]["live_updates"] = {"enabled": True}
    data["bob_sase"]["dispatch"]["settle_seconds"] = 10
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    clear_config_cache()
    assert mixed.config().live_updates.enabled
    if not sase_api.live_updates_on(mixed.config()):
        raise AssertionError("this source SASE cannot update a bead's task text")


# --------------------------------------------------------------------------- #
# The agent
# --------------------------------------------------------------------------- #


@dataclass
class Agent:
    """A running SASE session with a bead, and the commands it types."""

    mixed: MixedSaseWorld
    name: str
    bead_id: str
    timestamp: str
    artifacts: Path = field(init=False)
    session: str = field(init=False)

    def start(self) -> None:
        """What the runner does before the first prompt."""
        from sase.bead.changes.session import change_session_id, start_change_session
        from sase.core.agent_artifact_paths import canonical_agent_artifact_path

        assert self.mixed.sase_root is not None
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=_sase_project_file(self.mixed),
            workspace_dir=self.mixed.sase_root,
            agent_name=self.name,
            timestamp=self.timestamp,
            state="running",
            extra_meta={"bead_id": self.bead_id},
            pid=os.getpid(),
            started_at=iso(self.mixed.clock.now),
        )
        self.artifacts = Path(
            canonical_agent_artifact_path(SASE_KEY, "ace-run", self.timestamp)
        )
        self.session = change_session_id(self.name)
        with self._environment():
            start_change_session(
                artifacts_dir=self.artifacts, workspace_dir=self.mixed.sase_root
            )

    def _values(self) -> dict[str, str]:
        return {
            "SASE_AGENT": "1",
            "SASE_AGENT_NAME": self.name,
            "SASE_AGENT_TIMESTAMP": self.timestamp,
            "SASE_AGENT_PROJECT_FILE": str(_sase_project_file(self.mixed)),
            "SASE_ARTIFACTS_DIR": str(self.artifacts),
            "SASE_BEAD_ID": self.bead_id,
        }

    @contextmanager
    def _environment(self) -> Iterator[None]:
        before = dict(os.environ)
        os.environ.update(self._values())
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(before)

    def sase(self, *args: str) -> subprocess.CompletedProcess[str]:
        """Run a command as the agent, which is when SASE reminds it."""
        return subprocess.run(
            [self.mixed.env["SASE_BIN"], *args],
            cwd=self.mixed.sase_root,
            capture_output=True,
            text=True,
            env={
                **self.mixed.env,
                **self._values(),
                "SASE_AGENT_TURN_SESSION": self.session,
                "SASE_FINAL_TURN_NONCE": f"live-{self.name}",
            },
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=120,
        )

    def read_bead(self) -> str:
        proc = self.sase("bead", "read", self.bead_id, "-N", "-r", "Read the changes")
        if proc.returncode != 0:
            raise AssertionError(f"sase bead read failed: {proc.stderr}")
        return proc.stdout

    def declaration(self) -> Path:
        """A valid final declaration for a changed file, which keeps the bead open."""
        from sase.finalizers.plan import resolve_and_persist_finalizer_plan
        from sase.macro.directives import PromptDirectives

        assert self.mixed.sase_root is not None
        resolve_and_persist_finalizer_plan(
            PromptDirectives(), artifacts_dir=str(self.artifacts)
        )
        (self.mixed.sase_root / "README.md").write_text(
            f"Synthetic change {uuid.uuid4().hex}.\n", encoding="utf-8"
        )
        context = self.sase("final", "context", "-f", "json")
        if context.returncode != 0:
            raise AssertionError(f"sase final context failed: {context.stderr}")
        manifest = build_close_manifest(json.loads(context.stdout)["manifest_template"])
        for repository in manifest["payloads"][0]["payload"]["repositories"]:
            repository["bead_action"] = "keep"
        path = self.artifacts / "live-manifest.json"
        path.write_text(json.dumps(manifest) + "\n", encoding="utf-8")
        return path

    def finish_with_unread_change(self) -> dict[str, Any]:
        """Be reminded, be refused, read the bead, and then finish."""
        manifest = self.declaration()
        refused = self.sase("final", "submit", str(manifest))
        text = self.read_bead()
        after = self.sase("bead", "list", "-h")
        accepted = self.sase("final", "submit", str(manifest))
        return {
            "refused": [refused.returncode, refused.stderr],
            "read": text,
            "reminder_after_read": after.stderr,
            "accepted": [accepted.returncode, accepted.stderr],
        }


# --------------------------------------------------------------------------- #
# The vault
# --------------------------------------------------------------------------- #


@dataclass
class Fleet:
    """The server's vault and the Mac's clone of it."""

    mixed: MixedSaseWorld

    @property
    def mac(self) -> Path:
        return self.mixed.root / "mac" / "vault"

    def _mac_env(self) -> dict[str, str]:
        root = self.mac.parent
        return {
            **self.mixed.env,
            "HOSTNAME": "mac",
            "HOME": str(root / "home"),
            "BOB_DIR": str(self.mac),
            "BOB_VAULT_SYNC_LOCK_FILE": str(root / "vault.lock"),
            "BOB_VAULT_SYNC_STATE_FILE": str(root / "sync.json"),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CACHE_HOME": str(root / "cache"),
        }

    def bob(self, host: str, *args: str) -> str:
        env = self._mac_env() if host == "mac" else dict(self.mixed.env)
        env["BOB_VAULT_SYNC_NOTIFY"] = "0"
        proc = subprocess.run(
            [str(self.mixed.bob_bin), *args],
            capture_output=True,
            text=True,
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError(f"bob {args} on {host}: {proc.stderr or proc.stdout}")
        return proc.stdout

    def start(self) -> None:
        """Share the vault, enroll the Mac, and let the server queue its changes."""
        mixed = self.mixed
        mixed.bob_config = "notes:\n  servers: [athena]\n"
        mixed.set_machines("athena")
        vault, remote = mixed.vault, mixed.root / "vault.git"
        (self.mac.parent / "home").mkdir(parents=True)
        (vault / ".gitignore").write_text(GITIGNORE)
        self._git(mixed.root, "init", "-q", "--bare", "-b", "master", str(remote))
        self._git(vault, "init", "-q", "-b", "master")
        self._git(vault, "remote", "add", "origin", str(remote))
        self._git(vault, "add", "-A", ".")
        self._git(vault, "commit", "-q", "-m", "shared notes")
        self._git(vault, "push", "-q", "-u", "origin", "master")
        self._git(mixed.root, "clone", "-q", str(remote), str(self.mac))
        self.bob("mac", "vault-sync", "enroll")
        self.round()
        self.round()
        status = json.loads(self.bob("athena", "vault-sync", "status", "--json"))
        claims = status["note_queue"]["machines"][0]["operations"]["claim_task"]
        assert claims == [1, 2], status["note_queue"]

    def _git(self, cwd: Path, *args: str) -> None:
        self.mixed._run(["git", *args], cwd=cwd)

    def sync(self, host: str) -> None:
        self.bob(host, "vault-sync")
        if host == "athena":
            # Bob stamps the real time, and all the rest here lives on the test clock.
            path = Path(self.mixed.env["BOB_VAULT_SYNC_STATE_FILE"])
            state = json.loads(path.read_text())
            at = iso(self.mixed.clock.now)
            state.update(last_attempt_at=at, last_success_at=at, duration_ms=1)
            path.write_text(json.dumps(state))

    def round(self) -> None:
        """What the Mac wrote reaches the server, and what it queued reaches the Mac."""
        for host in ("mac", "athena", "mac", "athena"):
            self.sync(host)

    def edit(self, old: str, new: str, note: str = NOTE) -> None:
        """Bryan types on the Mac."""
        path = self.mac / note
        text = path.read_text()
        if text.count(old) != 1:
            raise AssertionError(f"{old!r} is not in the note once:\n{text}")
        path.write_text(text.replace(old, new))

    def minutes(self, count: int = 1) -> None:
        for _ in range(count):
            self.mixed.advance(50)
            self.round()
            self.mixed.advance(10)
            result = self.mixed.tick()
            if result.errors:
                raise AssertionError(f"tick errors: {result.errors}")

    def lane(self) -> dict[str, Any]:
        """Run the short lane beside syncs that go on every 12 seconds."""
        mixed, looks = self.mixed, 0

        def sleep(seconds: float) -> None:
            nonlocal looks
            looks += 1
            mixed.advance(int(seconds))
            if looks % 4 == 0:
                self.sync("athena")

        began = mixed.clock.now
        result = run_lane(
            mixed.config(),
            env=mixed.env,
            clock=mixed.clock,
            clients=Clients(
                bob=mixed.bob(),
                beads=mixed.beads,
                gates=mixed.gates,
                launcher=mixed.launcher,
                agents=mixed.agents,
                notifier=mixed.notifier,
            ),
            sleep=sleep,
            monotonic=lambda: mixed.clock.now.timestamp(),
        )
        if result.errors:
            raise AssertionError(f"lane errors: {result.errors}")
        return {
            "seconds": (mixed.clock.now - began).total_seconds(),
            "counts": dict(result.counts),
            "passes": result.passes,
        }

    def conflicts(self) -> dict[str, Any]:
        return {
            host: json.loads(self.bob(host, "conflicts", "-f", "json"))["items"]
            for host in ("mac", "athena")
        }


# --------------------------------------------------------------------------- #
# What is on the beads
# --------------------------------------------------------------------------- #


def _bead(mixed: MixedSaseWorld, bead_id: str) -> dict[str, Any]:
    """What the remote of the bead store has of a bead, and how many commits."""
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    assert mixed.sase_op is not None
    _sync_sase_beads(mixed, "pull")
    beads_dir = mixed.sase_op.beads_dir
    with open_bead_project_for_beads_dir(beads_dir) as project:
        issue = project.show(bead_id)
        notes = [str(note.text) for note in issue.notes]
        text = str((issue.task_type_fields or {}).get("bob_task", ""))
    count = mixed._run(["git", "rev-list", "--count", "HEAD"], cwd=beads_dir)
    return {
        "text": text,
        "notes": notes,
        "updates": [note for note in notes if note.startswith("Bob task updated")],
        "done": [note for note in notes if note.startswith("Bob task marked done")],
        "commits": int(count.stdout),
    }


def _launch(mixed: MixedSaseWorld, bead_id: str) -> Path:
    """Let SASE work the bead, up to the moment where the agent's process starts."""
    from sase.bead.cli_work_task import launch_task_bead_work
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    assert mixed.sase_root is not None and mixed.sase_op is not None
    _sync_sase_beads(mixed, "pull")
    with (
        _in_cwd(mixed.sase_root),
        _intercepted_spawn(projects_root_dir=_projects_root(mixed)) as spawned,
        open_bead_project_for_beads_dir(mixed.sase_op.beads_dir) as project,
        contextlib.redirect_stdout(io.StringIO()),
    ):
        launch_task_bead_work(
            project,
            bead_id,
            dry_run=False,
            yes=True,
            no_push=False,
            bead_context=mixed.sase_op,
        )
    assert [str(spawn["agent_name"]) for spawn in spawned] == [bead_id]
    _sync_sase_beads(mixed, "push")
    return Path(spawned[0]["artifacts_dir"])


def _facts(mixed: MixedSaseWorld, bead_id: str) -> dict[str, Any]:
    raw = mixed.bob().show_agent(bead_id).raw
    return {key: raw[key] for key in raw if key.startswith("task_changes_")} | {
        "state": raw["state"]
    }


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


def run_direct_scenario(mixed: MixedSaseWorld) -> dict[str, Any]:
    report: dict[str, Any] = {}
    fleet = Fleet(mixed)
    fleet.start()

    # Tag a task on the Mac, and keep editing it while the server claims it.
    (fleet.mac / "areas").mkdir(exist_ok=True)
    (fleet.mac / PRIVATE_NOTE).write_text('---\ntype: "[[area]]"\n---\n# Body\n')
    (fleet.mac / NOTE).write_text(
        f'---\ntype: "[[project]]"\nsase_project: {mixed.sase_name}\n---\n\n'
        f"# {mixed.sase_name}\n\n"
        f"- [ ] #task Water the ferns #agent ^{BLOCK}\n"
        "\t- [ ] Use rain water\n"
        "\t- **The Goal**\n"
        "\t\t- Green by spring\n"
        "- [ ] #task Sweep the shed\n"
    )
    marker = Path(mixed.env["XDG_STATE_HOME"]) / "bob-cli" / "agent-tasks-changed"
    assert not marker.exists()
    fleet.sync("mac")
    fleet.sync("athena")
    assert marker.exists(), "the sync did not say that an agent's task changed"
    report["lane"] = fleet.lane()
    (request,) = mixed.requests()
    bead_id = str(request.bead_id)
    fleet.edit("Water the ferns", "Water the ferns and the moss")
    fleet.edit("\t- [ ] Use rain water\n", "\t- [ ] Use rain water\n\t- Not at noon\n")
    fleet.round()
    report["claimed"] = {
        "mac": (fleet.mac / NOTE).read_text(),
        "same": (fleet.mac / NOTE).read_text() == (mixed.vault / NOTE).read_text(),
        "conflicts": fleet.conflicts(),
    }

    # The edit came before the launch, so the bead gets the text and no note.
    fleet.minutes(3)
    report["before_launch"] = _bead(mixed, bead_id)
    (request,) = mixed.requests()
    outcome = mixed.answer_launch(request.gate_request_id)
    assert outcome.status == "ok", outcome.to_json()
    fleet.minutes()
    report["submits"] = [row["bead_id"] for row in mixed.submit_attempts]
    _launch(mixed, bead_id)
    agent = Agent(mixed, bead_id, bead_id, "20261219170000")
    agent.start()
    fleet.minutes()
    report["started"] = _facts(mixed, bead_id)

    # An edit under the running agent: one commit, one note, one reminder.
    before = _bead(mixed, bead_id)
    fleet.edit("Use rain water", "Use tap water")
    fleet.minutes(3)
    after = _bead(mixed, bead_id)
    report["edit"] = {
        "commits": after["commits"] - before["commits"],
        "bead": after,
        "facts": _facts(mixed, bead_id),
        "reminder": agent.sase("bead", "list", "-h").stderr,
        "finish": agent.finish_with_unread_change(),
    }
    fleet.minutes()
    report["edit"]["facts_after_read"] = _facts(mixed, bead_id)

    # Nothing that the task asks for changes here.
    before = _bead(mixed, bead_id)
    fleet.edit(" the moss ", " the moss #p1 ")
    fleet.minutes(3)
    fleet.edit(
        "\t- 🛠️ **WORK LOG**\n",
        "\t- 🛠️ **WORK LOG**\n\t\t- *2026-12-15 17:20* — Filled the can\n",
    )
    fleet.minutes(3)
    text = (fleet.mac / NOTE).read_text()
    head, _, tasks = text.partition("- [")
    (fleet.mac / NOTE).write_text(f"{head}## In Progress\n\n- [{tasks}")
    fleet.minutes(3)
    after = _bead(mixed, bead_id)
    report["quiet"] = {
        "commits": after["commits"] - before["commits"],
        "same_text": after["text"] == before["text"],
        "facts": _facts(mixed, bead_id),
        "note": (fleet.mac / NOTE).read_text(),
    }

    # A note filed in a drawer. The agent hears which one.
    before = _bead(mixed, bead_id)
    fleet.edit(
        "\t\t- Green by spring\n", "\t\t- Green by spring\n\t\t- No dry leaves\n"
    )
    fleet.minutes(3)
    after = _bead(mixed, bead_id)
    report["drawer"] = {
        "commits": after["commits"] - before["commits"],
        "notes": after["notes"][len(before["notes"]) :],
        "text": after["text"],
        "reminder": agent.sase("bead", "list", "-h").stderr,
        "read": agent.read_bead(),
    }
    fleet.minutes()
    report["drawer"]["facts_after_read"] = _facts(mixed, bead_id)

    # The bridge is stopped after its commit and before the push.
    before = _bead(mixed, bead_id)
    fleet.edit("Not at noon", "Not before six")
    fleet.minutes()
    publish = sase_api._publish

    stores: list[Path] = []

    def _stopped(beads_dir: Path, _bead_id: str) -> Any:
        stores.append(beads_dir)
        raise _Killed

    sase_api._publish = _stopped
    try:
        for _ in range(3):
            fleet.minutes()
    except _Killed:
        pass
    finally:
        sase_api._publish = publish
    (store,) = stores
    ahead = ["git", "log", "--format=%s", "origin/main..HEAD"]
    unpushed = mixed._run(ahead, cwd=store).stdout.splitlines()
    stopped = _bead(mixed, bead_id)
    fleet.minutes(3)
    after = _bead(mixed, bead_id)
    report["stopped"] = {
        "unpushed": unpushed,
        "pushed_when_stopped": stopped["commits"] - before["commits"],
        "commits": after["commits"] - before["commits"],
        "updates": len(after["updates"]) - len(before["updates"]),
        "text": after["text"],
    }
    agent.read_bead()
    fleet.minutes()

    # Under a private note nothing may go to this public bead, and Bryan is told.
    before = _bead(mixed, bead_id)
    fleet.edit('type: "[[project]]"\n', 'type: "[[project]]"\nparent: "[[body]]"\n')
    fleet.edit("Not before six", f"Not before six, {SECRET}")
    fleet.minutes(4)
    after = _bead(mixed, bead_id)
    report["private"] = {
        "same": after == before,
        "facts": _facts(mixed, bead_id),
        "visibility": mixed.visibility_for(SASE_KEY, "beads").visibility,
    }
    fleet.edit(f", {SECRET}", "")
    fleet.edit('parent: "[[body]]"\n', "")
    fleet.minutes(3)
    after = _bead(mixed, bead_id)
    report["private"]["same_after"] = after == before
    report["private"]["facts_after"] = _facts(mixed, bead_id)

    # Done in Obsidian: the agent hears of it once, and nothing stops it.
    fleet.edit("- [/] #task Water the ferns", "- [x] #task Water the ferns")
    fleet.minutes(4)
    after = _bead(mixed, bead_id)
    report["done"] = {
        "notes": len(after["done"]),
        "commits": after["commits"] - before["commits"],
        "text_before": before["text"],
        "text": after["text"],
        "facts": _facts(mixed, bead_id),
    }
    report["final_conflicts"] = fleet.conflicts()
    status = json.loads(fleet.bob("athena", "vault-sync", "status", "--json"))
    report["pending"] = status["note_queue"]["pending"]
    report["leaks"] = _leaks(mixed)
    report["bead_id"] = bead_id
    return report


def _leaks(mixed: MixedSaseWorld) -> list[str]:
    """Where the private words are, apart from the vaults that Bryan wrote them in."""
    assert mixed.sase_op is not None
    history = mixed._run(
        ["git", "log", "-p", "--all", "--no-color"], cwd=mixed.sase_op.beads_dir
    ).stdout
    found = ["beads history"] if SECRET in history else []
    for path in sorted(mixed.sase_home.rglob("*")):
        if path.is_file() and SECRET.encode() in path.read_bytes():
            found.append(str(path.relative_to(mixed.root)))
    return found


def run_epic_scenario(mixed: MixedSaseWorld, clock: Any) -> dict[str, Any]:
    """The land agent of a running epic hears what changed in the plan's task."""
    title = "Plan the watering"
    dispatched = _dispatch_plan_task(mixed, title=title, clock=clock)
    bead_id = str(dispatched["bead_id"])
    epic = _create_child_epic_via_source(mixed, parent_bead=bead_id)
    epic_id = str(epic["epic_id"])
    land = Agent(mixed, str(epic["land_agent_name"]), epic_id, "20261219180000")
    land.start()
    mixed._load_mixed_projects()

    def minutes(count: int) -> None:
        for _ in range(count):
            mixed.advance(50)
            mixed.sync()
            mixed.advance(10)
            result = mixed.tick()
            if result.errors:
                raise AssertionError(f"tick errors: {result.errors}")

    minutes(2)
    before = _bead(mixed, epic_id)
    path = mixed.vault / "areas" / "sase-lab.md"
    text = path.read_text()
    assert text.count(title) == 1
    path.write_text(text.replace(title, f"{title} of both beds"))
    minutes(4)
    epic_bead, own = _bead(mixed, epic_id), _bead(mixed, bead_id)
    report: dict[str, Any] = {
        "bead_id": bead_id,
        "epic_id": epic_id,
        "epic_notes": len(epic_bead["notes"]) - len(before["notes"]),
        "epic_note": epic_bead["notes"][-1] if epic_bead["notes"] else "",
        "own": own,
        "facts": _facts(mixed, bead_id),
        "reminder": land.sase("bead", "list", "-h").stderr,
        "finish": land.finish_with_unread_change(),
    }
    minutes(2)
    report["facts_after_read"] = _facts(mixed, bead_id)
    report["epic_notes_after"] = len(_bead(mixed, epic_id)["notes"]) - len(
        before["notes"]
    )
    return report


def run_live_driver(
    world_root: Path, bob_bin: Path
) -> tuple[dict[str, Any], MixedSaseWorld]:
    world = _setup_plans_world(world_root, bob_bin)
    mixed: MixedSaseWorld = world["mixed"]
    assert mixed.sase_root is not None
    mixed.project_root = mixed.sase_root
    _enable_live_updates(mixed)
    scenario = os.environ.get("E2E_LIVE_SCENARIO", "")
    if scenario == "direct":
        report = run_direct_scenario(mixed)
    elif scenario == "epic":
        report = run_epic_scenario(mixed, world["clock"])
    else:
        raise ValueError(f"unsupported live scenario: {scenario!r}")
    mixed.assert_paths_isolated()
    report["scenario"] = scenario
    return report, mixed


__all__ = ["run_live_driver"]
