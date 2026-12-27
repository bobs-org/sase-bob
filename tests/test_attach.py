"""Claim a run on a named bead, from a tag or an agent that's already running."""

from __future__ import annotations

from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from bob_sase import sase_api
from bob_sase.draft import run_claim, run_draft
from bob_sase.intake import run_intake
from bob_sase.ledger import LedgerState as S
from bob_sase.macro_steps import bind_step
from bob_sase.sase_api import WorksOn
from fakes.fake_vault import present_block, tagged
from tests.test_claim import ClaimHarness
from tests.test_claim import Clock as AgentClock
from tests.test_for_bead import BOB_CLI, _analyzer, _bead, _beads, _call, _swarm
from tests.test_launch_gate import Clock, Harness
from tests.test_machine_routing import _pair

TARGET = "bob-cli-lk"
RUN = "bob-cli-2"
WORK = WorksOn(TARGET, "when_done")
READ = f'sase bead read {TARGET} -r "<why>"'


@pytest.fixture(autouse=True)
def _support(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sase_api, "bead_attach_available", lambda: True)
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda _id: frozenset({BOB_CLI}))


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    h = Harness(tmp_path / "dispatch.sqlite", Clock())
    h.beads = _beads(_bead(TARGET), project=BOB_CLI)
    h.analyzer = _analyzer(_call(TARGET))
    yield h
    h.ledger.close()


def _world(h: Harness) -> dict[str, Any]:
    return {
        "ledger": h.ledger,
        "bob": h.vault,
        "directory": h.directory,
        "config": h.config,
        "beads": h.beads,
        "analyzer": h.analyzer,
    }


def _task(title: str, **kw: Any) -> Any:
    return tagged(title, sase_block=present_block(f"#for:{TARGET}\n"), **kw)


def _reserve(h: Harness, *tasks: Any) -> None:
    run_intake(**_world(h))
    h.vault.add("bob.md", *(tasks or [_task("Fix it")]))
    for _ in range(2):
        h.clock.advance(seconds=65)
        run_intake(**_world(h))
    assert h.ledger.requests(S.RESERVED)


def test_two_tasks_in_one_tick_wait_without_timing_out(h: Harness) -> None:
    _reserve(h, _task("First"), _task("Second"))
    h.draft_and_claim()
    (winner,) = h.ledger.requests(S.CLAIMED)
    (loser,) = h.ledger.requests(S.DRAFTED)
    target = h.beads.get(TARGET)
    assert target.dependencies == [(TARGET, winner.bead_id)]
    waiting = h.vault.resolve(loser.anchor)[1]
    assert waiting.mode == "agent" and waiting.links == []
    assert f"{winner.bead_id} is already working on {TARGET}" in (waiting.row or "")
    h.clock.advance(days=2)
    h.draft_and_claim()
    h.gates_stage()
    assert h.ledger.requests(S.DRAFTED) == (loser,)
    target.status = "closed"
    h.draft_and_claim()
    assert f"{TARGET} is already closed" in (waiting.row or "")
    assert waiting.mode == "agent"
    target.status = "ready"
    h.beads.close(BOB_CLI, winner.bead_id, reason="canceled")
    h.draft_and_claim()
    assert waiting.row is None and waiting.mode is None
    assert h.request(loser.bead_id).state is S.CLAIMED
    assert target.dependencies[-1] == (TARGET, loser.bead_id)


@pytest.mark.parametrize("first", [0, 1])
def test_two_hosts_can_draft_but_only_one_claims(
    tmp_path: Path, h: Harness, first: int
) -> None:
    second = Harness(tmp_path / "apollo.sqlite", Clock())
    try:
        h.vault, second.vault = _pair()
        second.beads, second.analyzer = h.beads, h.analyzer
        hosts = h, second
        for host in hosts:
            run_intake(**_world(host))
        h.vault.add("bob.md", _task("A"), _task("B", machine="apollo"))
        for host in hosts:
            for _ in range(2):
                host.clock.advance(seconds=65)
                host.vault.synced_at = host.clock()
                run_intake(**_world(host))
            assert run_draft(**_world(host))["drafted"] == 1
        assert run_claim(**_world(hosts[first]))["claimed"] == 1
        assert run_claim(**_world(hosts[1 - first])).get("claimed", 0) == 0
        assert len(h.vault.claims) == 1
        assert h.beads.get(TARGET).dependencies == [
            (TARGET, next(iter(h.vault.claims)))
        ]
    finally:
        second.ledger.close()


def test_an_unpublished_draft_then_an_unpublished_dependency(h: Harness) -> None:
    _reserve(h)
    h.beads.published = False
    h.draft_and_claim()
    assert not h.vault.claims and not h.beads.get(TARGET).dependencies
    h.beads.published = True
    assert run_draft(**_world(h))["adopted"] == 1
    h.beads.published = False
    assert run_claim(**_world(h))["deferred"] == 1
    assert not h.vault.claims
    h.beads.published = True
    h.draft_and_claim()
    assert h.request(RUN).state is S.CLAIMED
    assert h.beads.get(TARGET).dependencies == [(TARGET, RUN)]


@pytest.mark.parametrize(
    "wrong", [None, WorksOn(TARGET, "never"), WorksOn("bob-cli-x", "when_done")]
)
def test_a_crash_draft_must_match_its_whole_link(
    h: Harness, wrong: WorksOn | None
) -> None:
    _reserve(h)
    h.beads.crash_after_create = True
    run_draft(**_world(h))
    h.beads.get(RUN).works_on = wrong
    h.draft_and_claim()
    assert h.ledger.requests(S.HELD)
    assert not h.vault.claims and not h.beads.get(TARGET).dependencies


def test_a_crash_after_bind_replays_the_same_win(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reserve(h)
    claim = h.vault.claim

    def crash(**kwargs: Any) -> None:
        claim(**kwargs)
        raise RuntimeError("interrupted after bind")

    with (
        monkeypatch.context() as patch,
        pytest.raises(RuntimeError, match="interrupted"),
    ):
        patch.setattr(h.vault, "claim", crash)
        h.draft_and_claim()
    assert h.request(RUN).state is S.DRAFTED
    h.draft_and_claim()
    assert h.request(RUN).state is S.CLAIMED
    assert h.task().pickups == 1
    assert h.beads.get(TARGET).dependencies == [(TARGET, RUN)]


@pytest.mark.parametrize("change", ["closed", "removed", "other"])
def test_launch_checks_our_own_dependency_only(h: Harness, change: str) -> None:
    _reserve(h)
    h.draft_and_claim()
    run = h.beads.get(RUN)
    assert run.works_on == WORK and READ in run.description
    assert "return `partial`" in run.description
    target = h.beads.get(TARGET)
    if change == "closed":
        target.status = "closed"
    elif change == "removed":
        target.dependencies.clear()
    else:
        target.dependencies.append((TARGET, "bob-cli-other"))
        h.beads.stores[BOB_CLI].append(
            _bead("bob-cli-other", task_type="bob", works_on=WORK)
        )
    h.gates_stage()
    (gate,) = h.gates.pending()
    h.answer("launch", gate)
    if change == "other":
        assert h.launcher.submits == [(BOB_CLI, RUN)]
    else:
        assert h.launcher.submits == []
        assert h.request(RUN).state is S.HELD


def test_an_abandoned_waiter_never_goes_to_triage(h: Harness) -> None:
    _reserve(h)
    h.beads.get(TARGET).status = "closed"
    h.draft_and_claim()
    h.task().mode = None
    h.draft_and_claim()
    h.gates_stage()
    assert h.task().row is None
    assert h.request(RUN).state is S.DROPPED
    assert h.beads.get(RUN).resolution == "canceled"
    assert not h.vault.claims


@pytest.fixture
def agent(tmp_path: Path) -> ClaimHarness:
    h = ClaimHarness(tmp_path, AgentClock())
    h.vault.add("bob.md", _task("Fix it", block_id="test"))
    h.beads = _beads(_bead(TARGET), project=BOB_CLI)
    return h


@pytest.mark.parametrize("dry", [False, True])
def test_manual_claim_refuses_a_taken_bead_before_reserving(
    agent: ClaimHarness, dry: bool
) -> None:
    agent.beads.get(TARGET).dependencies.append((TARGET, "bob-cli-other"))
    agent.beads.stores[BOB_CLI].append(
        _bead("bob-cli-other", task_type="bob", works_on=WORK)
    )
    result = agent.claim("bob.md#^test", dry_run=dry, analyzer=_analyzer(_call(TARGET)))
    assert result.status == "refused" and result.reason == "for_taken"
    assert not agent.vault.writes() and not agent.beads.calls
    assert not agent.sase_home.exists()


@pytest.mark.parametrize("enforced", [False, True])
def test_macro_attaches_even_without_return_enforcement(
    agent: ClaimHarness, enforced: bool
) -> None:
    agent.block["enforcement"]["enabled"] = enforced
    result = bind_step(
        "bob.md#^test",
        env=agent.env,
        client=agent.vault,
        config=agent.config,
        directory=agent.directory,
        beads=agent.beads,
        agents=agent.agents,
        bind_bead=agent.bind,
        out=StringIO(),
    )
    assert result["bound"] and result["origin"] == "dispatch", result
    assert agent.beads.get(TARGET).dependencies == [(TARGET, RUN)]
    assert READ in result["prompt"]
    assert agent.read_meta()["bead_id"] == RUN


def test_every_swarm_member_reads_the_same_named_bead(agent: ClaimHarness) -> None:
    analyzer = _analyzer(_call(TARGET), _swarm(plan=False))
    for role in ["cdx", "final"]:
        agent.setup_swarm(agent=f"research.s1.{role}")
        result = agent.claim("bob.md#^test", source="macro", analyzer=analyzer)
        assert result.status in ("attached", "already_attached"), result
        assert READ in (result.delivery_instructions or "")
        assert "stays open" in (result.delivery_instructions or "")
    run = agent.beads.get(RUN)
    assert run.works_on == WorksOn(TARGET, "never")
    assert READ in run.description and "stays open" in run.description


def test_a_lost_manual_race_cancels_the_unbound_draft(
    agent: ClaimHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = agent.beads.attach

    def race(*args: Any) -> Any:
        agent.beads.get(TARGET).status = "in_progress"
        return original(*args)

    monkeypatch.setattr(agent.beads, "attach", race)
    result = agent.claim("bob.md#^test", analyzer=_analyzer(_call(TARGET)))
    assert result.status == "refused" and result.reason == "for_in_progress"
    assert agent.beads.get(RUN).resolution == "canceled"
    assert not agent.vault.claims and "bead_id" not in agent.read_meta()


def test_a_macro_cannot_fall_back_to_an_unattached_task(agent: ClaimHarness) -> None:
    agent.beads.get(TARGET).status = "in_progress"
    result = bind_step(
        "bob.md#^test",
        env=agent.env,
        client=agent.vault,
        config=agent.config,
        directory=agent.directory,
        beads=agent.beads,
        agents=agent.agents,
        bind_bead=agent.bind,
        out=StringIO(),
    )
    assert not result["bound"] and not agent.vault.claims
    assert "Do not start" in result["prompt"] and "Fix it" not in result["prompt"]


def test_a_held_unclaimed_run_is_canceled_at_revocation(h: Harness) -> None:
    _reserve(h)
    run_draft(**_world(h))
    request = h.request(RUN)
    h.ledger.transition(
        request.request_id, expect=S.DRAFTED, to=S.HELD, reason="changed"
    )
    h.gates_stage(advance=48 * 3600)
    assert h.request(RUN).state is S.DROPPED
    assert h.beads.get(RUN).resolution == "canceled"


def test_keep_is_stamped_before_claim_and_the_owner_reads_it(
    agent: ClaimHarness,
) -> None:
    agent.vault.task("bob.md").sase_block = present_block(f"#for({TARGET}, keep=true)")
    got = agent.claim("bob.md#^test", analyzer=_analyzer(_call(TARGET, keep="true")))
    assert got.status == "attached"
    run = agent.beads.get(RUN)
    assert run.works_on == WorksOn(TARGET, "never")
    assert "stays open" in run.description
    assert "stays open" in (got.delivery_instructions or "")
    assert agent.beads.get(TARGET).dependencies == [(TARGET, RUN)]


def test_redo_with_a_new_target_cannot_skip_attachment(tmp_path: Path) -> None:
    from tests.test_reactions import Harness as ReactionHarness

    h = ReactionHarness(tmp_path / "redo.sqlite", Clock())
    try:
        prior = h.to_review(h.claim_one())
        assert prior.bead_id
        h.vault.set_note_state(prior.bead_id, "review")
        h.vault.set_change_request(prior.bead_id, "change-1", "Address the bug too")
        h.beads.stores[BOB_CLI].append(_bead(TARGET))
        h.vault.task("bob.md").sase_block = present_block(f"#for:{TARGET}")
        h.analyzer = _analyzer(_call(TARGET))
        assert h.react()["redo_claimed"] == 1
        (current,) = h.ledger.requests(S.CLAIMED)
        assert h.beads.get(current.bead_id).works_on == WORK
        assert h.beads.get(TARGET).dependencies == [(TARGET, current.bead_id)]
    finally:
        h.ledger.close()
