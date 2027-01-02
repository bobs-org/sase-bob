"""Schema 3 machine ownership: two hosts, one vault, drop-on-move, refusals."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bob_sase.block_reservation import line_moved_on
from bob_sase.config import parse_config
from bob_sase.draft import run_claim, run_draft
from bob_sase.errors import BobCommandError
from bob_sase.health import collect
from bob_sase.intake import run_intake
from bob_sase.ledger import Ledger, LedgerState, new_york_day, open_ledger
from bob_sase.models import is_moved_reason, machine_suffix, moved_reason, owner_of
from bob_sase.sase_api import FakeAdmission
from bob_sase.sase_block import decide_sase_block
from bob_sase.sase_client import SaseProject
from bob_sase.scan import ScanItem, classify
from bob_sase.tick import run_tick
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads
from fakes.fake_bob import FakeBob, v3_envelope
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_vault import FakeVault, Task, present_block, tagged
from fakes.sase_data import PROJECTS

S = LedgerState
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")
HOSTS = ("athena", "apollo")


class Directory:
    def __init__(self) -> None:
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return PRIVATE


def _config(*, live: bool = False, **dispatch: Any) -> Any:
    return parse_config(
        {
            "dispatch": {"enabled": True, "settle_seconds": 0, **dispatch},
            "live_updates": {"enabled": live},
        },
        source="test",
    )


def _pair(other: str = "apollo") -> tuple[FakeVault, FakeVault]:
    machines = ("athena", other)
    athena = FakeVault(host="athena", machines=machines)
    second = FakeVault(
        host=other,
        machines=machines,
        notes=athena.notes,
        chains=athena.chains,
        claims=athena.claims,
    )
    athena.synced_at = second.synced_at = NOON
    return athena, second


def test_owner_of_and_moved_reason_helpers() -> None:
    vault = FakeVault(host="athena", machines=HOSTS)
    vault.synced_at = NOON
    vault.add("bob.md", tagged("Mine"), tagged("Theirs", machine="apollo"))
    mine, theirs = vault.requests().requests
    assert owner_of(mine).owned is True
    assert owner_of(mine).name == "athena"
    assert owner_of(theirs).owned is False
    assert owner_of(theirs).owner == "apollo"
    reason = moved_reason(owner_of(theirs))
    assert reason == "moved to apollo · add #agent to run there"
    assert is_moved_reason(reason)
    assert machine_suffix(theirs) == " on apollo"
    empty = FakeVault()
    empty.add("x.md", tagged("Solo"))
    assert machine_suffix(empty.requests().requests[0]) == ""


def test_intake_skips_foreign_without_writes_or_budget(tmp_path: Path) -> None:
    athena, apollo = _pair()
    athena.add("bob.md", tagged("Athena job"), tagged("Apollo job", machine="apollo"))
    athena_ledger = Ledger.connect(tmp_path / "athena.sqlite", clock=lambda: NOON)
    apollo_ledger = Ledger.connect(tmp_path / "apollo.sqlite", clock=lambda: NOON)
    directory = Directory()
    config = _config()
    try:
        athena_first = run_intake(
            ledger=athena_ledger, bob=athena, directory=directory, config=config
        )
        apollo_first = run_intake(
            ledger=apollo_ledger, bob=apollo, directory=directory, config=config
        )
        assert athena_first.as_counts()["baselined"] == 1
        assert athena_first.as_counts()["foreign"] == 1
        assert athena_first.as_counts()["forgotten"] == 0
        assert apollo_first.as_counts()["baselined"] == 1
        assert apollo_first.as_counts()["foreign"] == 1
        assert apollo.writes() == []
        assert athena.writes() == []
        athena.add("bob.md", tagged("New athena"))
        run_intake(ledger=athena_ledger, bob=athena, directory=directory, config=config)
        second = run_intake(
            ledger=athena_ledger, bob=athena, directory=directory, config=config
        )
        assert second.as_counts()["reserved"] == 1
        assert second.as_counts()["foreign"] == 1
        day = new_york_day(NOON)
        assert athena_ledger.budget_used(day) == 1
        apollo_again = run_intake(
            ledger=apollo_ledger, bob=apollo, directory=directory, config=config
        )
        assert apollo_again.as_counts()["reserved"] == 0
        assert apollo_ledger.budget_used(day) == 0
        assert apollo.writes() == []
    finally:
        athena_ledger.close()
        apollo_ledger.close()


def test_the_mac_takes_only_its_own_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bob calls the machine ``mac``, whatever the hostname of the computer is."""
    monkeypatch.setenv("HOSTNAME", "Kellys-MacBook-Pro.local")
    athena, mac = _pair("mac")
    ledger = Ledger.connect(tmp_path / "mac.sqlite", clock=lambda: NOON)
    world: dict[str, Any] = {
        "ledger": ledger,
        "bob": mac,
        "directory": Directory(),
        "config": _config(),
    }
    try:
        run_intake(**world)
        mine, theirs = athena.add(
            "bob.md", tagged("Mac job", machine="mac"), tagged("Athena job")
        )
        run_intake(**world)
        counts = run_intake(**world).as_counts()
        assert (counts["reserved"], counts["foreign"]) == (1, 1)
        beads = FakeBeads()
        assert run_draft(**world, beads=beads)["drafted"] == 1
        assert run_claim(**world, beads=beads)["claimed"] == 1
        (request,) = ledger.requests()
        assert request.state is S.CLAIMED
        (claim,) = mac.claims.values()
        assert claim["dispatch_host"] == "mac"
        assert mine.links and not theirs.links
    finally:
        ledger.close()


def test_a_fence_with_only_a_machine_runs_there_and_blocks_nobody(
    tmp_path: Path,
) -> None:
    """``%sase:apollo`` with no recipe is plain ``#agent`` owned by apollo."""
    athena, apollo = _pair()
    athena_ledger = Ledger.connect(tmp_path / "athena.sqlite", clock=lambda: NOON)
    apollo_ledger = Ledger.connect(tmp_path / "apollo.sqlite", clock=lambda: NOON)
    directory = Directory()
    config = _config()

    def tick(ledger: Ledger, vault: FakeVault) -> dict[str, int]:
        return run_intake(
            ledger=ledger, bob=vault, directory=directory, config=config
        ).as_counts()

    try:
        tick(athena_ledger, athena)
        tick(apollo_ledger, apollo)
        athena.add(
            "bob.md",
            tagged("Apollo job", sase_block=present_block(""), machine="apollo"),
            tagged("Athena job"),
        )
        tick(athena_ledger, athena)
        tick(apollo_ledger, apollo)
        on_athena = tick(athena_ledger, athena)
        on_apollo = tick(apollo_ledger, apollo)
        # The recipe-free fence never stops the other host's own work.
        assert (on_athena["reserved"], on_athena["foreign"]) == (1, 1)
        assert (on_apollo["reserved"], on_apollo["foreign"]) == (1, 1)
        (request,) = apollo_ledger.requests()
        assert request.state is S.RESERVED
        assert request.mode == "direct"
        assert request.sase_block_digest is None
        drafted = run_draft(
            ledger=apollo_ledger,
            bob=apollo,
            directory=directory,
            config=config,
            beads=(beads := FakeBeads()),
        )
        assert drafted["drafted"] == 1
        (bead,) = next(iter(beads.stores.values()))
        assert "sase_block" not in bead.fields
    finally:
        athena_ledger.close()
        apollo_ledger.close()


def test_always_foreign_never_observed_is_no_op(tmp_path: Path) -> None:
    athena, apollo = _pair()
    athena.add("bob.md", tagged("Stay on athena"))
    ledger = Ledger.connect(tmp_path / "apollo.sqlite", clock=lambda: NOON)
    try:
        first = run_intake(
            ledger=ledger, bob=apollo, directory=Directory(), config=_config()
        )
        assert first.as_counts()["foreign"] == 1
        assert first.as_counts()["forgotten"] == 0
        assert first.as_counts()["baselined"] == 0
        later = run_intake(
            ledger=ledger, bob=apollo, directory=Directory(), config=_config()
        )
        assert later.as_counts()["foreign"] == 1
        assert later.as_counts()["forgotten"] == 0
        assert apollo.writes() == []
        assert ledger.requests() == ()
    finally:
        ledger.close()


def test_observed_then_foreign_is_forgotten_without_vault_write(
    tmp_path: Path,
) -> None:
    athena, _apollo = _pair()
    ledger = Ledger.connect(tmp_path / "athena.sqlite", clock=lambda: NOON)
    directory = Directory()
    config = _config()
    try:
        run_intake(ledger=ledger, bob=athena, directory=directory, config=config)
        (live,) = athena.add("bob.md", tagged("Live"))
        run_intake(ledger=ledger, bob=athena, directory=directory, config=config)
        reserved = run_intake(
            ledger=ledger, bob=athena, directory=directory, config=config
        )
        assert reserved.as_counts()["reserved"] == 1
        writes_before = list(athena.writes())
        live.machine = "apollo"
        moved = run_intake(
            ledger=ledger,
            bob=athena,
            directory=directory,
            config=config,
            beads=FakeBeads(),
        )
        assert moved.as_counts()["foreign"] == 1
        assert moved.as_counts()["forgotten"] == 1
        assert moved.as_counts()["dropped"] == 0
        assert (
            run_draft(
                ledger=ledger,
                bob=athena,
                directory=directory,
                config=config,
                beads=FakeBeads(),
            )["dropped"]
            == 1
        )
        assert athena.writes() == writes_before
        (request,) = ledger.requests()
        assert request.state is S.DROPPED
        assert is_moved_reason(request.reason)
    finally:
        ledger.close()


def test_two_hosts_one_bead_one_budget(tmp_path: Path) -> None:
    athena, apollo = _pair()
    beads = FakeBeads()
    gates = FakeGates()
    launcher = FakeLauncher()
    admission = FakeAdmission()
    directory = Directory()
    config = _config()
    athena_env = {"SASE_HOME": str(tmp_path / "athena-home")}
    apollo_env = {"SASE_HOME": str(tmp_path / "apollo-home")}

    def tick(vault: FakeVault, env: dict[str, str]) -> Any:
        return run_tick(
            config,
            env=env,
            bob=vault,
            directory=directory,
            beads=beads,
            gates=gates,
            launcher=launcher,
            agents=FakeAgents(),
            notifier=FakeNotifier(),
            admission=admission,
            clock=lambda: NOON,
        )

    tick(athena, athena_env)
    tick(apollo, apollo_env)
    athena.add("bob.md", tagged("Shared work"))
    tick(athena, athena_env)
    athena_done = tick(athena, athena_env)
    apollo_seen = tick(apollo, apollo_env)
    tick(apollo, apollo_env)
    assert athena_done.counts["reserved"] == 1
    created = [call for call in beads.calls if call[2]]
    assert len(created) == 1
    day = new_york_day(NOON)
    with open_ledger(athena_env, clock=lambda: NOON) as ledger:
        assert ledger.budget_used(day) == 1
    with open_ledger(apollo_env, clock=lambda: NOON) as ledger:
        assert ledger.budget_used(day) == 0
        assert ledger.requests() == ()
    assert apollo_seen.counts.get("reserved", 0) == 0
    assert apollo.writes() == []
    assert launcher.submits == []
    assert all(call[0] != "claim" for call in apollo.calls)


def test_draft_drops_a_moved_reserved_request(tmp_path: Path) -> None:
    athena, _apollo = _pair()
    beads = FakeBeads()
    ledger = Ledger.connect(tmp_path / "athena.sqlite", clock=lambda: NOON)
    directory = Directory()
    config = _config()
    try:
        run_intake(ledger=ledger, bob=athena, directory=directory, config=config)
        (task,) = athena.add("bob.md", tagged("Move me"))
        run_intake(ledger=ledger, bob=athena, directory=directory, config=config)
        run_intake(ledger=ledger, bob=athena, directory=directory, config=config)
        (request,) = ledger.requests(S.RESERVED)
        drafted = run_draft(
            ledger=ledger,
            bob=athena,
            directory=directory,
            config=config,
            beads=beads,
        )
        assert drafted["drafted"] == 1
        task.machine = "apollo"
        claimed = run_claim(
            ledger=ledger,
            bob=athena,
            directory=directory,
            config=config,
            beads=beads,
        )
        assert claimed["dropped"] == 1
        assert claimed.get("claimed", 0) == 0
        moved = ledger.request(request.request_id)
        assert moved is not None and moved.state is S.DROPPED
        assert is_moved_reason(moved.reason)
        assert athena.claims == {} and task.links == []
        bead = next(iter(beads.stores.values()))[0]
        assert moved.cleanup_pending and bead.status == "open"
    finally:
        ledger.close()


class Harness:
    """athena's intake, draft, and claim stages over a two-machine vault."""

    def __init__(self, path: Path) -> None:
        self.vault, self.other = _pair()
        self.beads = FakeBeads()
        self.live = False
        self.ledger = Ledger.connect(path, clock=lambda: NOON, synchronous="OFF")
        self.intake()  # the baseline

    def _kw(self) -> dict[str, Any]:
        return {
            "ledger": self.ledger,
            "bob": self.vault,
            "directory": Directory(),
            "config": _config(live=self.live),
        }

    def intake(self) -> Counter[str]:
        return Counter(run_intake(**self._kw()).as_counts())

    def draft(self) -> Counter[str]:
        return Counter(run_draft(**self._kw(), beads=self.beads))

    def claim(self) -> Counter[str]:
        return Counter(run_claim(**self._kw(), beads=self.beads))

    def reserve(self, *titles: str) -> list[Task]:
        tasks = self.vault.add("bob.md", *(tagged(title) for title in titles))
        self.intake()
        assert self.intake()["reserved"] == len(titles)
        return tasks

    def move_during(
        self, monkeypatch: pytest.MonkeyPatch, verb: str, task: Task, *, call: int = 1
    ) -> None:
        """Move ``task`` just before bob answers the ``call``-th ``verb``."""
        real = getattr(self.vault, verb)
        seen = 0

        def moved_first(*args: Any, **kwargs: Any) -> Any:
            nonlocal seen
            seen += 1
            if seen == call:
                task.machine = "apollo"
            return real(*args, **kwargs)

        monkeypatch.setattr(self.vault, verb, moved_first)


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    harness = Harness(tmp_path / "athena.sqlite")
    yield harness
    harness.ledger.close()


def test_a_task_that_moved_before_its_draft_gets_no_bead(h: Harness) -> None:
    (task,) = h.reserve("Water")
    task.machine = "apollo"
    assert h.draft()["dropped"] == 1
    (request,) = h.ledger.requests()
    assert request.state is S.DROPPED and request.bead_id is None
    assert request.reason == "moved to apollo · add #agent to run there"
    assert h.beads.all() == []


def test_a_task_that_moves_while_it_is_drafted_gets_no_bead(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,) = h.reserve("Water")
    h.move_during(monkeypatch, "request_for_task", task, call=2)
    assert h.draft()["dropped"] == 1
    (request,) = h.ledger.requests()
    assert request.state is S.DROPPED and is_moved_reason(request.reason)
    assert h.beads.all() == []


def test_a_claim_bob_refuses_for_a_moved_task_is_dropped_and_the_rest_go_on(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, stayed = h.reserve("One", "Two")
    assert h.draft()["drafted"] == 2
    h.move_during(monkeypatch, "claim", task)
    counts = h.claim()
    assert counts["dropped"] == 1 and counts["claimed"] == 1
    moved, kept = sorted(h.ledger.requests(), key=lambda r: str(r.bead_id))
    assert moved.state is S.DROPPED and is_moved_reason(moved.reason)
    assert moved.cleanup_pending and h.beads.get("bob-cli-1").status == "open"
    assert kept.state is S.CLAIMED
    assert set(h.vault.claims) == {"bob-cli-2"}
    assert task.links == [] and stayed.links != []


def test_a_wrong_machine_claim_on_a_task_that_is_still_ours_is_retried(
    h: Harness,
) -> None:
    h.reserve("Water")
    h.draft()
    h.vault.fail_next["claim"] = "wrong_machine"
    counts = h.claim()
    assert counts["deferred"] == 1 and counts["dropped"] == 0
    (request,) = h.ledger.requests()
    assert request.state is S.DRAFTED
    assert h.beads.get("bob-cli-1").status == "open"
    assert h.claim()["claimed"] == 1


def test_a_wrong_machine_claim_on_a_vanished_task_is_retried(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.reserve("Water")
    h.draft()
    real = h.vault.claim

    def vanish(**kwargs: Any) -> Any:
        h.vault.fail_next["claim"] = "wrong_machine"
        try:
            return real(**kwargs)
        finally:
            h.vault.notes["bob.md"].clear()

    monkeypatch.setattr(h.vault, "claim", vanish)
    assert h.claim()["deferred"] == 1
    (request,) = h.ledger.requests()
    assert request.state is S.DRAFTED


def test_a_moved_draft_waits_for_the_bead_ownership_check(h: Harness) -> None:
    (task,) = h.reserve("Water")
    h.draft()
    task.machine = "apollo"
    h.beads.fail_ops = True
    counts = h.claim()
    assert counts["dropped"] == 0 and counts["deferred"] == 1
    (request,) = h.ledger.requests()
    assert request.state is S.DRAFTED
    h.beads.fail_ops = False
    assert h.claim()["dropped"] == 1
    assert h.ledger.requests()[0].cleanup_pending


def test_an_anchor_bob_refuses_for_a_moved_task_forgets_only_that_line(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _stayed = h.vault.add("bob.md", tagged("One"), tagged("Two"))
    h.intake()
    h.move_during(monkeypatch, "anchor", task)
    counts = h.intake()
    assert (counts["foreign"], counts["forgotten"], counts["reserved"]) == (1, 1, 1)
    assert task.block_id is None
    (request,) = h.ledger.requests()
    assert request.state is S.RESERVED


def test_a_refusal_bob_will_not_write_for_a_moved_task_is_skipped(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _stayed = h.vault.add(
        "bob.md",
        tagged("Blocked", lane="blocked", blocked_reason="date"),
        tagged("Ready"),
    )
    h.intake()
    h.move_during(monkeypatch, "refuse", task)
    counts = h.intake()
    assert (counts["foreign"], counts["rows_written"]) == (1, 0)
    assert counts["forgotten"] == 1 and counts["reserved"] == 1
    assert task.row is None


def test_a_row_bob_will_not_clear_for_a_moved_task_is_skipped(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _stayed = h.vault.add("bob.md", tagged("One"), tagged("Two"))
    h.intake()
    # Anchored first, then moved before bob clears any old refusal row.
    h.move_during(monkeypatch, "refuse", task)
    counts = h.intake()
    assert (counts["foreign"], counts["forgotten"], counts["reserved"]) == (1, 1, 1)
    assert task.block_id is not None
    (request,) = h.ledger.requests()
    assert request.anchor != f"bob.md#^{task.block_id}"
    # Later ticks see a foreign line: no row, no request.
    counts = h.intake()
    assert counts["foreign"] == 1 and counts["reserved"] == 0


def test_the_fake_vault_checks_the_note_not_the_task_on_an_update(h: Harness) -> None:
    """The rule in bob-cli's ``ownership.rs``: ``dispatch_host`` owns updates."""
    (task,) = h.reserve("Water")
    h.draft()
    h.claim()
    (request,) = h.ledger.requests()

    def update(vault: FakeVault, state: str) -> None:
        vault.dispatch_update(
            agent="bob-cli-1", request=request.request_id, state=state
        )

    assert h.vault.claims["bob-cli-1"]["dispatch_host"] == "athena"
    task.machine = "apollo"
    update(h.vault, "queued")
    assert h.vault.note("bob-cli-1")[0] == "queued"
    with pytest.raises(BobCommandError) as refused:
        update(h.other, "running")
    assert refused.value.error_code == "wrong_machine"
    # An older note names no host, so the default machine owns it.
    del h.vault.claims["bob-cli-1"]["dispatch_host"]
    update(h.vault, "held")
    with pytest.raises(BobCommandError) as refused:
        update(h.other, "running")
    assert refused.value.error_code == "wrong_machine"
    assert h.vault.note("bob-cli-1")[0] == "held"


def test_scan_names_the_owner_and_hints_only_at_an_untagged_task() -> None:
    vault = FakeVault(host="athena", machines=HOSTS)
    vault.synced_at = NOON
    vault.add(
        "bob.md",
        tagged("Tagged", machine="apollo"),
        tagged("Untagged", machine="apollo", mode=None, block_id="untagged"),
    )
    (tagged_line,) = vault.requests().requests
    untagged_line = vault.request_for_task("bob.md#^untagged")
    messages = [
        classify(
            line,
            projects=Directory().projects(),
            config=parse_config({}, source="test"),
            visibility=Directory().visibility,
        )
        .refusals[0]
        .message
        for line in (tagged_line, untagged_line)
    ]
    assert messages == [
        "belongs to apollo",
        "belongs to apollo · add #agent to run there",
    ]


def test_scan_refuses_wrong_and_unknown_machines() -> None:
    vault = FakeVault(host="athena", machines=HOSTS)
    vault.synced_at = NOON
    vault.add(
        "bob.md",
        tagged("Theirs", machine="apollo"),
        tagged("Unknown", machine="mars"),
    )
    theirs, unknown = vault.requests().requests
    config = parse_config({}, source="test")
    directory = Directory()
    foreign = classify(
        theirs,
        projects=directory.projects(),
        config=config,
        visibility=directory.visibility,
    )
    assert [r.code for r in foreign.refusals][:1] == ["wrong_machine"]
    assert foreign.launchable is False
    mystery = classify(
        unknown,
        projects=directory.projects(),
        config=config,
        visibility=directory.visibility,
    )
    assert mystery.refusals[0].code == "unknown_sase_machine"
    assert "mars" in mystery.refusals[0].message
    assert "athena" in mystery.refusals[0].message
    assert "apollo" in mystery.refusals[0].message


def test_scan_launches_a_task_whose_machine_is_yet_to_be_picked() -> None:
    athena, apollo = _pair()
    athena.add("bob.md", tagged("Later", machine="auto"))

    def seen(vault: FakeVault) -> ScanItem:
        (line,) = vault.requests().requests
        assert machine_suffix(line) == ""
        return classify(
            line,
            projects=Directory().projects(),
            config=parse_config({}, source="test"),
            visibility=Directory().visibility,
        )

    item = seen(athena)
    assert item.launchable and item.to_json()["machine"]["auto"] is True
    assert [refusal.message for refusal in seen(apollo).refusals] == [
        "belongs to athena"
    ]


@pytest.mark.parametrize("live", [False, True])
def test_a_request_whose_task_says_auto_again_starts_over(
    h: Harness, live: bool
) -> None:
    (task,) = h.reserve("Water")
    h.live = live
    (request,) = h.ledger.requests()
    task.machine = "auto"
    line = h.vault.request_for_task(request.anchor)
    assert line_moved_on(request, line, live=live)
    assert h.draft()["withdrawn"] == 1
    assert h.beads.all() == []
    assert h.intake()["picked"] + h.intake()["picked"] == 1
    assert task.machine == "athena"
    h.intake()
    h.intake()
    assert [run.state for run in h.ledger.requests()] == [S.DROPPED, S.RESERVED]


def test_sase_block_dispatch_and_old_client_payloads() -> None:
    vault = FakeVault(host="athena", machines=HOSTS)
    vault.synced_at = NOON
    vault.add(
        "bob.md",
        tagged("Dispatch", sase_block=present_block("%dispatch\n#agent do it")),
        tagged(
            "Old client",
            sase_block=present_block("apollo\n#plan do it"),
            machine="apollo",
        ),
        tagged("Prose", sase_block=present_block("apollo disk is full")),
        tagged("Recipe", sase_block=present_block("water the ferns on apollo")),
        tagged("Blank", sase_block=present_block("\n")),
    )
    dispatch, old, *unrelated = vault.requests().requests
    config = parse_config({}, source="test")
    projects = Directory().projects()
    retired = decide_sase_block(dispatch, projects=projects, config=config)
    assert retired.refusals[0].code == "dispatch_directive"
    assert "%sase:" in retired.refusals[0].message
    old_client = decide_sase_block(old, projects=projects, config=config)
    assert old_client.refusals[0].code == "old_client_machine_payload"
    assert "write %sase:apollo" in old_client.refusals[0].message
    for line in unrelated:
        still_runs = decide_sase_block(line, projects=projects, config=config)
        assert all(
            r.code not in {"old_client_machine_payload", "dispatch_directive"}
            for r in still_runs.refusals
        )


@pytest.mark.parametrize(
    ("recipe", "machine", "named"),
    [
        ("%dispatch:apollo\n#plan do it", None, "apollo"),
        ("do it %dispatch:Apollo", None, "apollo"),
        ("%dispatch:athena", "apollo", "athena"),
        # No configured machine in the directive: the request's own.
        ("%dispatch:mars", "apollo", "apollo"),
        ("%dispatch: do it", "apollo", "apollo"),
        ("%dispatch do it", None, "athena"),
    ],
)
def test_a_retired_dispatch_directive_answers_with_the_machine_it_named(
    recipe: str, machine: str | None, named: str
) -> None:
    vault = FakeVault(host="athena", machines=HOSTS)
    vault.synced_at = NOON
    vault.add(
        "bob.md", tagged("Old", sase_block=present_block(recipe), machine=machine)
    )
    (line,) = vault.requests().requests
    decision = decide_sase_block(
        line, projects=Directory().projects(), config=parse_config({}, source="test")
    )
    assert [(r.code, r.message) for r in decision.refusals] == [
        ("dispatch_directive", f"%dispatch is retired · write %sase:{named} instead")
    ]


def test_doctor_errors_when_intake_host_is_not_configured(fake_bob: FakeBob) -> None:
    envelope = v3_envelope(
        {"schema_version": 2, "requests": [], "warnings": []},
        machines={
            "current_host": "athena",
            "default": "apollo",
            "configured": ["apollo"],
        },
    )
    fake_bob.modern()
    fake_bob.respond(["agents", "requests"], json_data=envelope)
    config = parse_config({"dispatch": {"enabled": True}}, source="test")
    status = collect(config)
    assert all(check.id != "dispatch.host" for check in status.checks)
    doctor = collect(config, deep=True)
    host = next(check for check in doctor.checks if check.id == "dispatch.host")
    assert host.status == "error"
    assert "athena" in host.summary
