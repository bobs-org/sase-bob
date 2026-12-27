"""Always-on integration checks for ``sase bob claim`` and dispatch."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bob_sase.cli import main
from bob_sase.ledger import LedgerState, ledger_path, new_york_day, open_ledger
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bob_sase.tick.LOCK_WAIT_SECONDS", 0.0)
    h = ClaimHarness(tmp_path, Clock(datetime(2026, 12, 18, 17, 0, tzinfo=UTC)))
    task = h.vault.add("bob.md", tagged("One worker only", block_id="race1"))[0]
    locator = h.vault.locator("bob.md", task)
    h.block["dispatch"] = {"enabled": True, "settle_seconds": 0}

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


def test_zero_mutation_refusals_and_private_sentinel_isolation(
    tmp_path: Path,
) -> None:
    import io

    from bob_sase import journal
    from bob_sase.macro_steps import bind_step
    from bob_sase.visibility import StoreVisibility

    sentinel = "SECRET-SENTINEL-CLAIM-LEAK-98231"
    h = ClaimHarness(tmp_path, Clock(datetime(2026, 12, 18, 17, 0, tzinfo=UTC)))
    h.directory.stores["bob-cli"] = StoreVisibility("bobs-org/bob-cli", "public", "gh")
    h.block["private_sources"] = ["private-notes"]
    h.vault.add("private-notes.md", tagged(f"Handle {sentinel}", block_id="p1"))
    h.vault.add(
        "bob.md",
        tagged(f"Closed {sentinel}", block_id="c1", closed=True),
        tagged(
            f"Dep blocked {sentinel}",
            block_id="b1",
            lane="blocked",
            blocked_reason="dep",
        ),
        tagged(f"Prj line {sentinel}", block_id="prj1", flags={"prj_line": True}),
    )
    h.vault.add(
        "sase.md", tagged(f"Wrong project {sentinel}", block_id="s1"), project="sase"
    )

    # Private source targeting unapproved public store refuses with zero leak.
    res = h.claim("private-notes.md#^p1")
    assert res.status == "refused" and res.reason == "private_source"
    assert sentinel not in json.dumps(res.to_json())

    # Macro bind on the same private-source refusal journals without leaking sentinel.
    macro_out = bind_step(
        "private-notes.md#^p1",
        env=h.env,
        client=h.vault,  # type: ignore[arg-type]
        config=h.config,
        directory=h.directory,
        beads=h.beads,
        agents=h.agents,
        bind_bead=h.bind,
        out=io.StringIO(),
    )
    assert macro_out["bound"] is False
    journal_text = json.dumps([e.__dict__ for e in journal.read(env=h.env)])
    assert sentinel not in journal_text

    # Closed, dep-blocked, prj_line, cross-project, helper, foreign link, not_writer.
    assert h.claim("bob.md#^c1").reason == "task_closed"
    assert h.claim("bob.md#^b1").reason == "blocked"
    assert h.claim("bob.md#^prj1").reason == "prj_line"
    assert h.claim("sase.md#^s1").reason == "project_mismatch"
    assert (
        h.claim("bob.md#^c1", env={**h.env, "SASE_NATIVE_HELPER": "1"}).reason
        == "native_helper"
    )
    h.directory.stores["bob-cli"] = StoreVisibility("bobs-org/bob-cli", "private", "gh")
    h.vault.add(
        "bob.md",
        tagged(f"Foreign {sentinel}", block_id="f1", links=["other-agent"]),
        tagged(f"Off writer {sentinel}", block_id="nw1"),
    )
    assert h.claim("bob.md#^f1").reason == "foreign_agent_link"
    h.vault.writer_ok = False
    assert h.claim("bob.md#^nw1").reason == "not_writer"
    # Only the rejected anchor probe was sent; zero vault claims/beads/ledger mutated.
    assert [c for c in h.vault.writes() if c[0] != "anchor"] == []
    assert h.vault.claims == {}
    assert h.beads.creates() == 0
    assert not ledger_path(h.env).exists()
    assert sentinel not in json.dumps([b.__dict__ for b in h.beads.all()])


def test_simulated_crashes_at_reserved_drafted_claimed_raced_with_tick(
    tmp_path: Path,
) -> None:
    from bob_sase.errors import BobCommandError
    from bob_sase.sase_api import SaseApiError

    h = ClaimHarness(tmp_path, Clock(datetime(2026, 12, 18, 17, 0, tzinfo=UTC)))
    h.block["dispatch"] = {"enabled": True, "settle_seconds": 0}
    h.vault.add(
        "bob.md",
        tagged("Crash at RESERVED", block_id="cr1"),
        tagged("Crash at DRAFTED", block_id="cr2"),
        tagged("Crash at CLAIMED", block_id="cr3"),
    )

    def _run_tick_quietly() -> None:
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
        assert tick.outcome in ("ok", "no_op")
        assert gates.creates == []
        assert launcher.submits == []

    # 1. Crash after RESERVED, tick runs, then worker resumes.
    h.beads.fail_next = True
    with pytest.raises(SaseApiError):
        h.claim("bob.md#^cr1")
    _run_tick_quietly()
    res1 = h.claim("bob.md#^cr1")
    assert res1.status == "attached" and res1.bead_id == "bob-cli-1"

    # 2. Crash after DRAFTED, tick runs, then worker resumes.
    art2 = tmp_path / "artifacts" / "w-cr2"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "w-cr2"}', encoding="utf-8")
    h.agents.seed("w-cr2", artifacts_dir=art2, is_live=True)
    env2 = {**h.env, "SASE_AGENT_NAME": "w-cr2", "SASE_ARTIFACTS_DIR": str(art2)}
    h.vault.fail_next["claim"] = "lock_busy"
    with pytest.raises(BobCommandError):
        h.claim("bob.md#^cr2", env=env2)
    _run_tick_quietly()
    res2 = h.claim("bob.md#^cr2", env=env2)
    assert res2.status == "attached" and res2.bead_id == "bob-cli-2"

    # 3. Crash after CLAIMED, tick runs, then worker resumes.
    art3 = tmp_path / "artifacts" / "w-cr3"
    art3.mkdir(parents=True)
    (art3 / "agent_meta.json").write_text('{"name": "w-cr3"}', encoding="utf-8")
    h.agents.seed("w-cr3", artifacts_dir=art3, is_live=True)
    env3 = {**h.env, "SASE_AGENT_NAME": "w-cr3", "SASE_ARTIFACTS_DIR": str(art3)}
    h.vault.fail_next["update"] = "lock_busy"
    with pytest.raises(BobCommandError):
        h.claim("bob.md#^cr3", env=env3)
    _run_tick_quietly()
    res3 = h.claim("bob.md#^cr3", env=env3)
    assert res3.status == "attached" and res3.bead_id == "bob-cli-3"

    with open_ledger(h.env, clock=h.clock) as ledger:
        reqs = ledger.requests()
        assert len(reqs) == 3
        assert all(
            req.generation == 1 and req.state is LedgerState.LAUNCHED for req in reqs
        )
        assert ledger.budget_used(new_york_day(h.clock())) == 0
    assert len(h.beads.all()) == 3
    assert all(b.status == "in_progress" for b in h.beads.all())
    assert len(h.vault.list_agents().agents) == 3
    assert all(note.origin == "dispatch" for note in h.vault.list_agents().agents)


def test_direct_claim_review_vs_missing_return_and_finalizer_failed(
    tmp_path: Path,
) -> None:
    from bob_sase.enforcement import REASON_NO_RETURN, EnforcementSupport
    from bob_sase.harvest import Harvest
    from bob_sase.sase_api import BeadReturnFacts
    from fakes.fake_host_completion import FakeHostCompletion

    h = ClaimHarness(tmp_path, Clock(datetime(2026, 12, 18, 17, 0, tzinfo=UTC)))
    h.vault.add(
        "bob.md",
        tagged("Direct happy", block_id="dh1"),
        tagged("Direct missing return", block_id="dh2"),
        tagged("Direct finalizer failed", block_id="dh3"),
    )
    host = FakeHostCompletion()
    support = EnforcementSupport(bead_return=True, host_completion=True)

    # 1. Happy path -> Review with origin: dispatch.
    r1 = h.claim("bob.md#^dh1")
    assert r1.status == "attached" and r1.bead_id == "bob-cli-1"
    h.beads.close_done(
        "bob-cli-1",
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Implemented fix",
            verify="pytest passes",
            evidence=("abc1234",),
        ),
    )
    host.seed("worker-1", "settled", outcome="completed")

    # 2. Missing return -> Failed.
    art2 = tmp_path / "artifacts" / "w-dh2"
    art2.mkdir(parents=True)
    (art2 / "agent_meta.json").write_text('{"name": "w-dh2"}', encoding="utf-8")
    h.agents.seed("w-dh2", artifacts_dir=art2, is_live=True)
    r2 = h.claim(
        "bob.md#^dh2",
        env={**h.env, "SASE_AGENT_NAME": "w-dh2", "SASE_ARTIFACTS_DIR": str(art2)},
    )
    assert r2.status == "attached" and r2.bead_id == "bob-cli-2"
    host.seed("w-dh2", "settled", outcome="completed")

    # 3. Finalizer failed -> Failed.
    art3 = tmp_path / "artifacts" / "w-dh3"
    art3.mkdir(parents=True)
    (art3 / "agent_meta.json").write_text('{"name": "w-dh3"}', encoding="utf-8")
    h.agents.seed("w-dh3", artifacts_dir=art3, is_live=True)
    r3 = h.claim(
        "bob.md#^dh3",
        env={**h.env, "SASE_AGENT_NAME": "w-dh3", "SASE_ARTIFACTS_DIR": str(art3)},
    )
    assert r3.status == "attached" and r3.bead_id == "bob-cli-3"
    host.seed("w-dh3", "finalizer_failed", outcome="failed")

    with open_ledger(h.env, clock=h.clock) as ledger:
        Harvest(
            ledger=ledger,
            bob=h.vault,
            config=h.config,
            beads=h.beads,
            gates=FakeGates(),
            agents=h.agents,
            notifier=FakeNotifier(),
            host_completion=host,
            support=support,
        ).run()
        assert ledger.request_for_bead("bob-cli-1").state is LedgerState.REVIEW  # type: ignore[union-attr]
        assert ledger.request_for_bead("bob-cli-2").state is LedgerState.FAILED  # type: ignore[union-attr]
        assert ledger.request_for_bead("bob-cli-3").state is LedgerState.FAILED  # type: ignore[union-attr]

    assert h.vault.note("bob-cli-1") == ("review", "")
    assert h.vault.note("bob-cli-2") == ("failed", REASON_NO_RETURN)
    assert h.vault.note("bob-cli-3") == ("failed", "finalizer failed")


def test_direct_claim_mid_turn_plan_escalation_to_epic_and_review(
    tmp_path: Path,
) -> None:
    from bob_sase.enforcement import EnforcementSupport, PlanSupport
    from bob_sase.harvest import Harvest
    from bob_sase.sase_api import BeadReturnFacts
    from fakes.fake_beads import StoredBead
    from fakes.fake_host_completion import FakeHostCompletion
    from test_claim import BOB_CLI

    h = ClaimHarness(tmp_path, Clock(datetime(2026, 12, 18, 17, 0, tzinfo=UTC)))
    h.vault.add("bob.md", tagged("Escalate to epic", block_id="esc1"))
    res = h.claim("bob.md#^esc1")
    assert res.status == "attached" and res.bead_id == "bob-cli-1"

    epic = h.beads.seed(
        BOB_CLI,
        StoredBead(
            id="bob-cli-epic",
            title="Child epic",
            description="Plan",
            external_ref="",
            fields={},
            size="large",
            task_type="plan",
            issue_type="plan",
            parent_id="bob-cli-1",
            status="in_progress",
        ),
    )
    phase = h.beads.seed(
        BOB_CLI,
        StoredBead(
            id="bob-cli-epic.1",
            title="Phase 1",
            description="Phase",
            external_ref="",
            fields={},
            size="medium",
            task_type="phase",
            issue_type="phase",
            parent_id=epic.id,
            status="in_progress",
        ),
    )

    host = FakeHostCompletion()
    host.seed("worker-1", "settled", outcome="completed")
    host.seed(phase.id, "running")
    support = EnforcementSupport(bead_return=True, host_completion=True)
    plan_support = PlanSupport(delegated_parent_close=True)

    with open_ledger(h.env, clock=h.clock) as ledger:
        Harvest(
            ledger=ledger,
            bob=h.vault,
            config=h.config,
            beads=h.beads,
            gates=FakeGates(),
            agents=h.agents,
            notifier=FakeNotifier(),
            host_completion=host,
            support=support,
            plan_support=plan_support,
        ).run()
        req = ledger.request_for_bead("bob-cli-1")
        assert req is not None and req.mode == "plan"
    assert h.vault.note("bob-cli-1") == ("running", "")
    assert h.vault.claims["bob-cli-1"]["progress"] == "Epic · 0/1"

    # Complete phase, land agent records return + closes parent bead -> Review.
    phase.status, phase.resolution = "closed", "done"
    epic.status, epic.resolution = "closed", "done"
    host.seed(f"{epic.id}.land", "settled", outcome="completed")
    h.beads.close_done(
        "bob-cli-1",
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Landed child epic",
            verify="just check passes",
            evidence=("deadbeef",),
        ),
    )
    with open_ledger(h.env, clock=h.clock) as ledger:
        Harvest(
            ledger=ledger,
            bob=h.vault,
            config=h.config,
            beads=h.beads,
            gates=FakeGates(),
            agents=h.agents,
            notifier=FakeNotifier(),
            host_completion=host,
            support=support,
            plan_support=plan_support,
        ).run()
        assert ledger.request_for_bead("bob-cli-1").state is LedgerState.REVIEW  # type: ignore[union-attr]
    assert h.vault.note("bob-cli-1") == ("review", "")
    assert h.vault.claims["bob-cli-1"]["progress"] == "Epic · 1/1"


def test_research_swarm_skill_claim_via_cli_and_linker_review_or_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import bob_sase.commands as commands
    from bob_sase.enforcement import (
        REASON_REPORT_NOT_REGISTERED,
        EnforcementSupport,
        ResearchSupport,
    )
    from bob_sase.harvest import Harvest
    from bob_sase.sase_api import (
        BeadReturnFacts,
        FakeResearchClan,
        HostCompletionRecord,
        ResearchReportFacts,
    )

    h = ClaimHarness(tmp_path, Clock(datetime(2026, 12, 18, 17, 0, tzinfo=UTC)))
    h.vault.add(
        "bob.md",
        tagged("Swarm skill report ok", block_id="rs1"),
        tagged("Swarm skill missing linker report", block_id="rs2"),
    )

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

    # 1. Non-lead .cdx invoking the skill's CLI command skips cleanly without mutating.
    h.setup_swarm(clan="research.s1", agent="research.s1.cdx", tribe="research")
    code_skip = main(
        ["claim", "bob.md#^rs1", "--source", "skill", "--if-writer", "-f", "json"],
        prog="sase bob",
    )
    skip_data = json.loads(capsys.readouterr().out)
    assert code_skip == 0
    assert skip_data["status"] == "skipped"
    assert skip_data["reason"] == "research_swarm_non_lead"
    h.assert_zero_mutations()

    # 2. Lead .final invokes the skill's CLI command -> claim_source == "skill".
    h.setup_swarm(clan="research.s1", agent="research.s1.final", tribe="research")
    code_ok = main(
        ["claim", "bob.md#^rs1", "--source", "skill", "--if-writer", "-f", "json"],
        prog="sase bob",
    )
    ok_data = json.loads(capsys.readouterr().out)
    assert code_ok == 0 and ok_data["status"] == "attached"
    assert ok_data["bead_id"] == "bob-cli-1"
    with open_ledger(h.env, clock=h.clock) as ledger:
        assert ledger.request_for_bead("bob-cli-1").claim_source == "skill"  # type: ignore[union-attr]

    # .final records done return and keeps bead open; .linker publishes canonical.
    h.beads.get("bob-cli-1").return_record = BeadReturnFacts(
        outcome="done",
        summary="Consolidated report ready",
        verify="Read canonical report",
        evidence=("file:explicit:final01", "research:202612/topic/topic__final.md"),
    )
    clans = FakeResearchClan()
    report = ResearchReportFacts(
        artifact_id="canon01",
        ref="file:explicit:canon01",
        label="research:202612/topic/topic.md",
        agent_name="research.s1.linker",
    )
    clans.seed_clan(
        "research.s1",
        lead_name="research.s1.final",
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        linker_name="research.s1.linker",
        linker=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=report,
    )
    clans.seed_report("research.s1.linker", report)

    # 3. Second swarm where .linker settles without canonical report -> Failed.
    h.setup_swarm(clan="research.s2", agent="research.s2.final", tribe="research")
    code_ok2 = main(
        ["claim", "bob.md#^rs2", "--source", "skill", "--if-writer", "-f", "json"],
        prog="sase bob",
    )
    ok_data2 = json.loads(capsys.readouterr().out)
    assert code_ok2 == 0 and ok_data2["bead_id"] == "bob-cli-2"
    h.beads.get("bob-cli-2").return_record = BeadReturnFacts(
        outcome="done",
        summary="Consolidated report without linker publish",
        verify="Missing canonical report",
        evidence=("file:explicit:final02",),
    )
    clans.seed_clan(
        "research.s2",
        lead_name="research.s2.final",
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        linker_name="research.s2.linker",
        linker=HostCompletionRecord(verdict="settled", outcome="completed"),
    )

    with open_ledger(h.env, clock=h.clock) as ledger:
        Harvest(
            ledger=ledger,
            bob=h.vault,
            config=h.config,
            beads=h.beads,
            gates=FakeGates(),
            agents=h.agents,
            notifier=FakeNotifier(),
            research_clan=clans,
            support=EnforcementSupport(bead_return=True, host_completion=True),
            research_support=ResearchSupport(lookup_clan=True, lookup_report=True),
        ).run()
        assert ledger.request_for_bead("bob-cli-1").state is LedgerState.REVIEW  # type: ignore[union-attr]
        assert (
            ledger.request_for_bead("bob-cli-1").report_artifact  # type: ignore[union-attr]
            == "file:explicit:canon01"
        )
        assert ledger.request_for_bead("bob-cli-2").state is LedgerState.FAILED  # type: ignore[union-attr]

    assert h.beads.get("bob-cli-1").status == "closed"
    assert h.vault.note("bob-cli-1") == ("review", "")
    assert h.vault.note("bob-cli-2") == ("failed", REASON_REPORT_NOT_REGISTERED)


@pytest.mark.parametrize(
    ("clan", "tribe", "members"),
    [
        ("research.m1", "research", ()),
        ("bob-cli-9.2", "research", ()),
        ("bob-cli-9.2", None, ("cdx", "final", "linker")),
        ("km", None, ("cdx", "final", "linker")),
    ],
)
def test_research_swarm_macro_early_claim_and_off_writer_bind_fallback(
    tmp_path: Path, clan: str, tribe: str | None, members: tuple[str, ...]
) -> None:
    import io
    from unittest.mock import patch

    import bob_sase.macro_steps as ms
    from bob_sase.enforcement import EnforcementSupport, ResearchSupport
    from bob_sase.harvest import Harvest
    from bob_sase.macro_steps import bind_step, record_step
    from bob_sase.sase_api import (
        BeadReturnFacts,
        FakeResearchClan,
        HostCompletionRecord,
        ResearchReportFacts,
    )
    from fakes.fake_bob import FakeBob

    h = ClaimHarness(tmp_path, Clock(datetime(2026, 12, 18, 17, 0, tzinfo=UTC)))
    h.vault.add("bob.md", tagged("Macro swarm report", block_id="ms1"))

    # .cdx triggers early claim -> ● Running immediately, no bead_id stamped on .cdx.
    cdx_dir = h.setup_swarm(
        clan=clan, agent=f"{clan}.cdx", tribe=tribe, members=members
    )
    cdx_out = bind_step(
        "bob.md#^ms1",
        env=h.env,
        client=h.vault,  # type: ignore[arg-type]
        config=h.config,
        directory=h.directory,
        beads=h.beads,
        agents=h.agents,
        bind_bead=h.bind,
        out=io.StringIO(),
    )
    assert cdx_out["bound"] is True and cdx_out["origin"] == "dispatch"
    assert cdx_out["bead_id"] == "bob-cli-1"
    assert h.vault.note("bob-cli-1") == ("running", "")
    assert json.loads((cdx_dir / "agent_meta.json").read_text()).get("bead_id") is None

    # .final replays -> binds bead_id, gets keep-open instructions.
    final_dir = h.setup_swarm(
        clan=clan, agent=f"{clan}.final", tribe=tribe, members=members
    )
    final_out = bind_step(
        "bob.md#^ms1",
        env=h.env,
        client=h.vault,  # type: ignore[arg-type]
        config=h.config,
        directory=h.directory,
        beads=h.beads,
        agents=h.agents,
        bind_bead=h.bind,
        out=io.StringIO(),
    )
    assert final_out["origin"] == "dispatch"
    assert "__final.md" in final_out["prompt"]
    assert (
        json.loads((final_dir / "agent_meta.json").read_text())["bead_id"]
        == "bob-cli-1"
    )

    # .linker replays -> binds bead_id, gets publish instructions, closes bead.
    linker_dir = h.setup_swarm(
        clan=clan, agent=f"{clan}.linker", tribe=tribe, members=members
    )
    linker_out = bind_step(
        "bob.md#^ms1",
        env=h.env,
        client=h.vault,  # type: ignore[arg-type]
        config=h.config,
        directory=h.directory,
        beads=h.beads,
        agents=h.agents,
        bind_bead=h.bind,
        out=io.StringIO(),
    )
    assert "Publish canonical" in linker_out["prompt"]
    assert (
        json.loads((linker_dir / "agent_meta.json").read_text())["bead_id"]
        == "bob-cli-1"
    )

    report = ResearchReportFacts(
        artifact_id="mac01",
        ref="file:explicit:mac01",
        label="research:202612/macro/macro.md",
        agent_name=f"{clan}.linker",
    )
    h.beads.close_done(
        "bob-cli-1",
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Published canonical report",
            verify="Open macro.md",
            evidence=(report.ref, report.label),
        ),
    )
    clans = FakeResearchClan()
    clans.seed_clan(
        clan,
        lead_name=f"{clan}.final",
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        linker_name=f"{clan}.linker",
        linker=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=report,
    )
    clans.seed_report(f"{clan}.linker", report)
    with open_ledger(h.env, clock=h.clock) as ledger:
        Harvest(
            ledger=ledger,
            bob=h.vault,
            config=h.config,
            beads=h.beads,
            gates=FakeGates(),
            agents=h.agents,
            notifier=FakeNotifier(),
            research_clan=clans,
            support=EnforcementSupport(bead_return=True, host_completion=True),
            research_support=ResearchSupport(lookup_clan=True, lookup_report=True),
        ).run()
        assert ledger.request_for_bead("bob-cli-1").state is LedgerState.REVIEW  # type: ignore[union-attr]
    assert h.vault.note("bob-cli-1") == ("review", "")

    from bob_sase.bob_client import BobClient

    # Off-writer #bob(<locator>) degrades to origin: bind and settles via record_step.
    fake_bob = FakeBob(tmp_path / "offwriter-bob")
    fake_bob.modern()
    off_client = BobClient(str(fake_bob.path))
    off_art = tmp_path / "artifacts" / "20261218180000"
    off_art.mkdir(parents=True)
    (off_art / "agent_meta.json").write_text('{"name": "apollo-1"}', encoding="utf-8")
    off_env = {
        **h.env,
        "SASE_HOME": str(tmp_path / "offwriter-home"),
        "SASE_AGENT_NAME": "apollo-1",
        "SASE_ARTIFACTS_DIR": str(off_art),
    }
    h.agents.seed("apollo-1", artifacts_dir=off_art, is_live=True)

    h.vault.writer_ok = False
    h.vault.add("bob.md", tagged("Off-writer task", block_id="ow1"))
    orig_epic1 = ms._bind_epic1

    def _fallback_with_fake_bob(
        locator: str,
        facts: Any,
        vault: Path,
        env: dict[str, str],
        _client_arg: Any,
        *,
        mode: str = "auto",
        agents: Any = None,
    ) -> dict[str, Any]:
        return orig_epic1(
            locator, facts, vault, env, off_client, mode=mode, agents=agents
        )

    with patch.object(ms, "_bind_epic1", side_effect=_fallback_with_fake_bob):
        off_bind = bind_step(
            "bob.md#^ow1",
            env=off_env,
            client=h.vault,  # type: ignore[arg-type]
            config=h.config,
            directory=h.directory,
            beads=h.beads,
            agents=h.agents,
            bind_bead=h.bind,
            out=io.StringIO(),
        )
    assert off_bind["bound"] is True and off_bind["origin"] == "bind"
    rec = record_step(
        stem=off_bind["stem"],
        run=off_bind["run"],
        locator=off_bind["locator"],
        origin=off_bind["origin"],
        response=(
            "Done.\n```bob-return\noutcome: done\nsummary: Fixed off-writer\n"
            "verify: Check diff\nevidence:\n  - abc1234\n```\n"
        ),
        env=off_env,
        client=off_client,
        out=io.StringIO(),
    )
    assert rec["recorded"] is True and rec["state"] == "review"
