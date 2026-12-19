"""Always-on integration checks for ``sase bob claim`` and dispatch."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bob_sase.cli import main
from bob_sase.ledger import LedgerState, new_york_day, open_ledger
from bob_sase.sase_api import FakeAdmission
from bob_sase.tick import run_tick
from fakes.fake_agents import FakeNotifier
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_vault import tagged
from test_claim import ClaimHarness, Clock


def _invoke_claim(
    h: ClaimHarness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    locator: str,
) -> tuple[int, dict[str, Any]]:
    """Run the real CLI/parser/command path with the stateful Bob test double."""
    import bob_sase.commands as commands

    monkeypatch.setattr(
        commands,
        "claim_for_running_agent",
        lambda target, **kwargs: h.claim(
            target,
            source=kwargs["source"],
            mode=kwargs["mode"],
            dry_run=kwargs["dry_run"],
            env=h.env,
        ),
    )
    code = main(["claim", locator, "-f", "json"], prog="sase bob")
    captured = capsys.readouterr()
    assert not captured.err
    return code, json.loads(captured.out)


def test_claim_cli_attaches_once_and_replay_is_vault_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    h = ClaimHarness(tmp_path, Clock(datetime(2026, 12, 18, 17, 0, tzinfo=UTC)))
    task = h.vault.add("bob.md", tagged("Fix integration boundary", block_id="i1"))[0]
    locator = h.vault.locator("bob.md", task)

    code, attached = _invoke_claim(h, monkeypatch, capsys, locator)

    assert code == 0
    assert attached["status"] == "attached"
    assert attached["bead_id"] == "bob-cli-1"
    bead = h.beads.get("bob-cli-1")
    assert bead.status == "in_progress"
    assert bead.assignee == "worker-1"
    assert h.vault.note("bob-cli-1") == ("running", "")
    assert h.read_meta()["bead_id"] == "bob-cli-1"

    writes = list(h.vault.writes())
    snapshot = tmp_path / "vault-snapshot.json"
    snapshot.write_text(json.dumps(h.vault.claims, sort_keys=True), encoding="utf-8")
    code, replay = _invoke_claim(h, monkeypatch, capsys, locator)

    assert code == 0
    assert replay["status"] == "already_attached"
    assert replay["bead_id"] == "bob-cli-1"
    assert h.vault.writes() == writes
    assert json.dumps(h.vault.claims, sort_keys=True) == snapshot.read_text(
        encoding="utf-8"
    )
    with open_ledger(h.env, clock=h.clock) as ledger:
        requests = ledger.requests()
        assert len(requests) == 1
        assert requests[0].generation == 1
        assert requests[0].state is LedgerState.LAUNCHED
        assert ledger.budget_used(new_york_day(h.clock())) == 0


def test_dispatch_tick_cannot_double_launch_while_claim_holds_ledger(
    tmp_path: Path,
) -> None:
    h = ClaimHarness(tmp_path, Clock(datetime(2026, 12, 18, 17, 0, tzinfo=UTC)))
    task = h.vault.add("bob.md", tagged("One worker only", block_id="race1"))[0]
    locator = h.vault.locator("bob.md", task)
    h.block["dispatch_ok"] = ["bob-cli"]
    h.block["dispatch"] = {"enabled": True, "daily_cap": 4, "settle_seconds": 0}

    held = threading.Event()
    release = threading.Event()
    results: list[Any] = []
    errors: list[BaseException] = []

    def hold_bind(artifacts_dir: Path, bead_id: str, *, env: Any = None) -> bool:
        held.set()
        if not release.wait(timeout=5):
            raise AssertionError("test did not release the claim writer lock")
        return h.bind(artifacts_dir, bead_id, env=env)

    def claim() -> None:
        try:
            results.append(h.claim(locator, bind_bead=hold_bind))
        except BaseException as exc:  # re-raise worker failures in the test thread
            errors.append(exc)

    worker = threading.Thread(target=claim, daemon=True)
    worker.start()
    try:
        assert held.wait(timeout=5), "claim did not reach its locked attach phase"
        gates = FakeGates()
        launcher = FakeLauncher()
        tick = run_tick(
            h.config,
            env=h.env,
            clock=h.clock,
            bob=h.vault,
            directory=h.directory,
            beads=h.beads,
            gates=gates,
            launcher=launcher,
            agents=h.agents,
            notifier=FakeNotifier(),
            admission=FakeAdmission(),
        )
        assert tick.outcome == "busy"
        assert gates.creates == []
        assert launcher.submits == []
    finally:
        release.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert not errors
    assert len(results) == 1
    assert results[0].status == "attached"
    assert results[0].bead_id == "bob-cli-1"
    assert len(h.beads.all()) == 1
    assert h.beads.get("bob-cli-1").status == "in_progress"
    assert h.beads.get("bob-cli-1").assignee == "worker-1"
    assert len(h.vault.list_agents().agents) == 1
    assert h.vault.list_agents().agents[0].origin == "dispatch"

    with open_ledger(h.env, clock=h.clock) as ledger:
        requests = ledger.requests()
        assert len(requests) == 1
        assert requests[0].generation == 1
        assert requests[0].state is LedgerState.LAUNCHED
        assert ledger.budget_used(new_york_day(h.clock())) == 0
