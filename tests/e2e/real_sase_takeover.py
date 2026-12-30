"""A new agent finishes a failed run, with a real ``bob`` and a real SASE.

Runs in the isolated driver. ``#coder:<plan>`` goes through SASE's real launch, and each
runner claims its bead in a process of its own. ``sase agent kill``, the approval gate,
the hijack record, the bead stores and the Agent Cards are real too. Only the agents'
model turns are replaced: a sleeping process stands in for one that works.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from bob_sase.ledger import Request
from bob_sase.sase_api import SaseBeadCancels
from e2e.real_sase_blocks import _fenced_block, _settle, _tick, _write_note
from e2e.real_sase_completion import upsert_agent_index_row
from e2e.real_sase_live import _launch
from e2e.real_sase_plans import (
    _claim_live_workspace,
    _create_real_plan_gate,
    _in_cwd,
    _materialize_turn,
    _MonotonicClock,
    _projects_root,
    _sase_project_file,
    _setup_plans_world,
)
from e2e.real_sase_redo import _redo_command
from e2e.real_sase_research import _intercepted_spawn, _sync_sase_beads
from e2e.real_sase_sandbox import SASE_KEY, MixedSaseWorld

#: Long enough ago that SASE no longer waits for something to resume the agent.
LONG_AGO = 3600.0
CLAIM_SECONDS = 100
#: The numbered workspace that the first agent works in.
WORKSPACE = 40


@dataclass
class Agent:
    """One agent of the sandbox, and the process that stands for its model turn."""

    name: str
    artifacts: Path
    process: subprocess.Popen[bytes]
    meta: dict[str, Any]

    @property
    def run(self) -> str:
        return self.artifacts.name


class Rescue:
    """One Bob task, the plan for it, and the agents that work on it in turn."""

    def __init__(self, root: Path, bob_bin: Path) -> None:
        world = _setup_plans_world(root, bob_bin)
        self.w: MixedSaseWorld = world["mixed"]
        self.clock: _MonotonicClock = world["clock"]
        self.w.set_writer("athena")
        self.agents: list[Agent] = []
        self.states: list[str] = []
        assert self.w.sase_root is not None
        self.checkout: Path = self.w.sase_root
        self._track_sase_files()

    def _track_sase_files(self) -> None:
        """Commit what a real project tracks, so that every new workspace has it."""
        (self.checkout / ".gitignore").write_text(".sase/\nsase/repos/\n")
        for args in (
            ("add", "-f", ".gitignore", "sase/sase.yml"),
            ("commit", "-qam", "Keep SASE's own files out"),
            ("push", "-q", "origin", "HEAD:main"),
        ):
            self.w._run(["git", *args], cwd=self.checkout)

    def close(self) -> None:
        for agent in self.agents:
            agent.process.kill()
            agent.process.wait()

    # The task and its card --------------------------------------------------

    def dispatch(self) -> Agent:
        """Tag the task, approve its launch, and let its first agent start."""
        line = _fenced_block("- [ ] #task Fix timer #agent ^timer\n", "Fix it\n")
        self.note = _write_note(
            self.w, stem="sase-lab", project_name=self.w.sase_name, lines=[line]
        )
        _settle(self.w, "first run")
        assert self.request.gate_request_id
        outcome = self.w.answer_launch(self.request.gate_request_id)
        assert outcome.status == "ok", outcome
        self.bead = str(self.request.bead_id)
        artifacts = _launch(self.w, self.bead)
        first = self.start(self.bead, artifacts, workspace=WORKSPACE)
        self.tick()
        assert self.card == "running", self.w.requests()
        self.plan = self._write_plan()
        return first

    def _write_plan(self) -> Path:
        """An approved plan that names the task's bead."""
        path = self.w.root / "plans" / "fix_timer.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            "---\ntier: tale\ntitle: Fix the timer\ngoal: The timer rings again\n"
            f"project: {SASE_KEY}\nbead: {self.bead}\n---\n# Plan\n\nFix it.\n"
        )
        return path

    def tick(self, count: int = 1) -> str:
        """Let dispatch run ``count`` more minutes, and note what the card says."""
        for _ in range(count):
            self.w.advance(60)
            _tick(self.w, "harvest")
        self.states.append(self.card)
        return self.card

    @property
    def request(self) -> Request:
        return max(self.w.requests(), key=lambda row: row.generation)

    @property
    def card(self) -> str:
        return self.w.bob().show_agent(self.bead).state

    @property
    def alerts(self) -> int:
        from sase.notifications.store import load_notifications

        prefix = f"launch_failed:{self.request.request_id}"
        rows = [str(item.dedup_key or "") for item in load_notifications()]
        return sum(row.startswith(prefix) for row in rows)

    def holder(self) -> tuple[str, str]:
        """The status and the assignee that everybody else reads."""
        _sync_sase_beads(self.w, "pull")
        bead = self.w.beads.bead(SASE_KEY, self.bead)
        assert bead is not None
        return str(bead.status), str(bead.assignee)

    # The agents -------------------------------------------------------------

    def start(
        self,
        name: str,
        artifacts: Path,
        bead: str | None = None,
        workspace: int | None = None,
    ) -> Agent:
        """An agent is at work on the bead, in a process that can be stopped."""
        from sase.core.process_identity import process_identity_token

        process = subprocess.Popen(
            [sys.executable, "-I", "-c", "import time; time.sleep(230)"],
            start_new_session=True,
        )
        meta = {
            "bead_id": self.bead if bead is None else bead,
            "pid": process.pid,
            "process_identity": process_identity_token(process.pid),
            "lifecycle_phase": "provider_running",
            "runner_capabilities": ["hijack"],
            "workspace_num": workspace,
            "run_started_at": "2026-12-15T17:45:00Z",
            # Only a run that came from another machine names its source.
            "source_machine": None,
        }
        agent = Agent(name, self.artifacts(artifacts.name), process, meta)
        self.agents.append(agent)
        self._record(agent, "running")
        return agent

    def artifacts(self, timestamp: str | None = None) -> Path:
        """The directory of the run launched at ``timestamp``, or of a new run."""
        from sase.artifacts import convert_timestamp_to_artifacts_format
        from sase.core.agent_artifact_paths import canonical_agent_artifact_path

        run = timestamp or self.clock.next_ts()
        if "_" in run:
            run = convert_timestamp_to_artifacts_format(run)
        path = Path(canonical_agent_artifact_path(SASE_KEY, "ace-run", run))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _record(self, agent: Agent, state: Any) -> None:
        path = agent.artifacts / "agent_meta.json"
        kept = json.loads(path.read_text()) if path.is_file() else {}
        _materialize_turn(
            project_key=SASE_KEY,
            project_file=_sase_project_file(self.w),
            workspace_dir=self.checkout,
            agent_name=agent.name,
            timestamp=agent.run,
            state=state,
            extra_meta={**kept, **agent.meta},
        )

    def end(self, agent: Agent, state: str = "failed") -> None:
        """The agent's process ends, as ``failed`` or as ``settled``."""
        agent.process.kill()
        agent.process.wait()
        self._record(agent, state)
        self.long_ago(agent)

    def done(self, agent: Agent, outcome: str) -> None:
        """Write that the agent has just ended."""
        done = {"outcome": outcome, "finished_at": time.time(), "name": agent.name}
        (agent.artifacts / "done.json").write_text(json.dumps(done))
        (agent.artifacts / "running.json").unlink(missing_ok=True)
        upsert_agent_index_row(agent.artifacts)

    def long_ago(self, agent: Agent) -> None:
        """Let the two minutes pass in which something may resume the agent."""
        path = agent.artifacts / "done.json"
        done = json.loads(path.read_text())
        done["finished_at"] = time.time() - LONG_AGO
        path.write_text(json.dumps(done))
        upsert_agent_index_row(agent.artifacts)

    def finish(self, agent: Agent) -> None:
        """Return the work and close the bead, as ``agent`` in its own turn."""
        returned = ("-o", "done", "-s", "The timer rings", "-v", "Wait a minute")
        with self.acting_as(agent):
            for args in (
                ("bead", "return", self.bead, *returned, "-e", "abcdef1"),
                ("bead", "close", self.bead),
            ):
                self.w.cli(*args, cwd=self.checkout, check=True)
        _sync_sase_beads(self.w, "push")

    def acting_as(self, agent: Agent) -> Any:
        """Give commands the environment of ``agent``'s turn."""
        return _Environment(
            self.w,
            SASE_AGENT="1",
            SASE_AGENT_NAME=agent.name,
            SASE_AGENT_TIMESTAMP=agent.run,
            SASE_ARTIFACTS_DIR=str(agent.artifacts),
            SASE_AGENT_PROJECT_FILE=str(_sase_project_file(self.w)),
        )

    # Replacements -----------------------------------------------------------

    def launch(self, prompt: str | None = None, **env: str) -> dict[str, Any]:
        """Launch ``#coder:<plan>``, up to the moment where its runner starts."""
        from sase.agent.launcher import launch_agents_from_cwd

        with (
            _in_cwd(self.checkout),
            _intercepted_spawn(projects_root_dir=_projects_root(self.w)) as spawned,
        ):
            launch_agents_from_cwd(
                prompt or f"#coder:{self.plan}", extra_env=env, origin="generated"
            )
        (spawn,) = spawned
        artifacts = self.artifacts(spawn["timestamp"])
        spawn["artifacts_dir"] = str(artifacts)
        # Its runner starts by writing its name, which keeps others from using it.
        (artifacts / "agent_meta.json").write_text(
            json.dumps({"name": spawn["agent_name"]})
        )
        upsert_agent_index_row(artifacts)
        return spawn

    def refused(self, prompt: str | None = None, **env: str) -> str:
        """Launch the same, and return why nothing started."""
        from sase.agent.start_refusal import StartRefusedError

        try:
            spawn = self.launch(prompt, **env)
        except StartRefusedError as exc:
            return str(exc)
        raise AssertionError(f"{spawn['agent_name']} started: {spawn['prompt']}")

    def claims(self, *spawns: dict[str, Any]) -> list[dict[str, Any]]:
        """Let the runners of ``spawns`` claim the bead, all at the same moment."""
        go = self.w.root / f"go-{time.monotonic_ns()}"
        code = (
            f"import sys; sys.path.insert(0, {str(Path(__file__).parents[1])!r}); "
            "from e2e.real_sase_takeover import runner_claim; runner_claim()"
        )
        runners = [
            subprocess.Popen(
                [sys.executable, "-I", "-c", code],
                cwd=self.checkout,
                env={**self.w.env, **spawn["extra_env"]},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for spawn in spawns
        ]
        try:
            for spawn, runner in zip(spawns, runners, strict=True):
                assert runner.stdin is not None
                runner.stdin.write(json.dumps({**spawn, "go": str(go)}))
                runner.stdin.close()
                runner.stdin = None
            until = time.monotonic() + CLAIM_SECONDS
            while not all(
                Path(f"{go}-{spawn['timestamp']}").exists() for spawn in spawns
            ):
                assert time.monotonic() < until, "a runner did not get ready"
                assert all(runner.poll() is None for runner in runners), [
                    runner.communicate()[1] for runner in runners if runner.poll()
                ]
                time.sleep(0.02)
            go.touch()
            replies = []
            for runner in runners:
                out, err = runner.communicate(timeout=CLAIM_SECONDS)
                assert runner.returncode == 0, err
                replies.append(json.loads(out.splitlines()[-1]))
            return replies
        finally:
            for runner in runners:
                if runner.poll() is None:
                    runner.kill()
                    runner.communicate()

    def restart(self, agent: Agent) -> str:
        """Relaunch ``agent`` like SASE does after an update; return why it refuses."""
        from sase.agent.auto_restart.provenance import provenance_segment_env
        from sase.agent.force_reuse_launch import (
            apply_force_reuse_launch,
            plan_force_reuse_launch,
        )

        tag = self.project_tag
        with _in_cwd(self.checkout):
            plan = plan_force_reuse_launch(
                f"{tag} %id(!{agent.name}, bead={self.bead}) Fix it"
            )
            assert plan is not None
            apply_force_reuse_launch(plan)
        env = {**(plan.segment_envs[0] or {}), **provenance_segment_env({"by": "e2e"})}
        return self.refused(plan.rewritten_prompt, **env)

    @property
    def project_tag(self) -> str:
        from sase.project_tags import project_tag_for

        return project_tag_for(SASE_KEY)

    def replace(self) -> Agent:
        """A replacement starts, takes the bead over, and is at work."""
        self.holder()  # SASE's background sync has fetched the last claim.
        spawn = self.launch()
        (reply,) = self.claims(spawn)
        assert reply["claimed"], reply
        return self.start(reply["name"], Path(spawn["artifacts_dir"]))


class _Environment:
    """Variables that hold for the commands inside a ``with`` block."""

    def __init__(self, world: MixedSaseWorld, **values: str) -> None:
        self.world, self.values = world, values

    def __enter__(self) -> None:
        self.world.env.update(self.values)

    def __exit__(self, *_exc: object) -> None:
        for key in self.values:
            self.world.env.pop(key, None)


def runner_claim() -> None:
    """What an agent's runner does with its bead before the model starts."""
    from sase.agent.start_refusal import StartRefusedError
    from sase.axe.run_agent_runner_launch import _promote_bead_claim

    spawn = json.load(sys.stdin)
    artifacts = Path(spawn["artifacts_dir"])
    name = spawn["agent_name"] or f"coder-{artifacts.name}"
    state: Any = SimpleNamespace(
        agent_name=name,
        project_name=spawn["project_name"],
        workspace_dir=spawn["workspace_dir"],
        workspace_num=spawn["workspace_num"],
        artifacts_dir=str(artifacts),
        artifacts_timestamp=artifacts.name,
        prompt=spawn["prompt"],
        held_bead_claim=None,
    )
    bootstrap: Any = SimpleNamespace(
        info=SimpleNamespace(bead_id=spawn["directive_bead_id"]),
        force_reuse_bead_association=None,
        agent_meta={"name": name},
    )
    go = Path(spawn["go"])
    Path(f"{go}-{spawn['timestamp']}").touch()
    while not go.exists():
        time.sleep(0.005)
    try:
        _promote_bead_claim(state, bootstrap)
    except (StartRefusedError, RuntimeError) as exc:
        reply = {"claimed": False, "name": name, "why": str(exc)}
    else:
        reply = {"claimed": True, "name": name, "prompt": state.prompt}
    print(json.dumps(reply))


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


def _review(r: Rescue) -> dict[str, Any]:
    """The first agent is killed, and its replacement returns the work."""
    first = r.dispatch()
    alive = r.refused()
    killed = r.w.cli("agent", "kill", "-n", first.name, cwd=r.checkout)
    assert first.process.wait(timeout=20) != 0, killed.stdout + killed.stderr
    # The runner of a killed agent writes this on its way out.
    r.done(first, "killed")
    too_early = r.refused()
    r.long_ago(first)
    r.tick()
    spawn = r.launch()
    (claim,) = r.claims(spawn)
    coder = r.start(claim["name"], Path(spawn["artifacts_dir"]))
    r.tick()

    # The old agent comes back by itself: its runner boots again, and SASE restarts it.
    (rebooted,) = r.claims(
        {
            **spawn,
            "agent_name": first.name,
            "artifacts_dir": str(first.artifacts),
            "extra_env": {},
        }
    )
    holder = r.holder()
    restarted = r.restart(first)
    r.finish(coder)
    r.tick()
    closed = r.holder()[0]
    r.end(coder, "settled")
    r.tick()
    closed_launch = r.refused()
    return {
        "bead": r.bead,
        "first": first.name,
        "coder": coder.name,
        "alive": alive,
        "too_early": too_early,
        "claim": claim,
        "restarted": restarted,
        "rebooted": rebooted,
        "holder": holder,
        "closed": closed,
        "closed_launch": closed_launch,
        "states": r.states,
        "alerts": r.alerts,
        "request": r.request.state.value,
        "requests": len(r.w.requests()),
    }


def _race(r: Rescue) -> dict[str, Any]:
    """Two replacements pass the first check, and claim at the same moment."""
    r.end(r.dispatch())
    r.tick()
    spawns = [r.launch(), r.launch()]
    replies = r.claims(*spawns)
    (winner,) = [reply for reply in replies if reply["claimed"]]
    spawn = spawns[replies.index(winner)]
    r.start(winner["name"], Path(spawn["artifacts_dir"]))
    r.tick()
    return {
        "replies": replies,
        "winner": winner["name"],
        "holder": r.holder(),
        "third": r.refused(),
        "states": r.states,
    }


def _gate(r: Rescue) -> dict[str, Any]:
    """The first agent wrote a plan, and waits for its approval."""
    planner = r.dispatch()
    planner.process.kill()
    planner.process.wait()
    turn = {"artifacts_dir": str(planner.artifacts), "timestamp": planner.run}
    gate = _create_real_plan_gate(
        r.w, bead_id=r.bead, planner_turn=turn, plan_path=r.plan, clock=r.clock
    )
    planner.meta |= {"plan": True, "role_suffix": "--plan"}
    r._record(planner, "gated")
    r.long_ago(planner)
    r.tick()
    return {
        "member": gate["member_name"],
        "by_plan": r.refused(),
        "by_bead": r.refused(f"{r.project_tag} %id(other, bead={r.bead}) Fix it"),
        "holder": r.holder(),
        "bead": r.bead,
        "states": r.states,
    }


def _parked(r: Rescue) -> dict[str, Any]:
    """The first agent was hijacked, and is parked with its work."""
    first = r.dispatch()
    _claim_live_workspace(
        _sase_project_file(r.w),
        workspace_num=WORKSPACE,
        pid=first.process.pid,
        timestamp=first.run,
    )
    hijack = r.w.cli("agent", "hijack", first.name, cwd=r.checkout)
    assert hijack.returncode == 0, hijack.stdout + hijack.stderr
    r.long_ago(first)
    return {
        "hijack": [hijack.returncode, hijack.stdout, hijack.stderr],
        "refused": r.refused(),
        "first": first.name,
        "holder": r.holder(),
    }


def _fails_again(r: Rescue) -> dict[str, Any]:
    """The replacement fails as well, and so does the one after it."""
    r.end(r.dispatch())
    r.tick()
    alerts = [r.alerts]
    for _ in range(2):
        coder = r.replace()
        r.tick()
        r.end(coder)
        r.tick(2)
        alerts.append(r.alerts)
    return {"states": r.states, "alerts": alerts, "requests": len(r.w.requests())}


def _buried(r: Rescue, how: str) -> dict[str, Any]:
    """The card is put away while a replacement is already at work."""
    first = r.dispatch()
    r.end(first)
    r.tick()
    old = r.bead
    coder = r.replace()
    if how == "dropped":
        r.w._run([str(r.w.bob_bin), "agents", "drop", "-a", old], cwd=r.w.vault)
    elif how == "logged":
        r.w.run_log = True
        r.w.set_writer("athena")
        r.w.drop_and_log(old)
    else:
        _redo_command(r.w, old, state="failed")
    before = r.w.agent_note_text(old)
    r.w.cancels = SaseBeadCancels()
    r.tick(3)
    note = r.w.agent_note_text(old)
    return {
        "old": old,
        "coder": coder.name,
        "old_state": r.w.bob().show_agent(old).state,
        "before": before,
        "note": note,
        "states": r.states,
        "worker": coder.process.poll(),
        "requests": [[q.bead_id, q.state.value] for q in r.w.requests()],
    }


def _running_claim(r: Rescue) -> dict[str, Any]:
    """An agent that already runs claims the bead by its ID."""
    first = r.dispatch()
    alive_agent = r.start("helper", r.artifacts(), bead="")

    def claim() -> dict[str, Any]:
        with r.acting_as(alive_agent):
            proc = r.w.cli("bob", "claim", r.bead, "-f", "json", cwd=r.checkout)
        return {"code": proc.returncode, **json.loads(proc.stdout or proc.stderr)}

    held = claim()
    r.end(first)
    r.tick()
    claims = [claim(), claim()]
    bound = json.loads((alive_agent.artifacts / "agent_meta.json").read_text())
    r.states.append(r.card)
    r.tick()
    holder = r.holder()
    r.finish(alive_agent)
    r.tick()
    alive_agent.meta["bead_id"] = bound["bead_id"]
    r.end(alive_agent, "settled")
    r.tick()
    return {
        "bead": r.bead,
        "held": held,
        "claims": claims,
        "bound": bound["bead_id"],
        "holder": holder,
        "states": r.states,
        "alerts": r.alerts,
    }


SCENARIOS: dict[str, Callable[[Rescue], dict[str, Any]]] = {
    "review": _review,
    "race": _race,
    "gate": _gate,
    "parked": _parked,
    "fails_again": _fails_again,
    "dropped": lambda r: _buried(r, "dropped"),
    "logged": lambda r: _buried(r, "logged"),
    "replaced": lambda r: _buried(r, "replaced"),
    "running_claim": _running_claim,
}


def run_takeover_driver(
    root: Path, bob_bin: Path, scenario: str
) -> tuple[dict[str, Any], MixedSaseWorld]:
    rescue = Rescue(root, bob_bin)
    try:
        report = SCENARIOS[scenario](rescue)
    finally:
        rescue.close()
    rescue.w.assert_paths_isolated()
    return report, rescue.w


__all__ = ["run_takeover_driver", "runner_claim"]
