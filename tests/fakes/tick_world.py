"""Whole ticks over one vault, bead store, and set of agents.

Tests of what the stages do to each other run them all here, a minute apart, on one
ledger file that belongs to the test.
"""

from __future__ import annotations

import json
import os
import pwd
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bob_sase.cancel import TASK_CANCELED
from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.launch_gate import GateOutcome, answer_gate
from bob_sase.ledger import Ledger, LedgerState, Request, ledger_path
from bob_sase.sase_api import FakeAdmission, FakeResearchClan, FakeTaskSwarms
from bob_sase.sase_client import SaseProject
from bob_sase.store import MemoryUploader
from bob_sase.tick import Stage, TickResult, default_stages, run_tick
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads, StoredBead
from fakes.fake_cancels import FakeBeadCancels
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_host_completion import FakeHostCompletion
from fakes.fake_vault import FakeVault, Task, tagged
from fakes.sase_data import PROJECTS, write_done

S = LedgerState
NOON = datetime(2026, 12, 24, 17, 0, tzinfo=UTC)
BOB_CLI = "gh_bobs-org__bob-cli"
BEAD = "bob-cli-1"
GATE = f"bob-launch-{BEAD}"
RETURN = (
    "Done.\n\n```bob-return\noutcome: done\nsummary: Watered\nverify: Look\n"
    "evidence: [abc1234]\n```\n"
)


@dataclass
class Directory:
    #: What every bead store is.
    audience: str = "private"

    def projects(self) -> list[SaseProject]:
        return [SaseProject.from_json(row, "p") for row in PROJECTS]

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return StoreVisibility("o/r", self.audience, "gh")


def _refuse_real_ledger() -> None:
    """Raise where a tick would write to the ledger that this machine works with.

    Only the sandbox of ``tests/conftest.py`` moves ``SASE_HOME`` away from it, and a
    test in any other folder runs without that.
    """
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    path = ledger_path()
    if path.resolve().is_relative_to((home / ".sase").resolve()):
        raise RuntimeError(
            f"{path} is the real dispatch ledger. Put this test inside tests/, whose "
            "conftest.py gives each test a ledger of its own."
        )


class World:
    """One vault, bead store, and set of agents. Every tick opens the ledger on disk."""

    #: Whether an idle tick may rest (:mod:`bob_sase.rest`). Its look reads files, and
    #: this vault has none: a world that sets this has to write them (``test_rest``).
    may_rest = False

    def __init__(self, tmp_path: Path) -> None:
        _refuse_real_ledger()
        self.tmp_path = tmp_path
        self.now = NOON
        self.vault = FakeVault()
        self.directory = Directory()
        self.uploads = MemoryUploader()
        self.beads = FakeBeads()
        self.gates = FakeGates()
        self.launcher = FakeLauncher()
        self.agents = FakeAgents()
        self.notifier = FakeNotifier()
        self.host_completion = FakeHostCompletion()
        self.research_clan = FakeResearchClan()
        self.task_swarms = FakeTaskSwarms()
        self.admission = FakeAdmission()
        self.sase = FakeBeadCancels(self.beads)
        self.block: dict[str, Any] = {
            "dispatch": {"enabled": True, "settle_seconds": 0}
        }

    @property
    def config(self) -> BobSaseConfig:
        return parse_config(self.block, source="test")

    def clock(self) -> datetime:
        return self.now

    def tick(
        self,
        *,
        synced: bool = True,
        clean: bool = True,
        canceled_before: Stage | None = None,
        stages: Sequence[Stage] | None = None,
    ) -> TickResult:
        """A minute passes, in which the vault syncs unless told otherwise.

        With ``canceled_before``, the task turns ``[-]`` right before that stage.
        """
        rests = self.may_rest and stages is None and canceled_before is None
        stages = list(default_stages() if stages is None else stages)
        if canceled_before is not None:

            def cancel(_ctx: Any) -> dict[str, int]:
                self.cancel_task()
                return {}

            stages.insert(stages.index(canceled_before), Stage("-", cancel, False))
        self.now += timedelta(seconds=60)
        if synced:
            self.vault.synced_at = self.now - timedelta(seconds=10)
        result = run_tick(
            self.config,
            bob=self.vault,
            directory=self.directory,
            beads=self.beads,
            gates=self.gates,
            launcher=self.launcher,
            agents=self.agents,
            notifier=self.notifier,
            host_completion=self.host_completion,
            research_clan=self.research_clan,
            task_swarms=self.task_swarms,
            admission=self.admission,
            image_uploader=self.uploads,
            cancels=self.sase,
            clock=self.clock,
            stages=None if rests else stages,
        )
        assert not clean or result.errors == ()
        return result

    def ledger(self) -> Ledger:
        return Ledger.connect(ledger_path(), clock=self.clock)

    @property
    def requests(self) -> list[Request]:
        ledger = self.ledger()
        try:
            return sorted(ledger.requests(), key=lambda row: row.generation)
        finally:
            ledger.close()

    @property
    def request(self) -> Request:
        (request,) = self.requests
        return request

    @property
    def task(self) -> Task:
        return self.vault.task("bob.md")

    @property
    def bead(self) -> StoredBead:
        return self.beads.get(BEAD)

    @property
    def note(self) -> tuple[str, str]:
        return self.vault.note(BEAD)

    def cancel_task(self) -> None:
        self.task.lane = "cancelled"

    def reopen_task(self) -> None:
        self.task.lane = "ready"

    def gated(self, **changes: Any) -> Request:
        """A tagged task that has its bead, its note, and its launch gate."""
        self.tick()
        self.vault.add("bob.md", tagged("Water the plants", **changes))
        self.tick()
        self.tick()
        request = self.request
        assert request.state is S.GATED and request.bead_id == BEAD
        return request

    def answer(self, option: str = "launch") -> GateOutcome:
        if self.gates.state(GATE) == "pending":
            self.gates.answer(GATE)
        return answer_gate(
            option,
            GATE,
            config=self.config,
            bob=self.vault,
            directory=self.directory,
            beads=self.beads,
            gates=self.gates,
            launcher=self.launcher,
            cancels=self.sase,
            clock=self.clock,
        )

    def running(self, **changes: Any) -> Request:
        """The same, with its agent at work."""
        self.gated(**changes)
        assert self.answer() == GateOutcome("ok", "launched 1")
        self.run_agent()
        self.tick()
        assert self.request.state is S.LAUNCHED and self.note == ("running", "")
        return self.request

    @property
    def artifacts(self) -> Path:
        return self.tmp_path / "run"

    def run_agent(self) -> None:
        self.artifacts.mkdir(exist_ok=True)
        meta = {"hostname": "athena", "started_at": NOON.isoformat(), "model": "opus"}
        (self.artifacts / "agent_meta.json").write_text(json.dumps(meta))
        self.beads.set_status(BEAD, "in_progress", assignee=BEAD)
        self.agents.seed(BEAD, is_live=True, artifacts_dir=self.artifacts)
        self.sase.rounds[BEAD] = 1
        self.sase.on_stopped = lambda _bead: self.kill_agent()

    def kill_agent(self) -> None:
        """The run ends without a return, which reads as a failure anywhere else."""
        write_done(self.artifacts, outcome="failed", error="killed")
        self.agents.seed(
            BEAD, is_done=True, outcome="FAILED", artifacts_dir=self.artifacts
        )

    def finish_agent(self) -> None:
        write_done(self.artifacts, response=RETURN, commits=1)
        self.agents.seed(
            BEAD, is_done=True, outcome="DONE", artifacts_dir=self.artifacts
        )

    def assert_dropped(self, reason: str = TASK_CANCELED) -> None:
        request = self.request
        assert (request.state, request.reason) == (S.DROPPED, reason)
        assert request.bead_settled == "closed"
        assert self.note == ("dropped", reason)
        assert (self.bead.status, self.bead.resolution) == ("closed", "canceled")
        assert self.failures() == []

    def failures(self) -> list[tuple[str, ...]]:
        """Every write that made a card read Failed, and every notification of one."""
        writes = [call for call in self.vault.calls if call[0] == "update"]
        return [call for call in writes if call[3] == "failed"] + [
            (str(post["title"]),) for post in self.notifier.posts
        ]
