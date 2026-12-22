"""Schema 3 machine ownership: two hosts, one vault, drop-on-move, refusals."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bob_sase.config import parse_config
from bob_sase.draft import run_claim, run_draft
from bob_sase.health import collect
from bob_sase.intake import run_intake
from bob_sase.ledger import Ledger, LedgerState, new_york_day, open_ledger
from bob_sase.models import is_moved_reason, machine_suffix, moved_reason, owner_of
from bob_sase.sase_api import FakeAdmission
from bob_sase.sase_block import decide_sase_block
from bob_sase.sase_client import SaseProject
from bob_sase.scan import classify
from bob_sase.tick import run_tick
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads
from fakes.fake_bob import FakeBob, v3_envelope
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_vault import FakeVault, present_block, tagged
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


def _config(**dispatch: Any) -> Any:
    return parse_config(
        {"dispatch": {"enabled": True, "settle_seconds": 0, **dispatch}},
        source="test",
    )


def _pair() -> tuple[FakeVault, FakeVault]:
    athena = FakeVault(host="athena", machines=HOSTS)
    apollo = FakeVault(
        host="apollo",
        machines=HOSTS,
        notes=athena.notes,
        chains=athena.chains,
        claims=athena.claims,
    )
    return athena, apollo


def test_owner_of_and_moved_reason_helpers() -> None:
    vault = FakeVault(host="athena", machines=HOSTS)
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
            ledger=ledger, bob=athena, directory=directory, config=config
        )
        assert moved.as_counts()["foreign"] == 1
        assert moved.as_counts()["forgotten"] == 1
        assert moved.as_counts()["dropped"] == 1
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
        bead = next(iter(beads.stores.values()))[0]
        assert bead.status == "closed"
        assert is_moved_reason(bead.close_reason)
    finally:
        ledger.close()


def test_scan_refuses_wrong_and_unknown_machines() -> None:
    vault = FakeVault(host="athena", machines=HOSTS)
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


def test_sase_block_dispatch_and_old_client_payloads() -> None:
    vault = FakeVault(host="athena", machines=HOSTS)
    vault.add(
        "bob.md",
        tagged("Dispatch", sase_block=present_block("%dispatch\n#agent do it")),
        tagged(
            "Old client",
            sase_block=present_block("apollo\n#plan do it"),
            machine="apollo",
        ),
        tagged("Prose", sase_block=present_block("apollo disk is full")),
    )
    dispatch, old, prose = vault.requests().requests
    config = parse_config({}, source="test")
    projects = Directory().projects()
    retired = decide_sase_block(dispatch, projects=projects, config=config)
    assert retired.refusals[0].code == "dispatch_directive"
    assert "%sase:" in retired.refusals[0].message
    old_client = decide_sase_block(old, projects=projects, config=config)
    assert old_client.refusals[0].code == "old_client_machine_payload"
    assert "write %sase:apollo" in old_client.refusals[0].message
    still_runs = decide_sase_block(prose, projects=projects, config=config)
    assert all(
        r.code not in {"old_client_machine_payload", "dispatch_directive"}
        for r in still_runs.refusals
    )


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
