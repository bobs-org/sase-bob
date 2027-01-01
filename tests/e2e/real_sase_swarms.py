"""Task swarms from a Bob task to its return, with every process but the model real.

Runs in the isolated driver. The block goes through Bob's real intake and gate. Then
``sase bead work`` starts SASE's detached runners. They clone numbered workspaces, wait
for each other, and end through the real finalizers, which save diffs and push commits
to bare remotes in the sandbox. Only the model is scripted: a small program stands in
for the ``fakey`` binary. It runs the steps that a scenario wrote for the agent, with
the environment an agent's commands get, and then lets the real ``fakey`` reply.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from signal import SIGKILL
from typing import Any

from bob_sase.ledger import Request
from bob_sase.sase_api import SaseBeadCancels
from e2e import real_sase_sandbox as sandbox
from e2e.real_sase_blocks import _fenced_block, _settle, _tick, _write_note
from e2e.real_sase_completion import upsert_agent_index_row
from e2e.real_sase_plans import _setup_plans_world
from e2e.real_sase_research import _sync_sase_beads
from e2e.real_sase_routes import _install_mapped_gh_responder
from e2e.real_sase_sandbox import (
    BODY_SLUG,
    SASE_KEY,
    SASE_SLUG,
    SIDECAR_ROLES,
    MixedSaseWorld,
)

#: How long a scenario waits for its agents, and a scripted turn for the scenario.
SECONDS = 120
#: SASE waits two minutes for something to resume an agent that failed.
LONG_AGO = 3600.0
#: The name of every saved diff starts with this moment.
SAVED_AT = "261215_170000"
FORK = "%{%m:opus | %m:sonnet} Fix the cache."

_MODEL = """\
#!{python}
import json, os, pathlib, subprocess, sys, time

root = pathlib.Path({root!r})
name = os.environ["SASE_AGENT_NAME"]
prompt = sys.stdin.read()
number = 1
while True:
    try:
        with open(root / f"{{name}}.{{number}}.prompt", "x") as stream:
            stream.write(prompt)
        break
    except FileExistsError:
        number += 1
script = root / f"{{name}}.{{number}}.json"
env = {{**os.environ, "PROMPT_FILE": str(root / f"{{name}}.{{number}}.prompt")}}
reply = "Done."
for step in json.loads(script.read_text()) if script.exists() else []:
    if "signal" in step:
        (root / step["signal"]).touch()
    elif "wait_for" in step:
        until = time.monotonic() + {seconds}
        while not (root / step["wait_for"]).exists():
            if time.monotonic() > until:
                sys.exit("nothing sent " + step["wait_for"])
            time.sleep(0.05)
    elif "reply" in step:
        reply = step["reply"]
    elif "fail" in step:
        sys.exit(step["fail"])
    else:
        done = subprocess.run(
            step["run"],
            env=env,
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
        )
        with open(root / f"{{name}}.{{number}}.log", "a") as log:
            row = [step["run"], done.returncode, done.stdout, done.stderr]
            log.write(json.dumps(row) + "\\n")
os.environ["FAKEY_REPLY"] = reply
sys.exit(subprocess.run([{fakey!r}, *sys.argv[1:]], input="", text=True).returncode)
"""

#: Finish the turn: declare a commit for every repository that has changes.
_DECLARE = """\
import json, subprocess, sys

def sase(*argv, **kwargs):
    done = subprocess.run(["sase", *argv], text=True, stdout=subprocess.PIPE, **kwargs)
    print(done.stdout)
    if done.returncode:
        sys.exit(done.returncode)
    return done.stdout

manifest = json.loads(sase("final", "context", "-f", "json"))["manifest_template"]
for payload in manifest["payloads"]:
    for repository in payload["payload"].get("repositories", []):
        repository.update(
            action="commit", message="fix: repair the cache", bead_action="keep"
        )
sase("final", "submit", "-", input=json.dumps(manifest))
"""

#: Do what the land agent's prompt says: go through ``wait.results`` and apply a diff.
_APPLY = """\
import json, os, pathlib, subprocess, sys

prompt = pathlib.Path(os.environ["PROMPT_FILE"]).read_text()
start = prompt.index('[{"name": ')
results, _end = json.JSONDecoder().raw_decode(prompt[start:])
seen = {
    result["name"]: {
        "outcome": result["outcome"],
        "reply": pathlib.Path(result["reply_path"]).read_text(),
        "diffs": [
            {**diff, "text": pathlib.Path(diff["path"]).read_text()}
            for diff in result["diffs"]
        ],
        "commits": len(result["commits"]),
    }
    for result in results
}
print(json.dumps(seen))
for name in sys.argv[1:]:
    for diff in seen[name]["diffs"]:
        subprocess.run(["git", "apply", "--3way", diff["path"]], check=True)
"""

#: ``sase bead work``, whose process dies when it is about to start its second agent.
_HALF_LAUNCH = """\
import os, runpy, sys
import sase.agent.launcher as launcher

spawn, started = launcher.spawn_agent_subprocess, []

def dies(*args, **kwargs):
    if started:
        os._exit(137)
    started.append(spawn(*args, **kwargs))
    return started[0]

launcher.spawn_agent_subprocess = dies
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""

Step = dict[str, Any]


def run(*argv: str) -> Step:
    return {"run": argv}


def signal(name: str) -> Step:
    return {"signal": name}


def wait_for(name: str) -> Step:
    return {"wait_for": name}


def reply(text: str) -> Step:
    return {"reply": text}


class Swarm:
    """One Bob task whose block starts several agents."""

    def __init__(self, root: Path, bob_bin: Path) -> None:
        # SASE finds the processes of a run by its project's name, its workspace and the
        # second it started in, on the whole machine. Two cases that run side by side
        # must not find each other's.
        sandbox.SASE_DISPLAY = f"Sase Lab {uuid.uuid4().hex[:8]}"
        self.w: MixedSaseWorld = _setup_plans_world(root, bob_bin)["mixed"]
        self.w.set_writer("athena")
        self.w.cancels = SaseBeadCancels()
        assert self.w.sase_root is not None and self.w.sase_bare is not None
        self.checkout, self.remote = self.w.sase_root, self.w.sase_bare
        self.turns = root / "turns"
        self.turns.mkdir()
        self.cards: list[list[str | None]] = []
        self._write_scripts(root)
        self._configure()

    def _write_scripts(self, root: Path) -> None:
        bin_dir = Path(sys.executable).parent
        for name, text in (
            (
                "model",
                _MODEL.format(
                    python=sys.executable,
                    root=str(self.turns),
                    seconds=SECONDS,
                    fakey=str(bin_dir / "fakey"),
                ),
            ),
            ("declare.py", _DECLARE),
            ("apply.py", _APPLY),
            ("half_launch.py", _HALF_LAUNCH),
        ):
            (root / name).write_text(text)
        (root / "model").chmod(0o755)
        # Git runs it as the editor that changes nothing, when a push meets another one.
        (root / "tools-bin" / "true").symlink_to("/usr/bin/true")
        # Every diff is saved in the same second, as far as its file name goes.
        (root / "clock").mkdir()
        (root / "clock" / "sitecustomize.py").write_text(
            "from sase.workflows.commit_utils import workspace\n"
            f"workspace.generate_timestamp = lambda: {SAVED_AT!r}\n"
        )
        # What axe gives the job that looks at waiting agents.
        self.context = root / "wait-checks.json"
        self.context.write_text(
            json.dumps(
                {
                    "max_hook_runners": 1,
                    "max_agent_runners": 8,
                    "zombie_timeout_seconds": 7200,
                    "query": "",
                    "lumberjack_name": "waits",
                    "state_dir": str(root / "axe"),
                    "all_patches_file": "",
                    "filtered_patches_file": "",
                }
            )
        )
        self.env = {
            "SASE_LLM_EXEC_PROVIDER": "fakey",
            "SASE_FAKEY_PATH": str(root / "model"),
            "FAKEY_STATE_DIR": str(root / "fakey"),
            "SASE_TMPDIR": str(root / "tmp"),
            "SASE_DETACH_SCOPE_DISABLE": os.environ["SASE_DETACH_SCOPE_DISABLE"],
            "PYTHONPATH": str(root / "clock"),
        }

    def _configure(self) -> None:
        """Let several agents run at once, and never retry a failed one by itself."""
        from sase.config.core import clear_config_cache

        path = self.w.home / ".config" / "sase" / "sase.yml"
        config = json.loads(path.read_text())
        config["max_running_agents"] = 8
        config["llm_provider"] = {
            "retry": {"fakey": {"max_retries": 0, "spawn_new_agent": False}}
        }
        path.write_text(json.dumps(config))
        clear_config_cache()
        # A real project tracks these, so every new workspace has them.
        (self.checkout / ".gitignore").write_text(".sase/\nsase/repos/\n")
        (self.checkout / "cache.txt").write_text("broken\n")
        for args in (
            ("add", "-f", ".gitignore", "cache.txt", "sase/sase.yml"),
            ("commit", "-qm", "Keep SASE's own files out"),
            ("push", "-q", "origin", "HEAD:main"),
        ):
            self.w._run(["git", *args], cwd=self.checkout)
        self.base = self.commits()
        head = self.w._run(["git", "rev-parse", "HEAD"], cwd=self.checkout)
        self.evidence = head.stdout.strip()

    # The task ---------------------------------------------------------------

    def dispatch(self, block: str) -> str:
        """Tag a task with ``block``, and approve its launch."""
        line = _fenced_block("- [ ] #task Fix cache #agent ^cache\n", f"{block}\n")
        self.note = _write_note(
            self.w, stem="sase-lab", project_name=self.w.sase_name, lines=[line]
        )
        _settle(self.w, "first run")
        gate = self.request.gate_request_id
        assert gate, self.request
        outcome = self.w.answer_launch(gate)
        assert outcome.status == "ok", outcome
        self.bead = str(self.request.bead_id)
        return self.bead

    @property
    def request(self) -> Request:
        (request,) = self.w.requests()
        return request

    def tick(self, count: int = 1) -> list[str | None]:
        """Let dispatch run ``count`` more minutes, and note what the card says."""
        for _ in range(count):
            self.w.advance(60)
            _tick(self.w, "harvest")
        raw = self.w.bob().show_agent(self.bead).raw
        card = [raw.get("state"), raw.get("reason"), self.request.note_progress]
        self.cards.append(card)
        return card

    def events(self, operation: str) -> list[dict[str, Any]]:
        """Published events for this task, including any duplicate writes."""
        _sync_sase_beads(self.w, "pull")
        assert self.w.sase_beads_dir is not None
        streams = (self.w.sase_beads_dir / "events").rglob("*.jsonl")
        return [
            event
            for path in streams
            for row in path.read_text().splitlines()
            if (event := json.loads(row))["operation"] == operation
            and event["issue_id"] == self.bead
        ]

    def bead_facts(self) -> dict[str, Any]:
        returns = self.events("return_recorded")
        bead = self.w.beads.bead(SASE_KEY, self.bead)
        assert bead is not None
        return {"status": str(bead.status), "returns": len(returns)}

    def commits(self) -> list[str]:
        """The subjects on the remote's main branch, the newest first."""
        log = self.w._run(["git", "log", "--format=%s", "main"], cwd=self.remote)
        return log.stdout.splitlines()

    def landed(self) -> list[str]:
        """What the agents have pushed."""
        return self.commits()[: -len(self.base)]

    def content(self, name: str) -> str:
        shown = self.w._run(["git", "show", f"main:{name}"], cwd=self.remote)
        return shown.stdout

    # The agents -------------------------------------------------------------

    def sase(self, *args: str) -> subprocess.CompletedProcess[str]:
        """Run a command as the person, in the project's own checkout."""
        self.w.env.update(self.env)
        return self.w.cli(*args, cwd=self.checkout)

    def work(self) -> str:
        """Start the agents that the task still needs."""
        _sync_sase_beads(self.w, "pull")
        done = self.sase("bead", "work", self.bead, "--yes-to-all")
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout

    def dies_while_launching(self) -> int:
        """Start the agents from a process that dies after the first one."""
        _sync_sase_beads(self.w, "pull")
        script = str(self.w.root / "half_launch.py")
        sase = self.w.env["SASE_BIN"]
        done = subprocess.run(
            [sys.executable, script, sase, "bead", "work", self.bead, "--yes-to-all"],
            cwd=self.checkout,
            env={**self.w.env, **self.env},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=SECONDS,
        )
        return done.returncode

    def turn(self, member: str, *steps: Step, number: int = 1) -> None:
        """Script the ``number``-th turn of the agent ``<bead>.<member>``."""
        path = self.turns / f"{self.bead}.{member}.{number}.json"
        path.write_text(json.dumps(steps))

    def edit(self, text: str) -> Step:
        code = "import pathlib, sys; pathlib.Path('cache.txt').write_text(sys.argv[1])"
        return run(sys.executable, "-c", code, f"{text}\n")

    @property
    def declare(self) -> Step:
        return run(sys.executable, str(self.w.root / "declare.py"))

    def apply(self, *members: str) -> Step:
        """Read what the others left, and apply the diffs of ``members``."""
        names = [f"{self.bead}.{member}" for member in members]
        return run(sys.executable, str(self.w.root / "apply.py"), *names)

    def returns(self) -> tuple[Step, Step]:
        return (
            run(
                *("sase", "bead", "return", self.bead, "-o", "done"),
                *("-s", "The cache works", "-v", "Read cache.txt"),
                *("-e", self.evidence),
            ),
            run("sase", "bead", "close", self.bead, "--note", "Read cache.txt"),
        )

    def saves(self, member: str, *before: Step) -> None:
        """``member`` tries a fix of its own, and leaves it for the owner."""
        self.turn(member, *before, self.edit(member), self.declare)

    def lands(self, member: str, *before: Step, use: str = "sonnet") -> None:
        """``member`` applies one of the diffs, and returns the task."""
        self.turn(member, *before, self.apply(use), *self.returns(), self.declare)

    def runs(self) -> dict[str, list[Path]]:
        """Each agent's runs by its name without the bead's, the oldest first."""
        from sase.core.agent_artifact_paths import iter_agent_artifact_dirs

        found: dict[str, list[Path]] = {}
        for path in iter_agent_artifact_dirs(SASE_KEY, newest_first=False):
            meta = self.read(path / "agent_meta.json")
            if name := str(meta.get("name") or ""):
                found.setdefault(name.removeprefix(f"{self.bead}."), []).append(path)
        return found

    def run_ids(self) -> dict[str, list[str]]:
        runs = self.runs().items()
        return {member: [path.name for path in paths] for member, paths in runs}

    @staticmethod
    def read(path: Path) -> dict[str, Any]:
        try:
            return dict(json.loads(path.read_text()))
        except (OSError, ValueError):
            return {}

    def last(self, member: str) -> dict[str, Any]:
        """The metadata of the member's latest run, with its end in ``done``."""
        path = self.runs()[member][-1]
        done = self.read(path / "done.json")
        return {**self.read(path / "agent_meta.json"), "done": done, "path": path}

    def ended(self, *members: str) -> Callable[[], bool]:
        def check() -> bool:
            runs = self.runs()
            return all(
                member in runs and (runs[member][-1] / "done.json").exists()
                for member in members
            )

        return check

    def exited(self, member: str) -> Callable[[], bool]:
        """Whether nothing of the member's last run is left."""
        pid = int(self.last(member)["pid"])
        return lambda: not Path(f"/proc/{pid}").exists()

    def sent(self, name: str) -> Callable[[], bool]:
        return (self.turns / name).exists

    def send(self, name: str) -> None:
        (self.turns / name).touch()

    def until(self, reached: Callable[[], bool], what: str) -> None:
        """Wait for ``reached`` while SASE's scheduler looks at who can start."""
        checks = str(Path(sys.executable).with_name("sase_job_wait_checks"))
        end = time.monotonic() + SECONDS
        while not reached():
            if time.monotonic() > end:
                raise AssertionError(f"timed out: {what}\n{self.dump()}")
            checked = subprocess.run(
                [checks, "--context", str(self.context)],
                cwd=self.checkout,
                env={**self.w.env, **self.env},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            assert checked.returncode == 0, checked.stdout + checked.stderr
            time.sleep(0.2)

    def ran(self, member: str, number: int = 1) -> list[tuple[list[str], int, str]]:
        """The commands of a turn, their exit codes, and what they printed."""
        path = self.turns / f"{self.bead}.{member}.{number}.log"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return [(argv, code, out + err) for argv, code, out, err in rows]

    def failures(self) -> list[Any]:
        """Every command of a scripted turn that failed."""
        found = []
        for path in sorted(self.turns.glob("*.log")):
            for line in path.read_text().splitlines():
                argv, code, out, err = json.loads(line)
                if code:
                    found.append([path.stem, argv, code, out[-800:], err[-800:]])
        return found

    def seen_by(self, member: str) -> dict[str, Any]:
        """What ``wait.results`` gave the member, as it read it."""
        for argv, code, out in self.ran(member):
            if argv[1].endswith("apply.py"):
                assert code == 0, out
                results = json.loads(out.splitlines()[0])
                return {
                    name.removeprefix(f"{self.bead}."): result
                    for name, result in results.items()
                }
        raise AssertionError(f"{member} read no results")

    def dump(self) -> str:
        lines = [str(self.cards), json.dumps(self.failures(), indent=1)]
        for member, paths in self.runs().items():
            for path in paths:
                meta = self.read(path / "agent_meta.json")
                done = self.read(path / "done.json")
                lines.append(
                    f"{member}: {path.name} {meta.get('lifecycle_phase')} "
                    f"{done.get('outcome')} {str(done.get('error'))[:500]}"
                )
                output = Path(str(meta.get("output_path")))
                if output.is_file() and done.get("outcome") != "completed":
                    lines.append(output.read_text()[-1500:])
        return "\n".join(lines)

    def report(self, **facts: Any) -> dict[str, Any]:
        """What every scenario ends with."""
        runs = self.runs()
        return {
            "bead": self.bead,
            "cards": self.cards,
            "runs": {member: len(paths) for member, paths in runs.items()},
            "waits": {
                member: [
                    name.removeprefix(f"{self.bead}.")
                    for name in self.last(member).get("wait_for") or []
                ]
                for member in runs
            },
            "failures": self.failures(),
            "landed": self.landed(),
            "cache": self.content("cache.txt"),
            "note": self.w.agent_note_text(self.bead),
            **self.bead_facts(),
            **facts,
        }

    def close(self) -> None:
        """Stop every agent that a scenario left."""
        for paths in self.runs().values() if hasattr(self, "bead") else ():
            for path in paths:
                pid = self.read(path / "agent_meta.json").get("pid")
                if pid and not (path / "done.json").exists():
                    with contextlib.suppress(OSError):
                        os.killpg(int(pid), SIGKILL)


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


def _fork(s: Swarm) -> dict[str, Any]:
    """Two agents save a diff in the same second, and one commit lands.

    First, one of them also tries everything that only the owner may do.
    """
    bead = s.dispatch(FORK)
    s.saves("opus")
    s.saves(
        "sonnet",
        signal("sonnet-up"),
        wait_for("sonnet-go"),
        *s.returns(),
        run("sase", "bob", "answer", bead, "The cache is cold."),
        run("sase", "bob", "claim", bead, "-f", "json"),
    )
    s.lands("land", signal("land-up"), wait_for("land-go"))
    table = s.work()
    s.until(s.ended("opus"), "opus saves its diff")
    s.until(s.sent("sonnet-up"), "sonnet starts")
    s.tick()
    s.send("sonnet-go")
    s.until(s.sent("land-up"), "the land agent starts")
    before = s.bead_facts()
    s.tick()
    s.send("land-go")
    s.until(s.ended("land"), "the land agent returns the task")
    s.tick(2)
    refused = [row for row in s.ran("sonnet") if row[0][0] == "sase"]
    rows = [
        json.loads((s.last(member)["path"] / "commit_results.json").read_text())
        for member in ("opus", "sonnet")
    ]
    return s.report(
        table=table,
        before=before,
        saved=rows,
        diffs=[[Path(row["diff_path"]).read_text() for row in run] for run in rows],
        seen=s.seen_by("land"),
        refused=[[argv[:3], code, out] for argv, code, out in refused],
    )


def _added(s: Swarm) -> dict[str, Any]:
    """``audit`` runs beside a chain of two, so a land agent waits for both ends."""
    s.dispatch(
        "%id:research Find out why the cache is cold.\n---\n"
        "%id:build %wait Fix the cache.\n---\n%id:audit Audit the cache."
    )
    s.turn("research", reply("The cache is never filled."))
    s.saves("build")
    s.turn("audit", reply("The audit found a stale key."))
    s.lands("land", use="build")
    table = s.work()
    s.until(s.ended("land"), "the land agent returns the task")
    s.tick(2)
    return s.report(table=table, seen=s.seen_by("land"))


def _own_last_step(s: Swarm) -> dict[str, Any]:
    """The block's own last step owns the task, and SASE adds nothing."""
    s.dispatch(
        f"{FORK}\n---\n%wait\nPick the smaller diff that includes a regression test."
    )
    s.saves("opus")
    s.saves("sonnet")
    s.lands("s2", use="opus")
    table = s.work()
    s.until(s.ended("s2"), "the last step returns the task")
    s.tick(2)
    return s.report(table=table, seen=s.seen_by("s2"))


def _retry(s: Swarm) -> dict[str, Any]:
    """One agent fails. A retry starts it alone, and then the land agent runs."""
    s.dispatch(FORK)
    s.saves("opus")
    s.turn("sonnet", {"fail": 3})
    s.lands("land")
    s.work()
    s.until(s.ended("opus", "sonnet"), "both agents end")
    s.until(s.exited("sonnet"), "the failed agent is gone")
    failed = s.last("sonnet")["path"] / "done.json"
    done = json.loads(failed.read_text())
    failed.write_text(json.dumps({**done, "finished_at": time.time() - LONG_AGO}))
    upsert_agent_index_row(failed.parent)
    s.tick(2)
    before = s.run_ids()
    s.turn("sonnet", s.edit("sonnet"), s.declare, number=2)
    s.work()
    s.until(s.ended("land"), "the land agent returns the task")
    s.tick(2)
    return s.report(before=before, after=s.run_ids(), seen=s.seen_by("land"))


def _half_launch(s: Swarm) -> dict[str, Any]:
    """The launch dies after its first agent. The retry starts the other two."""
    s.dispatch(FORK)
    s.saves("opus", signal("opus-up"), wait_for("opus-go"))
    s.saves("sonnet")
    s.lands("land")
    code = s.dies_while_launching()
    s.until(s.sent("opus-up"), "opus starts")
    half = sorted(s.runs())
    s.work()
    s.send("opus-go")
    s.until(s.ended("land"), "the land agent returns the task")
    s.tick(2)
    return s.report(code=code, half=half)


def _cancel(s: Swarm) -> dict[str, Any]:
    """The person cancels the task while the land agent is at work."""
    s.dispatch(FORK)
    s.saves("opus")
    s.saves("sonnet")
    s.lands("land", signal("land-up"), wait_for("never"))
    s.work()
    s.until(s.sent("land-up"), "the land agent starts")
    s.tick()
    pid = int(s.last("land")["pid"])
    os.kill(pid, 0)
    task = s.note.read_text()
    assert "- [/] #task" in task, task
    s.note.write_text(task.replace("- [/] #task", "- [-] #task"))
    s.tick()
    for _ in range(3):  # Bob acts once a whole sync has begun after the cancel.
        s.w.advance(61)
        s.w.sync()
        s.tick()
    alive = [
        member
        for member, paths in s.runs().items()
        for path in paths
        if not (path / "done.json").exists()
    ]
    return s.report(
        alive=alive,
        process=Path(f"/proc/{pid}").exists(),
        request=s.request.state.value,
    )


def _plan(s: Swarm) -> dict[str, Any]:
    """``#plan`` on a fork: both draft, and the owner asks to approve one plan."""
    from sase.gate_turn.store import list_gate_turns

    s.env["SASE_FEATURE_FLAGS"] = json.dumps({"bead_contributions": True})
    bead = s.dispatch(f"#plan {FORK}")

    def draft(name: str, text: str) -> str:
        path = s.w.root / f"{name}_plan.md"
        path.write_text(
            "---\ntier: tale\ntitle: Fix the cache\ngoal: The cache is warm\n"
            "size: small\n"
            f"project: {SASE_KEY}\nbead: {bead}\n---\n# Plan\n\n{text}\n"
        )
        return str(path)

    for member, text in (("opus", "Fill it first."), ("sonnet", "Fill it late.")):
        path = draft(member, text)
        s.turn(
            member,
            run("sase", "plan", "validate", path),
            run("sase", "artifact", "create", "-k", "plan", "-m", "-p", path),
        )
    propose = run("sase", "plan", "propose", draft("cache", "Fill it at the start."))
    s.turn("land", s.apply(), propose)
    table = s.work()
    s.until(s.ended("land--plan"), "the land agent proposes its plan")
    s.tick(2)
    s.turn("land--code", s.edit("planned"), *s.returns(), s.declare)
    gates = [[turn.kind, turn.member_agent_name] for turn in list_gate_turns()]
    approved = s.sase("plan", "approve")
    assert approved.returncode == 0, approved.stdout + approved.stderr
    s.until(s.ended("land--code"), "the coder returns the task")
    s.tick(2)
    return s.report(
        table=table,
        gates=gates,
        prompts={
            member: (s.turns / f"{bead}.{member}.1.prompt").read_text()
            for member in ("opus", "sonnet", "land")
        },
        seen=s.seen_by("land"),
    )


def _private(s: Swarm) -> dict[str, Any]:
    """A private task may start a swarm, unless one of its agents writes publicly."""
    words = {BODY_SLUG: "PRIVATE", SASE_SLUG: "PUBLIC"}
    slugs = words | {
        f"{slug}--{role}": word
        for slug, word in words.items()
        for role in SIDECAR_ROLES
    }
    _install_mapped_gh_responder(s.w, {**slugs, f"{BODY_SLUG}--plans": "PUBLIC"})
    (s.w.sase_home / "bob_sase" / "store_visibility.json").unlink()
    note = _write_note(
        s.w,
        stem="body",
        project_name=s.w.body_name,
        lines=[
            _fenced_block(f"- [ ] #task {name} #agent ^{name}\n", f"{block}\n")
            for name, block in (("allowed", FORK), ("plans", f"#plan {FORK}"))
        ],
    )
    _settle(s.w, "private")
    return {
        "note": note.read_text().splitlines(),
        "requests": [
            [row.block_id, row.state.value, row.visibility, row.swarm is not None]
            for row in s.w.requests()
        ],
        "public_beads": len(s.w.beads.issues(SASE_KEY)),
    }


SCENARIOS: dict[str, Callable[[Swarm], dict[str, Any]]] = {
    "fork": _fork,
    "added": _added,
    "own_last_step": _own_last_step,
    "retry": _retry,
    "half_launch": _half_launch,
    "cancel": _cancel,
    "plan": _plan,
    "private": _private,
}


def run_swarms_driver(
    root: Path, bob_bin: Path, scenario: str
) -> tuple[dict[str, Any], MixedSaseWorld]:
    from e2e.real_sase_followers import FOLLOWER_SCENARIOS

    swarm = Swarm(root, bob_bin)
    try:
        report = (SCENARIOS | FOLLOWER_SCENARIOS)[scenario](swarm)
    except BaseException:
        if hasattr(swarm, "bead"):
            print(swarm.dump(), file=sys.stderr)
        raise
    finally:
        swarm.close()
    swarm.w.assert_paths_isolated()
    return report, swarm.w


__all__ = ["run_swarms_driver"]
