"""A waiting task that says ``sase @auto`` gets its machine, with a real ``bob``."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bob_sase.bob_client import parse_agents_verbs
from bob_sase.ledger.rows import PICKS
from e2e.harness import NOTE, OTHER_HOST, SETTLE, WRITER
from e2e.test_agent_waits import AFTER_MIX, CONFIG, MIX, SHIP, Beds
from fakes.fake_host_completion import FakeHostCompletion

pytestmark = pytest.mark.e2e

AUTO = ("  ```sase @auto", "  ```")
LAPTOP = "laptop"
EXCLUDED = "⚠️ AGENT: every machine has capacity_pacing off, so bob can pick none · "


def _start(suite: Beds) -> None:
    suite.bob_config = CONFIG
    suite.setup()
    suite.host_completion = FakeHostCompletion()
    if "place" not in parse_agents_verbs(suite.bob().agents_help() or ""):
        pytest.skip("this debug bob predates `bob agents place`")
    suite.set_machines(WRITER, OTHER_HOST)


@pytest.fixture
def beds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bob_e2e_bin: Path) -> Beds:
    suite = Beds(tmp_path, monkeypatch, bob_e2e_bin)
    _start(suite)
    return suite


def _places(beds: Beds) -> int:
    return sum(call["argv"][1:3] == ["agents", "place"] for call in beds.bob_calls)


def _mix_is_done(beds: Beds, *more: str, outcome: str = "done") -> None:
    """The first task has ended, and the second one waited for it on ``@auto``."""
    beds.write_tasks(MIX, SHIP, AFTER_MIX, *more, *AUTO)
    beds.settle()
    assert beds.wait("ship") == "waiting" and beds.runs("ship") == []
    beds.launch("mix")
    assert _places(beds) == 0
    beds.end("mix", outcome)


@pytest.mark.parametrize("more", [(), ("  - TODO: say which beds",)])
def test_a_landed_task_gives_the_next_one_a_machine_and_one_agent(
    beds: Beds, more: tuple[str, ...]
) -> None:
    _mix_is_done(beds, *more)
    beds.minute()
    # Nobody has looked at the first task, and that holds nothing.
    assert "- [x] #task Mix" not in beds.read_note()
    assert f"sase @{WRITER}" in beds.read_note() and "@auto" not in beds.read_note()
    beds.settle()
    assert len(beds.runs("ship")) == 1
    beds.launch("ship")
    beds.settle()
    assert beds.launcher.beads() == [beds.bead("mix"), beds.bead("ship")]
    assert _places(beds) == 1


def test_a_partial_result_picks_nothing_until_the_task_is_checked_off(
    beds: Beds,
) -> None:
    _mix_is_done(beds, outcome="partial")
    beds.settle()
    assert beds.wait("ship") == "needs_you"
    assert "sase @auto" in beds.read_note() and _places(beds) == 0
    beds.check_off("Mix the soil")
    beds.minute()
    assert f"sase @{WRITER}" in beds.read_note() and beds.runs("ship") == []
    beds.settle()
    assert len(beds.runs("ship")) == 1


def test_with_every_machine_excluded_the_row_says_so_until_one_is_not(
    beds: Beds,
) -> None:
    beds.set_machines(WRITER, OTHER_HOST, manual=(WRITER, OTHER_HOST))
    beds.write_tasks(SHIP, *AUTO)
    beds.settle()
    note = beds.read_note()
    assert note.count(EXCLUDED) == 1 and "sase @auto" in note
    for _ in range(3):
        counts = beds.minute()
        assert (counts["rows_written"], counts["rows_cleared"]) == (0, 0)
        assert beds.read_note() == note
    assert beds.requests() == ()

    beds.set_machines(WRITER, OTHER_HOST, manual=(WRITER,))
    beds.minute()
    assert f"sase @{OTHER_HOST}" in beds.read_note()
    # The machine it names clears the row when it takes the task.
    beds.use_machine(OTHER_HOST)
    beds.minute()  # its first reading never starts anything
    beds.replace(" #agent", "")
    beds.minute()
    beds.replace("Ship the beds", "Ship the beds #agent")
    beds.settle()
    assert len(beds.runs("ship")) == 1 and "⚠️" not in beds.read_note()


class Fleet(Beds):
    """Two servers and a laptop, each with a clone of the vault and a ledger.

    Only the laptop writes notes. The servers queue what they change.
    """

    def split(self) -> None:
        """Give every machine its clone, and let the laptop write the notes."""
        origin, first = self.root / "vault.git", self.vault
        self._git("init", "-q", "--bare", "-b", "master", str(origin))
        self._git("init", "-q", "-b", "master", str(first))
        rules = "*\n!*/\n!.gitignore\n!*.md\n!img/**\n"
        (first / ".gitignore").write_text(rules)
        self._identify(first)
        self._git("-C", str(first), "add", "-A", ".")
        self._git("-C", str(first), "commit", "-q", "-m", "notes")
        self._git("-C", str(first), "push", "-q", str(origin), "master")
        for host in (LAPTOP, WRITER, OTHER_HOST):
            clone = self.root / host / "vault"
            self._git("clone", "-q", str(origin), str(clone))
            self._identify(clone)
        self.bob_config = CONFIG + f"notes:\n  servers: [{WRITER}, {OTHER_HOST}]\n"
        self.set_machines(WRITER, OTHER_HOST, manual=(WRITER,))
        self.use_machine(LAPTOP)
        self._bob("vault-sync", "enroll")
        self.sync_all()
        for host in (OTHER_HOST, WRITER):
            self.use_machine(host)
            self.minute()  # the first reading never starts anything

    def _git(self, *args: str) -> None:
        subprocess.run(["git", *args], env=self.env, check=True, capture_output=True)

    def _identify(self, clone: Path) -> None:
        for key, value in (("name", "Bed Bot"), ("email", "beds@example.invalid")):
            self._git("-C", str(clone), "config", f"user.{key}", value)

    def _bob(self, *args: str) -> str:
        proc = subprocess.run(
            [str(self.bob_bin), *args], env=self.env, capture_output=True, text=True
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc.stdout

    def _apply_env(self) -> None:
        super()._apply_env()
        home = self.root / self.host
        if not home.is_dir():
            return
        own = {
            "BOB_DIR": str(self.vault),
            "BOB_VAULT_SYNC_LOCK_FILE": str(home / "sync.lock"),
            "BOB_VAULT_SYNC_STATE_FILE": str(home / "sync.json"),
            "BOB_VAULT_SYNC_NOTIFY": "0",
            "XDG_STATE_HOME": str(home / "state"),
            "XDG_CACHE_HOME": str(home / "cache"),
        }
        self.env |= own
        for key, value in own.items():
            self.monkeypatch.setenv(key, value)

    def use_machine(self, host: str) -> None:
        self.vault = self.root / host / "vault"
        super().use_machine(host)

    def sync_on(self, *hosts: str) -> None:
        back = self.host
        for host in hosts:
            self.use_machine(host)
            self._bob("vault-sync")
        self.use_machine(back)

    def sync_all(self) -> None:
        for _ in range(2):
            self.sync_on(LAPTOP, WRITER, OTHER_HOST)

    def note_queue(self) -> dict[str, Any]:
        status = json.loads(self._bob("vault-sync", "status", "--json"))
        found: dict[str, Any] = status["note_queue"]
        return found

    def open_conflicts(self) -> int:
        count: int = json.loads(self._bob("conflicts", "-f", "json"))["counts"]["open"]
        return count


def test_a_server_picks_and_the_other_one_starts_it_while_the_laptop_sleeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bob_e2e_bin: Path
) -> None:
    fleet = Fleet(tmp_path, monkeypatch, bob_e2e_bin)
    _start(fleet)
    fleet.split()
    fleet.use_machine(LAPTOP)
    fleet.write_tasks(MIX, SHIP, AFTER_MIX, *AUTO)
    written = fleet.read_note()
    fleet.sync_on(LAPTOP, WRITER, OTHER_HOST)

    # From here on the laptop is asleep.
    fleet.use_machine(WRITER)
    fleet.settle()
    assert fleet.wait("ship") == "waiting"
    fleet.launch("mix")
    fleet.end("mix")
    fleet.minute()
    assert _places(fleet) == 1 and fleet.read_note() == written
    picked = fleet.bob().request_for_task(f"{NOTE}#^ship").machine
    assert (picked.name, picked.owner, picked.owned) == (OTHER_HOST, OTHER_HOST, False)
    fleet.settle()
    assert fleet.runs("ship") == []

    fleet.sync_on(WRITER, OTHER_HOST)
    fleet.use_machine(OTHER_HOST)
    fleet.settle()
    fleet.launch("ship")
    ship = fleet.bead("ship")
    assert fleet.read_note() == written
    for host in (WRITER, OTHER_HOST):
        fleet.sync_on(OTHER_HOST, WRITER)
        fleet.use_machine(host)
        fleet.settle()
    assert fleet.launcher.beads().count(ship) == 1 and len(fleet.beads.all()) == 2
    assert _places(fleet) == 1

    fleet.sync_all()
    fleet.use_machine(LAPTOP)
    note = fleet.read_note()
    assert f"sase @{OTHER_HOST}" in note and "@auto" not in note
    assert f"- [/] #task Ship the beds [[agents/2026/{ship}|" in note
    for host in (LAPTOP, WRITER, OTHER_HOST):
        fleet.use_machine(host)
        assert fleet.read_note() == note
        assert (fleet.note_queue()["pending"], fleet.open_conflicts()) == (0, 0)


def test_a_server_whose_laptop_cannot_write_names_keeps_asking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bob_e2e_bin: Path
) -> None:
    """Without an enrolled machine nothing is picked, and nothing is written."""
    beds = Beds(tmp_path, monkeypatch, bob_e2e_bin)
    _start(beds)
    beds.bob_config = CONFIG + f"notes:\n  servers: [{WRITER}]\n"
    beds.set_machines(WRITER, OTHER_HOST)
    beds.write_tasks(SHIP, *AUTO)
    note = beds.read_note()
    for _ in range(3):
        beds.advance(SETTLE)
        beds.tick()
    assert beds.read_note() == note and beds.requests() == ()
    ledger = beds.peek()
    try:
        assert [obs.reason for obs in ledger.observations()] == [PICKS]
    finally:
        ledger.close()
