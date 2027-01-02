"""A fixture vault, fake SASE adapters, and a real debug ``bob`` for e2e ticks."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    import pytest

from bob_sase.bob_client import BobClient
from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.draft import VAULT_INSTRUCTIONS
from bob_sase.journal import journal_path
from bob_sase.launch_gate import LAUNCH, GateOutcome, answer_gate
from bob_sase.ledger import Ledger, LedgerState, Request, ledger_path
from bob_sase.ledger.rows import EXTERNAL_REF_PREFIX, iso, request_digest
from bob_sase.returns import FENCE_INFO
from bob_sase.sase_api import BeadDraft, draft_in_store
from bob_sase.sase_client import SaseProject
from bob_sase.store import MemoryUploader
from bob_sase.tick import TickResult, run_tick
from bob_sase.visibility import StoreVisibility
from e2e.privacy import (
    SNAPSHOT_MARKER,
    assert_clean,
    scan_blobs,
    skip_bob_argv,
)
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads
from fakes.fake_cancels import FakeBeadCancels
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_host_completion import FakeHostCompletion
from fakes.sase_data import project_row, write_done

S = LedgerState

PROJECT_KEY: Final = "gh_e2e-org__garden-lab"
PROJECT_NAME: Final = "Garden Lab"
NOTE: Final = "areas/garden-lab.md"
WRITER: Final = "athena"
OTHER_HOST: Final = "apollo"
#: A machine whose computer has another hostname than its row has a name.
MAC: Final = "mac"
MAC_HOSTNAME: Final = "Kellys-MacBook-Pro.local"
MAC_HOSTS: Final = ("kellys-macbook-pro-local", "kellys-mbp")
START: Final = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
SETTLE: Final = 60
BLOCK: Final = "garden-water"
SASE_BIN: Final = Path(sys.executable).parent / "sase"

SENTINEL_NOTE: Final = "ZX9Q_NOTE_BULLET_PRIV"
SENTINEL_CHILD: Final = "ZX9Q_CHILD_TASK_PRIV"
SENTINEL_IMAGE: Final = "zx9q-secret-image.png"
SENTINEL_MAIL: Final = "zx9q-mail-lease-priv"
SENTINEL_SIBLING: Final = "ZX9Q_SIBLING_TASK_PRIV"
SENTINEL_LINKED: Final = "ZX9Q_LinkedPrivate"
SENTINEL_ANCESTOR: Final = "ZX9Q_AncestorPrivate"
SENTINEL_EMBEDDED: Final = "zx9q.example.invalid"
VETTED_URL: Final = f"https://{SENTINEL_EMBEDDED}/n"
TASK_HEADER: Final = f"Task: {NOTE}#^{BLOCK} · in garden-lab ‹ {SENTINEL_ANCESTOR}"  # noqa: RUF001
SENTINELS: Final = (
    SENTINEL_NOTE,
    SENTINEL_CHILD,
    SENTINEL_IMAGE,
    SENTINEL_MAIL,
    SENTINEL_SIBLING,
    SENTINEL_LINKED,
    SENTINEL_ANCESTOR,
    SENTINEL_EMBEDDED,
)

LINK_RE: Final = re.compile(
    r"\[\[agents/(?P<year>\d{4})/(?P<bead>[^\]|]+)\|🤖 (?P<label>[^\]]+)\]\]"
)
PICKUP_RE: Final = re.compile(r"\*[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}\*")
SDD_ENV: Final = (
    "SASE_SDD_DIR",
    "SASE_SDD_BEADS_DIR",
    "SASE_SDD_PLANS_DIR",
    "SASE_SDD_RESEARCH_DIR",
)


class CrashInjected(RuntimeError):
    """A one-shot test interrupt that must escape the tick."""


class RecordingBob(BobClient):
    """``BobClient`` that records every subprocess before the caller parses it."""

    def __init__(
        self,
        bob_bin: str,
        *,
        env: Mapping[str, str],
        log: list[dict[str, Any]],
        timeout: float = 60.0,
    ) -> None:
        super().__init__(bob_bin, env=env, timeout=timeout)
        self.log = log

    def _run(
        self, args: Sequence[str], *, payload: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        proc = super()._run(args, payload=payload)
        response: object | None
        try:
            response = json.loads(proc.stdout) if proc.stdout.strip() else None
        except json.JSONDecodeError:
            response = None
        self.log.append(
            {
                "argv": [self.bob_bin, *args],
                "returncode": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "payload": response,
                "env": {
                    key: self.env.get(key)
                    for key in (
                        "HOSTNAME",
                        "BOB_NOW",
                        "BOB_AGENTS_TEST_FAIL_AFTER_NOTE_WRITE",
                    )
                },
            }
        )
        return proc


@dataclass
class Clock:
    now: datetime = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    @property
    def bob_now(self) -> str:
        return self.now.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


@dataclass
class Directory:
    project: SaseProject
    store: StoreVisibility
    extras: list[SaseProject] = field(default_factory=list)

    def projects(self) -> list[SaseProject]:
        return [self.project, *self.extras]

    def visibility(self, project: SaseProject) -> StoreVisibility:
        if project.key == self.project.key:
            return self.store
        return StoreVisibility("other/repo", "private", "metadata")


class Suite:
    """One isolated dispatch world: fixture vault, ledger, and fake SASE."""

    def __init__(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch, bob_bin: Path
    ) -> None:
        self.tmp = tmp
        self.monkeypatch = monkeypatch
        self.bob_bin = bob_bin
        self.clock = Clock()
        self.root = tmp / "world"
        self.vault = self.root / "vault"
        self.home = self.root / "home"
        self.sase_home = self.root / "sase-home"
        self.sandbox = self.root / "sandbox"
        self.bob_calls: list[dict[str, Any]] = []
        self.ticks: list[TickResult] = []
        self.gate_results: list[GateOutcome] = []
        self.beads = FakeBeads()
        self.image_uploader = MemoryUploader()
        self.gates = FakeGates()
        self.launcher = FakeLauncher()
        self.agents = FakeAgents()
        self.notifier = FakeNotifier()
        self.project = SaseProject.from_json(
            project_row(PROJECT_KEY, PROJECT_NAME), "e2e"
        )
        self.store = StoreVisibility("e2e-org/garden-lab", "private", "metadata")
        self.directory = Directory(self.project, self.store)
        self.dispatch: dict[str, Any] = {
            "enabled": True,
            "settle_seconds": SETTLE,
        }
        self.allow_public: bool = True
        #: Enforced generations need seeded host verdicts; ``None`` keeps it off.
        self.host_completion: FakeHostCompletion | None = None
        #: Says who stopped a bead's agents, which harvest asks about a failed run.
        self.cancels = FakeBeadCancels(self.beads)
        #: The ``bob_sase.modes`` that are on, such as ``{"research": True}``.
        self.modes: dict[str, bool] = {}
        #: Extra Bob config, such as a ``questions:`` block.
        self.bob_config: str = ""
        #: Bob's switch for the Agent Log, ``agents.run_log``.
        self.run_log: bool = False
        self.private_sources: list[str] = []
        #: Edited tasks reach their beads, if this sase lets them.
        self.live_updates: bool = False
        self.env: dict[str, str] = {}
        self.host = WRITER
        self._faults: dict[str, str] = {}

    # ------------------------------------------------------------------ #
    # Setup
    # ------------------------------------------------------------------ #

    def setup(self, *, run_baseline: bool = True) -> None:
        """Create the isolated vault and optionally run the fake baseline tick."""
        self.root.mkdir(exist_ok=True)
        self.vault.mkdir()
        self.home.mkdir(exist_ok=True)
        self.sase_home.mkdir(exist_ok=True)
        self.sandbox.mkdir(exist_ok=True)
        (self.vault / "areas").mkdir()
        (self.vault / "img").mkdir()
        (self.vault / "mail" / "2026").mkdir(parents=True)
        (self.vault / "img" / SENTINEL_IMAGE).write_bytes(b"png")
        (self.vault / "mail" / "2026" / f"{SENTINEL_MAIL}.md").write_text(
            "# lease thread\n"
        )
        (self.vault / f"{SENTINEL_LINKED}.md").write_text(
            f'---\ntype: "[[note]]"\n---\n# {SENTINEL_LINKED}\n'
        )
        (self.vault / f"{SENTINEL_ANCESTOR}.md").write_text(
            f'---\ntype: "[[area]]"\n---\n# {SENTINEL_ANCESTOR}\n'
        )
        self._write_config(WRITER)
        self._apply_env()
        self.write_note(tagged=False)
        if run_baseline:
            self.tick()  # first-enable baseline, no tags

    def _write_config(
        self,
        writer: str,
        machines: Sequence[str] = (),
        hosts: Mapping[str, Sequence[str]] | None = None,
        manual: Sequence[str] = (),
    ) -> None:
        text = f"agents:\n  writer: {writer}\n"
        if self.run_log:
            text += "  run_log: true\n"
        if machines:
            text += "  machines:\n"
        for name, color, key in zip(
            machines, ("blue", "green"), ("t", "p"), strict=False
        ):
            text += (
                f"    - name: {name}\n      label: {name.title()}\n"
                f"      color: {color}\n"
            )
            if key in name:
                text += f"      key: {key}\n"
            if hosts and name in hosts:
                text += f"      hosts: [{', '.join(hosts[name])}]\n"
            if name in manual:
                text += "      capacity_pacing: false\n"
        (self.root / "bob-config.yml").write_text(text + self.bob_config)

    def _apply_env(self) -> None:
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.home),
            "SASE_HOME": str(self.sase_home),
            "SASE_PYTEST_SANDBOX_DIR": str(self.sandbox),
            "BOB_DIR": str(self.vault),
            "BOB_NOW": self.clock.bob_now,
            "TZ": "UTC",
            "NO_COLOR": "1",
            "HOSTNAME": self.host,
            "BOB_CONFIG_FILE": str(self.root / "bob-config.yml"),
            "BOB_VAULT_SYNC_LOCK_FILE": str(self.root / "vault.lock"),
            "BOB_VAULT_SYNC_STATE_FILE": str(self.root / "sync.json"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "LANG": "C.UTF-8",
        }
        env.update(self._faults)
        self.env = env
        for key, value in env.items():
            self.monkeypatch.setenv(key, value)
        for key in SDD_ENV:
            self.monkeypatch.delenv(key, raising=False)

    def set_host(self, host: str) -> None:
        self.host = host
        self.env["HOSTNAME"] = host
        self.monkeypatch.setenv("HOSTNAME", host)

    def set_writer(self, writer: str) -> None:
        self._write_config(writer)

    def set_machines(
        self,
        *machines: str,
        hosts: Mapping[str, Sequence[str]] | None = None,
        manual: Sequence[str] = (),
    ) -> None:
        """Let each of ``machines`` dispatch its own tasks; the first is default.

        ``hosts`` has the hostnames that a machine goes by besides its name. Bob picks
        none of those in ``manual``.
        """
        self._write_config(machines[0], machines, hosts, manual)

    def set_fault(self, name: str, value: str | None) -> None:
        if value is None:
            self._faults.pop(name, None)
            self.monkeypatch.delenv(name, raising=False)
        else:
            self._faults[name] = value
            self.monkeypatch.setenv(name, value)
        self._apply_env()

    def sync(self) -> None:
        """A whole vault sync began just now, as ``bob vault-sync`` records it."""
        at = iso(self.clock.now)
        state = {
            "last_attempt_at": at,
            "last_success_at": at,
            "local_sha": None,
            "remote_sha": None,
            "files_committed": 0,
            "push_retries": 0,
            "duration_ms": 1,
            "conflicts": [],
            "interrupted_merge_recovered": False,
            "last_error": None,
        }
        Path(self.env["BOB_VAULT_SYNC_STATE_FILE"]).write_text(json.dumps(state))

    def advance(self, seconds: int) -> None:
        self.clock.advance(seconds)
        self._apply_env()

    # ------------------------------------------------------------------ #
    # Vault markdown
    # ------------------------------------------------------------------ #

    def write_note(
        self,
        *,
        tagged: bool,
        extra: str = "",
        title: str = "Water the ferns",
        block: str | None = BLOCK,
        twins: int = 0,
    ) -> None:
        tasks: list[str] = []
        if twins:
            for _ in range(twins):
                tasks.append(f"- [ ] #task {title} #agent")
        elif tagged:
            block_bit = f" ^{block}" if block else ""
            tasks.append(
                f"- [ ] #task {title} [[{SENTINEL_LINKED}|secret]] #agent{block_bit}\n"
                f"  - {SENTINEL_NOTE} see {VETTED_URL}\n"
                "  - [x] Check pot sizes\n"
                "  - [ ] #task Inspect seedlings ^seedlings\n"
                f"    - {SENTINEL_CHILD}\n"
                f"  - [ ] Attach the signed copy [[mail/2026/{SENTINEL_MAIL}]] "
                f"{SNAPSHOT_MARKER} today\n"
                f"  - ![[img/{SENTINEL_IMAGE}]]"
            )
        else:
            tasks.append(f"- [ ] #task {title}")
        tasks.append(f"- [ ] #task {SENTINEL_SIBLING}")
        if extra:
            tasks.append(extra.rstrip("\n"))
        body = (
            "---\n"
            'type: "[[project]]"\n'
            f'parent: "[[{SENTINEL_ANCESTOR}]]"\n'
            f"sase_project: {PROJECT_NAME}\n"
            "---\n"
            f"\n# {PROJECT_NAME}\n\n"
            "## Tasks\n\n" + "\n".join(tasks) + "\n"
        )
        (self.vault / NOTE).write_text(body)

    def read_note(self) -> str:
        return (self.vault / NOTE).read_text()

    def note_bytes(self) -> bytes:
        return (self.vault / NOTE).read_bytes()

    def replace_note(self, text: str) -> None:
        (self.vault / NOTE).write_text(text)

    def write_tasks(self, *tasks: str) -> None:
        body = (
            "---\n"
            'type: "[[project]]"\n'
            f'parent: "[[{SENTINEL_ANCESTOR}]]"\n'
            f"sase_project: {PROJECT_NAME}\n"
            "---\n"
            f"\n# {PROJECT_NAME}\n\n"
            "## Tasks\n\n" + "\n".join(tasks) + "\n"
        )
        (self.vault / NOTE).write_text(body)

    def task_lines(self) -> list[str]:
        return [
            line for line in self.read_note().splitlines() if line.startswith("- [")
        ]

    def add_warning_row(self, locator: str | None = None) -> None:
        """Insert a managed warning child under the tagged task (intent-stable)."""
        del locator  # the fixture vault has one dispatchable task
        lines = self.read_note().splitlines()
        out: list[str] = []
        inserted = False
        for line in lines:
            out.append(line)
            if (not inserted) and "#agent" in line and line.startswith("- ["):
                out.append("  - ⚠️ AGENT: race warning · ignore")
                inserted = True
        if not inserted:
            raise AssertionError("no tagged task to hang a warning row on")
        self.replace_note("\n".join(out) + "\n")

    def restore_tagged_with_anchor(self, *, title: str = "Water the ferns") -> None:
        """Pre-claim tagged block: anchor present, link gone."""
        self.write_note(tagged=True, title=title, block=BLOCK)

    def restore_idless(self, *, title: str = "Water the ferns") -> None:
        """Original id-less tagged block over a vanished anchor."""
        self.write_note(tagged=True, title=title, block=None)

    def close_tagged_task(self) -> None:
        text = self.read_note()
        closed = text.replace("- [/]", "- [x]", 1)
        if closed == text:
            closed = text.replace("- [ ]", "- [x]", 1)
        self.replace_note(closed)

    def move_task(self, machine: str) -> None:
        """Give the claimed task to ``machine``, the way a ``sase`` block does."""
        lines = self.read_note().splitlines(keepends=True)
        at = lines.index(self.tagged_line() + "\n")
        lines[at + 1 : at + 1] = [f"  ```sase @{machine}\n", "  ```\n"]
        self.replace_note("".join(lines))

    def edit_title(self, old: str, new: str) -> None:
        text = self.read_note()
        if old not in text:
            raise AssertionError(f"{old!r} not in the fixture note")
        self.replace_note(text.replace(old, new, 1))

    # ------------------------------------------------------------------ #
    # Tick / gate
    # ------------------------------------------------------------------ #

    def config(self) -> BobSaseConfig:
        return parse_config(
            {
                "bob_bin": str(self.bob_bin),
                "allow_public": self.allow_public,
                "private_sources": list(self.private_sources),
                "dispatch": dict(self.dispatch),
                "enforcement": {"enabled": self.host_completion is not None},
                "modes": dict(self.modes),
                "live_updates": {"enabled": self.live_updates},
            },
            source="e2e",
        )

    def bob(self) -> RecordingBob:
        return RecordingBob(str(self.bob_bin), env=self.env, log=self.bob_calls)

    def tick(self) -> TickResult:
        result = run_tick(
            self.config(),
            env=self.env,
            clock=self.clock,
            bob=self.bob(),
            directory=self.directory,
            beads=self.beads,
            gates=self.gates,
            launcher=self.launcher,
            agents=self.agents,
            notifier=self.notifier,
            host_completion=self.host_completion,
            image_uploader=self.image_uploader,
            cancels=self.cancels,
        )
        self.ticks.append(result)
        return result

    def observe_and_settle(self) -> TickResult:
        """Introduce the tag, observe, wait the settle window, then dispatch."""
        self.write_note(tagged=True)
        first = self.tick()
        assert first.counts.get("claimed", 0) == 0
        self.advance(SETTLE)
        return self.tick()

    def answer_launch(self, gate_id: str | None = None) -> GateOutcome:
        if gate_id is None:
            pending = self.gates.pending()
            assert pending, "no pending launch gate"
            gate_id = pending[0]
        if self.gates.states.get(gate_id) == "pending":
            self.gates.answer(gate_id)
        outcome = answer_gate(
            LAUNCH,
            gate_id,
            env=self.env,
            config=self.config(),
            bob=self.bob(),
            directory=self.directory,
            beads=self.beads,
            gates=self.gates,
            launcher=self.launcher,
            clock=self.clock,
            wait_seconds=0.0,
        )
        self.gate_results.append(outcome)
        return outcome

    def start_worker(self, bead_id: str, *, done: bool = False) -> Path:
        """Simulate a worker start; never called from ``FakeLauncher.submit``."""
        arts = self.tmp / "runs" / bead_id
        arts.mkdir(parents=True, exist_ok=True)
        meta = {
            "hostname": self.env["HOSTNAME"],
            "started_at": iso(self.clock.now),
            "model": "opus",
        }
        (arts / "agent_meta.json").write_text(json.dumps(meta), encoding="utf-8")
        if done:
            write_done(
                arts,
                outcome="completed",
                response=(
                    "done.\n\n"
                    f"```{FENCE_INFO}\n"
                    "outcome: done\n"
                    "summary: Watered\n"
                    "verify: look\n"
                    "evidence:\n"
                    "  - abc1234\n"
                    "```\n"
                ),
            )
        self.beads.set_status(bead_id, "in_progress")
        self.agents.started.append(bead_id)
        self.agents.seed(
            bead_id,
            artifacts_dir=arts,
            is_live=not done,
            is_done=done,
            outcome="completed" if done else None,
        )
        return arts

    def drop_and_log(
        self, bead_id: str, *flags: str, fault: str | None = None
    ) -> dict[str, Any]:
        """Bryan presses ``d``: the real ``bob agents drop --log``.

        Nothing in :attr:`env` says that an agent is asking. ``fault`` names a debug
        fault point where bob stops, and the reply is then its error.
        """
        env = self.env | ({fault: "1"} if fault else {})
        argv = [str(self.bob_bin), "agents", "drop", "-a", bead_id, "--log", *flags]
        proc = subprocess.run(
            [*argv, "--format", "json"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        reply: dict[str, Any] = json.loads(proc.stdout or proc.stderr)
        assert reply["ok"] is (fault is None), reply
        if fault:
            assert reply["error"]["code"] == "fault_injected", reply
        return reply

    # ------------------------------------------------------------------ #
    # Crashes
    # ------------------------------------------------------------------ #

    def crash_before_draft_record(self) -> None:
        self._once(
            Ledger.transition,
            "transition",
            lambda _s, *_a, **kw: kw.get("to") is S.DRAFTED,
        )

    def crash_before_claimed(self) -> None:
        self._once(
            Ledger.transition,
            "transition",
            lambda _s, *_a, **kw: kw.get("to") is S.CLAIMED,
        )

    def crash_before_launch_ack(self) -> None:
        self._once(
            Ledger.annotate,
            "annotate",
            lambda _s, *_a, **kw: "launch_proc_id" in kw,
        )

    def crash_after_launch_ack(self) -> None:
        self._once(
            Ledger.annotate,
            "annotate",
            lambda _s, *_a, **kw: "launch_proc_id" in kw,
            after=True,
        )

    def race_claim_with_warning(self) -> None:
        real = BobClient.claim
        fired = {"done": False}

        def wrapper(client: BobClient, **kwargs: Any) -> Any:
            if not fired["done"]:
                fired["done"] = True
                self.add_warning_row(kwargs.get("task"))
            return real(client, **kwargs)

        self.monkeypatch.setattr(BobClient, "claim", wrapper)

    def race_anchor_with_edit(self, old: str, new: str) -> None:
        """Change the anchored line after observation, before bob writes."""
        real = BobClient.anchor
        fired = {"done": False}

        def wrapper(client: BobClient, **kwargs: Any) -> Any:
            if not fired["done"]:
                fired["done"] = True
                self.edit_title(old, new)
            return real(client, **kwargs)

        self.monkeypatch.setattr(BobClient, "anchor", wrapper)

    def _once(
        self,
        target: Callable[..., Any],
        name: str,
        pred: Callable[..., bool],
        *,
        after: bool = False,
    ) -> None:
        real = target
        fired = {"done": False}

        def wrapper(this: Any, *args: Any, **kwargs: Any) -> Any:
            hit = (not fired["done"]) and pred(this, *args, **kwargs)
            if hit and not after:
                fired["done"] = True
                raise CrashInjected(name)
            result = real(this, *args, **kwargs)
            if hit and after:
                fired["done"] = True
                raise CrashInjected(name)
            return result

        self.monkeypatch.setattr(Ledger, name, wrapper)

    # ------------------------------------------------------------------ #
    # Ledger / bob reads
    # ------------------------------------------------------------------ #

    def peek(self) -> Ledger:
        return Ledger.connect(
            ledger_path(self.env), clock=self.clock, synchronous="OFF"
        )

    def requests(self, *states: LedgerState) -> tuple[Request, ...]:
        ledger = self.peek()
        try:
            return ledger.requests(*states) if states else ledger.requests()
        finally:
            ledger.close()

    def request(self) -> Request:
        found = self.requests()
        assert len(found) == 1, [r.request_id for r in found]
        return found[0]

    def dump_ledger(self) -> dict[str, list[dict[str, object]]]:
        conn = sqlite3.connect(ledger_path(self.env))
        conn.row_factory = sqlite3.Row
        try:
            names = [
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                )
            ]
            out: dict[str, list[dict[str, object]]] = {}
            for name in names:
                rows = conn.execute(f"SELECT * FROM {name}").fetchall()
                out[name] = [dict(row) for row in rows]
            meta = conn.execute("PRAGMA user_version").fetchone()
            out.setdefault("meta", [])
            out["meta"].append({"user_version": None if meta is None else meta[0]})
            return out
        finally:
            conn.close()

    def bob_payload(self, verb: str, *, writes: bool | None = None) -> dict[str, Any]:
        for entry in reversed(self.bob_calls):
            argv = entry["argv"]
            if "agents" in argv and verb in argv:
                if writes is True and entry["returncode"] == 0:
                    payload = entry["payload"]
                    if isinstance(payload, dict):
                        return payload
                if writes is not True:
                    payload = entry["payload"]
                    if isinstance(payload, dict):
                        return payload
        raise AssertionError(f"no bob agents {verb} payload recorded")

    def fault_fired(self) -> bool:
        for entry in self.bob_calls:
            payload = entry.get("payload")
            if not isinstance(payload, dict):
                continue
            error = payload.get("error")
            if isinstance(error, dict) and error.get("code") == "fault_injected":
                return True
        return False

    def agent_notes(self) -> list[Path]:
        folder = self.vault / "agents"
        if not folder.is_dir():
            return []
        return sorted(folder.rglob("*.md"))

    def agent_note_text(self, bead_id: str) -> str:
        matches = [path for path in self.agent_notes() if path.stem == bead_id]
        assert matches, f"no agent note for {bead_id}"
        return matches[0].read_text()

    def orphan_notes(self) -> list[Path]:
        return self.agent_notes()

    # ------------------------------------------------------------------ #
    # Assertions
    # ------------------------------------------------------------------ #

    def assert_quiet(self, result: TickResult) -> None:
        assert result.errors == ()
        assert result.counts.get("held", 0) == 0
        assert result.counts.get("tripped", 0) == 0
        assert result.counts.get("deferred", 0) == 0
        assert result.reason != "stage_failed"

    def assert_joined(self, request: Request, *, worker: bool = False) -> None:
        assert request.residence == NOTE
        assert request.block_id
        assert request.generation == 1
        assert request.digest12 == request_digest(request.request_id)
        assert request.external_ref == f"{EXTERNAL_REF_PREFIX}{request.digest12}"
        assert request.destination.key == PROJECT_KEY
        assert request.destination.name == PROJECT_NAME
        assert request.bead_id
        bead = self.beads.bead(PROJECT_KEY, request.bead_id)
        assert bead is not None
        assert bead.external_ref == request.external_ref
        assert bead.fields["request_digest"] == request.digest12
        assert bead.fields["generation"] == str(request.generation)
        assert len(self.beads.issues(PROJECT_KEY)) == 1
        note = self.read_note()
        match = LINK_RE.search(note)
        assert match is not None, note
        assert match.group("bead") == request.bead_id
        assert match.group("label") == request.bead_id
        path = self.vault / "agents" / match.group("year") / f"{request.bead_id}.md"
        assert path.is_file(), path
        assert PICKUP_RE.search(note)
        assert note.count("picked up") == 1
        assert SENTINEL_SIBLING in note
        if request.gate_request_id:
            assert self.gates.state(request.gate_request_id) != "missing"
            shown = " ".join(self.gates.presentation(request.gate_request_id))
            assert PROJECT_NAME in shown
        if worker:
            assert request.bead_id in self.launcher.beads()
            assert request.bead_id in self.agents.started

    def assert_control_untouched(self, before: str | None = None) -> None:
        note = self.read_note()
        sibling = [line for line in note.splitlines() if SENTINEL_SIBLING in line]
        assert sibling, note
        assert sibling[0].startswith("- [ ]")
        if before is not None:
            before_line = [
                line for line in before.splitlines() if SENTINEL_SIBLING in line
            ]
            assert before_line == sibling

    def tagged_line(self) -> str:
        for line in self.read_note().splitlines():
            if line.startswith("- [") and (
                "#agent" in line or "🤖" in line or f"^{BLOCK}" in line
            ):
                return line
        raise AssertionError(f"no tagged task in\n{self.read_note()}")

    def assert_claimed_markdown(self, request: Request) -> None:
        """Plugins-off claim: ``[/]``, consumed tag, persistent id, one link."""
        note = self.read_note()
        line = self.tagged_line()
        assert line.startswith("- [/]"), line
        assert "Water the ferns" in line
        assert "#agent" not in line
        assert f"^{request.block_id}" in line
        matches = list(LINK_RE.finditer(note))
        assert len(matches) == 1, note
        match = matches[0]
        assert match.group("bead") == request.bead_id
        assert match.group("label") == request.bead_id
        year = str(self.clock.now.year)
        assert match.group("year") == year
        path = self.vault / "agents" / year / f"{request.bead_id}.md"
        assert path.is_file(), path
        stamps = PICKUP_RE.findall(note)
        assert len(stamps) == 1, note
        assert note.count("picked up") == 1

    def render_worker_read(self, draft: BeadDraft) -> str:
        """``sase bead read`` of the captured draft on an isolated store."""
        import tempfile

        home = self.tmp / "read-home"
        home.mkdir(exist_ok=True)
        env = dict(os.environ)
        for key in SDD_ENV:
            env.pop(key, None)
        env["HOME"] = str(home)
        env["XDG_CONFIG_HOME"] = str(home / ".config")
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["SASE_HOME"] = str(self.tmp / "read-sase")
        env["SASE_PYTEST_SANDBOX_DIR"] = str(self.sandbox)
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"] = "sase-bob e2e"
            env[f"GIT_{role}_EMAIL"] = "e2e@example.invalid"
        repo = Path(tempfile.mkdtemp(prefix="e2e-bead-", dir=self.sandbox))
        for argv in (
            ["git", "init", "-q"],
            ["git", "commit", "-q", "--allow-empty", "-m", "init"],
            [str(SASE_BIN), "bead", "init"],
        ):
            proc = subprocess.run(
                argv,
                cwd=repo,
                capture_output=True,
                text=True,
                env=env,
                check=False,
                timeout=120,
            )
            assert proc.returncode == 0, proc.stderr
        made = draft_in_store(repo, draft.external_ref, draft)
        assert made.created is not None
        proc = subprocess.run(
            [str(SASE_BIN), "bead", "read", made.created.id, "-r", "e2e worker prompt"],
            cwd=repo,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    def output_blobs(self, *extra: object) -> list[tuple[str, object]]:
        """Named SASE output surfaces for the privacy scanner."""
        blobs: list[tuple[str, object]] = []
        payloads = getattr(self.beads, "payloads", None)
        if isinstance(payloads, list):
            for i, payload in enumerate(payloads):
                draft = (
                    payload[2]
                    if isinstance(payload, tuple) and len(payload) > 2
                    else payload
                )
                if draft is None:
                    continue
                blobs.append((f"bead.payload[{i}].title", getattr(draft, "title", "")))
                blobs.append(
                    (
                        f"bead.payload[{i}].description",
                        getattr(draft, "description", ""),
                    )
                )
                blobs.append(
                    (f"bead.payload[{i}].fields", getattr(draft, "fields", {}))
                )
                blobs.append(
                    (
                        f"bead.payload[{i}].initial_note",
                        getattr(draft, "initial_note", ""),
                    )
                )
                blobs.append(
                    (
                        f"bead.payload[{i}].attachments",
                        getattr(draft, "attachments", ()),
                    )
                )
        if hasattr(self.beads, "all"):
            for bead in self.beads.all():
                blobs.extend(self._bead_blobs(bead))
        gate_payloads = getattr(self.gates, "payloads", None)
        if isinstance(gate_payloads, list):
            for i, spec in enumerate(gate_payloads):
                blobs.append((f"gate.spec[{i}]", spec))
        for path in self.agent_notes():
            blobs.append((f"note:{path.name}", path.read_text()))
        blobs.append(("ledger", self.dump_ledger()))
        journal = journal_path(self.env)
        if journal.is_file():
            blobs.append(("journal", journal.read_text()))
        blobs.append(("ticks", [tick.to_json() for tick in self.ticks]))
        blobs.append(("gates", [g.to_json() for g in self.gate_results]))
        blobs.append(("notify", getattr(self.notifier, "posts", [])))
        blobs.append(("launcher", getattr(self.launcher, "submits", [])))
        logs = self.root / "logs"
        if logs.is_dir():
            for path in sorted(logs.rglob("*")):
                if path.is_file():
                    blobs.append((f"log:{path.name}", path.read_text(errors="replace")))
        for i, entry in enumerate(self.bob_calls):
            if skip_bob_argv(entry.get("argv")):
                # Vault requests readback is a vault input, but its stderr
                # is still a SASE output surface and must be scanned.
                blobs.append((f"bob[{i}].stderr", str(entry.get("stderr") or "")))
                continue
            payload = entry.get("payload")
            if isinstance(payload, dict):
                blobs.append((f"bob[{i}].payload", payload))
            else:
                blobs.append((f"bob[{i}].stdout", str(entry.get("stdout") or "")))
            blobs.append((f"bob[{i}].stderr", str(entry.get("stderr") or "")))
        for i, item in enumerate(extra):
            surface = (
                f"worker_read[{i}]"
                if isinstance(item, str) and _looks_like_worker_read(item)
                else f"extra[{i}]"
            )
            blobs.append((surface, item))
        return blobs

    def _bead_blobs(self, bead: object) -> list[tuple[str, object]]:
        bead_id = str(getattr(bead, "id", "unknown"))
        blobs: list[tuple[str, object]] = [
            (f"bead.{bead_id}.title", getattr(bead, "title", "")),
            (f"bead.{bead_id}.description", getattr(bead, "description", "")),
            (f"bead.{bead_id}.initial_note", getattr(bead, "initial_note", "")),
            (f"bead.{bead_id}.attachments", getattr(bead, "attachments", ())),
            (f"bead.{bead_id}.fields", getattr(bead, "fields", {})),
            (f"bead.{bead_id}.status", getattr(bead, "status", "")),
            (f"bead.{bead_id}.external_ref", getattr(bead, "external_ref", "")),
        ]
        returned = getattr(bead, "return_record", None)
        if returned is not None:
            blobs.append((f"bead.{bead_id}.return", returned))
        return blobs

    def scan_outputs(self, *extra: object) -> None:
        """Fail if a privacy sentinel appears on a SASE output surface."""
        assert_clean(scan_blobs(self.output_blobs(*extra)))

    def assert_sentinels_in_vault(self) -> None:
        text = "\n".join(
            path.read_text()
            for path in (
                self.vault / NOTE,
                self.vault / f"{SENTINEL_LINKED}.md",
                self.vault / f"{SENTINEL_ANCESTOR}.md",
            )
        )
        missing = [item for item in SENTINELS if item not in text]
        assert missing == [], missing
        payload = self.bob().requests()
        raw = _blob(payload)
        present = self.read_note() + raw
        missing = [item for item in SENTINELS if item not in present]
        assert missing == [], missing

    def worker_draft(self) -> BeadDraft:
        drafts = [item[2] for item in self.beads.payloads if item[2] is not None]
        assert drafts, "no bead draft payload captured"
        return drafts[0]


def _looks_like_worker_read(text: str) -> bool:
    """CLI bead-read may wrap vault instructions; match the compact form."""
    compact = " ".join(text.split())
    return (
        " ".join(VAULT_INSTRUCTIONS.split()) in compact
        or "This task lives in Bryan's Bob vault" in compact
        or "Requirements:" in compact
    )


def _blob(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "__dict__") and not isinstance(value, dict):
        try:
            return json.dumps(vars(value), default=str, ensure_ascii=False)
        except TypeError:
            return str(value)
    try:
        return json.dumps(value, default=str, ensure_ascii=False)
    except TypeError:
        return str(value)
