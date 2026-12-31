"""Task swarms from the ``#agent`` tag to the launch: settings, bead, gate, owner."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase import enforcement, harvest, reactions
from bob_sase.block_reservation import SWARM_CHANGED
from bob_sase.config import parse_config
from bob_sase.enforcement import EnforcementSupport
from bob_sase.health import collect
from bob_sase.ledger import LedgerState, Request, TaskSwarm
from bob_sase.sase_api import (
    FakeSaseBlockAnalyzer,
    FakeTaskSwarmPlanner,
    SaseBlockAnalysisFacts,
    SaseBlockAnalyzerImpl,
    TaskSwarmPlanFacts,
    TaskSwarmPlannerImpl,
    TaskSwarmSupport,
)
from bob_sase.sase_block import (
    PREVIEW_SWARM_BEAD_ID,
    SWARM_ENFORCEMENT_REQUIRED_CODE,
    SWARM_SUPPORT_UNAVAILABLE_CODE,
    SWARMS_NOT_ENABLED_CODE,
    decide_sase_block,
)
from fakes.fake_bob import FakeBob, FakeCli
from fakes.fake_vault import Task, present_block, tagged
from tests.test_claim import ClaimHarness
from tests.test_claim import Clock as AgentClock
from tests.test_launch_gate import BOB_CLI, GATE, Clock, Harness, _member
from tests.test_reactions import Harness as ReactionHarness
from tests.test_swarm_preview import (
    CHAIN_BLOCK,
    FORK_BLOCK,
    READY_ALL,
    RESEARCH_SWARM_BLOCK,
    _block_request,
    _chain_plan,
    _config,
    _fork_plan,
    _preview,
    _projects,
    _research_swarm_analyzer,
    needs_task_swarm_planner,
    pinned_sase_catalogs,
)

__all__ = ["pinned_sase_catalogs"]

S = LedgerState
READY = EnforcementSupport(True, True)
ON: dict[str, Any] = {"enforcement": {"enabled": True}, "swarms": {"enabled": True}}
PRINT = "a" * 64


@pytest.fixture(autouse=True)
def _enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(enforcement, "detect_enforcement_support", lambda **_kw: READY)


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    harness = Harness(tmp_path / "dispatch.sqlite", Clock())
    harness.block.update(ON)
    harness.analyzer = _analyzer()
    yield harness
    harness.ledger.close()


def _analyzer(
    plan: TaskSwarmPlanFacts | None = None, **facts: Any
) -> FakeSaseBlockAnalyzer:
    facts = {"fork_count": 1, "step_count": 1, "sets_model": True, **facts}
    return FakeSaseBlockAnalyzer(
        default=SaseBlockAnalysisFacts(**facts),
        swarm_planner=FakeTaskSwarmPlanner(default=plan or _fork_plan()),
    )


def _claim(h: Any, block: str = FORK_BLOCK, **task: Any) -> tuple[Task, Request]:
    h.intake(advance=0)
    (made,) = h.vault.add(
        "bob.md", tagged("Fix the cache", sase_block=present_block(block), **task)
    )
    h.intake()
    h.intake()
    h.draft_and_claim()
    (request,) = h.ledger.requests()
    assert request.state is S.CLAIMED
    return made, request


def _codes(
    config: dict[str, Any],
    *,
    plan: TaskSwarmPlanFacts | None = None,
    capabilities: Any = READY_ALL,
) -> list[str]:
    decision = decide_sase_block(
        _block_request(FORK_BLOCK),
        projects=_projects(),
        config=parse_config(config, source="test"),
        analyzer=_analyzer(plan),
        capabilities=capabilities,
    )
    assert (decision.resolved is None) == bool(decision.refusals)
    return [refusal.code for refusal in decision.refusals]


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


def test_a_swarm_block_needs_the_switch_and_enforcement() -> None:
    off = {"swarms": {"enabled": False}}
    assert _codes(off) == [SWARMS_NOT_ENABLED_CODE]
    assert _codes({"enforcement": {"enabled": True}, **off}) == [
        SWARMS_NOT_ENABLED_CODE
    ]
    assert _codes({}) == [SWARM_ENFORCEMENT_REQUIRED_CODE]
    assert _codes({"enforcement": {"enabled": True}}) == _codes(ON) == []
    lacking = replace(READY_ALL, enforcement=EnforcementSupport(False, True))
    assert _codes(ON, capabilities=lacking) == ["enforcement_support_unavailable"]


def test_a_planning_swarm_needs_plan_mode_and_is_large() -> None:
    plan = replace(_fork_plan(), plans=True)
    assert _codes(ON, plan=plan) == ["mode_disabled"]
    config = {**ON, "modes": {"plan": True}}
    assert _codes(config, plan=plan) == []

    analyzer = _analyzer(plan)
    decision = decide_sase_block(
        _block_request(FORK_BLOCK),
        projects=_projects(),
        config=parse_config(config, source="test"),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert decision.resolved is not None
    assert (decision.resolved.mode, decision.resolved.size) == ("plan", "large")
    planner = analyzer.swarm_planner
    assert isinstance(planner, FakeTaskSwarmPlanner)
    # The launch plans with the bead's size, so the checked swarm has to as well.
    assert [call.size for call in planner.calls] == [None, "large"]


@pytest.mark.parametrize("gap", [{"fingerprint": ""}, {"owner": None}])
def test_a_swarm_nobody_could_check_again_is_refused(gap: dict[str, Any]) -> None:
    plan = replace(_fork_plan(), **gap)
    assert _codes(ON, plan=plan) == [SWARM_SUPPORT_UNAVAILABLE_CODE]


@pytest.mark.parametrize("enabled", [False, True])
def test_neither_setting_changes_a_declared_research_swarm(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    report, text = _preview(
        monkeypatch,
        RESEARCH_SWARM_BLOCK,
        analyzer=_research_swarm_analyzer(),
        swarm_planner=FakeTaskSwarmPlanner(default=None),
        config=_config(swarms={"enabled": enabled, "ask_over": 0}),
    )
    assert "swarm" not in report and "asks first" not in text
    assert report["sase_block"]["mode"] == "research"
    assert (
        "sase block · research · medium · stores beads,research,agents · ✓ allowed"
    ) in text


def test_the_preview_shows_an_allowed_swarm_and_whether_it_asks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for ask_over, mark in ((3, ""), (2, " · asks first")):
        report, text = _preview(
            monkeypatch,
            FORK_BLOCK,
            analyzer=_analyzer(),
            swarm_planner=None,
            config=_config(swarms={"enabled": True, "ask_over": ask_over}),
        )
        assert f"  sase block · swarm · 3 agents{mark} · ✓ allowed\n" in text
        assert report["swarm"]["asks_first"] is bool(mark)
        assert report["swarm"]["refusal"] is None


def test_the_preview_shows_who_drafts_and_who_proposes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fork = _fork_plan()
    plan = replace(
        fork,
        plans=True,
        agents=tuple(
            replace(agent, drafts_plan=agent.name != "land") for agent in fork.agents
        ),
    )
    _report, text = _preview(
        monkeypatch,
        FORK_BLOCK,
        analyzer=_analyzer(plan),
        swarm_planner=None,
        config=_config(swarms={"enabled": True}),
    )
    assert "    1  opus    drafts a plan\n       sonnet  drafts a plan\n" in text
    assert "land ◆  waits for opus and sonnet, proposes a plan, returns the" in text


def test_a_private_task_is_refused_when_any_member_writes_publicly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One helper's research store is enough, whatever the other agents write to."""
    plan = replace(_fork_plan(), output_stores=("beads", "agents", "research"))
    for public, allowed in (((), True), (("research",), False)):
        report, _text = _preview(
            monkeypatch,
            FORK_BLOCK,
            analyzer=_analyzer(plan, output_stores=("beads", "agents")),
            swarm_planner=None,
            config=_config(swarms={"enabled": True}, allow_public=True),
            public=public,
        )
        direct = report["modes"]["direct"]
        assert "research" in report["sase_block"]["output_stores"]
        assert direct["visibility"] == ("private" if allowed else "public")

    private = _config(swarms={"enabled": True})
    report, _text = _preview(
        monkeypatch,
        FORK_BLOCK,
        analyzer=_analyzer(plan, output_stores=("beads", "agents")),
        swarm_planner=None,
        config=private,
        public=("research",),
    )
    assert report["modes"]["direct"]["allowed"] is False


def test_doctor_says_why_swarm_blocks_would_not_launch(fake_bob: FakeBob) -> None:
    fake_bob.modern()

    def check(block: dict[str, Any], *, ready: bool = True, plans: bool = True) -> Any:
        report = collect(
            parse_config(block, source="test"),
            support=EnforcementSupport(ready, ready),
            task_swarm_support=TaskSwarmSupport(plans),
        )
        (found,) = [item for item in report.checks if item.id == "swarms"]
        return found.status, found.summary

    assert check({"swarms": {"enabled": False}}) == ("ok", "swarm blocks are off")
    assert check({}) == ("ok", "swarm blocks need enforcement, which is off")
    assert check(ON, ready=False)[0] == "error"
    assert check(ON, plans=False) == (
        "error",
        "swarm blocks are on but this sase cannot plan them",
    )
    assert check(ON) == ("ok", "swarm blocks are on; more than 8 agents ask first")


# --------------------------------------------------------------------------- #
# The bead
# --------------------------------------------------------------------------- #


def test_the_bead_keeps_the_fingerprint_and_names_its_owner(h: Harness) -> None:
    _task, request = _claim(h)
    assert request.swarm == TaskSwarm(PRINT, owner="land", agents=3)
    assert (request.mode, request.lead_agent) == ("direct", "bob-cli-1.land")
    bead = h.beads.get("bob-cli-1")
    assert bead.fields["swarm_fingerprint"] == PRINT
    assert bead.description.count("Swarm delivery:") == 1
    rules = bead.description[bead.description.index("Swarm delivery:") :]
    assert "- This bead starts 3 agents. The one whose name ends in `.land`" in rules
    assert "never runs `sase bead return` or `sase bead close` on this bead." in rules
    # It comes before the rules it narrows.
    assert rules.index("Swarm delivery:") < rules.index("sase bead return <")


def test_a_question_is_answered_by_the_owner(h: Harness) -> None:
    from fakes.fake_vault import UNANSWERED

    _claim(h, question=dict(UNANSWERED))
    text = h.beads.get("bob-cli-1").description
    assert "never runs `sase bob answer` or `sase bead close` on this bead." in text
    assert "The swarm's owner (.land) runs it." in text


def test_a_one_agent_block_has_no_swarm(h: Harness) -> None:
    h.analyzer = FakeSaseBlockAnalyzer(default=SaseBlockAnalysisFacts())
    _task, request = _claim(h, "Fix it.\n")
    assert (request.swarm, request.swarm_owner, request.lead_agent) == (None,) * 3
    bead = h.beads.get("bob-cli-1")
    assert "swarm_fingerprint" not in bead.fields
    assert "Swarm delivery" not in bead.description


# --------------------------------------------------------------------------- #
# The same block, other agents
# --------------------------------------------------------------------------- #


def _other_swarm(h: Harness) -> None:
    h.analyzer = _analyzer(replace(_fork_plan(), fingerprint="f" * 64))


def test_a_changed_swarm_is_not_granted(h: Harness) -> None:
    _claim(h)
    h.ledger._set_launch_authority("approved")
    _other_swarm(h)
    assert h.gates_stage()["held"] == 1
    assert (h.request().state, h.request().reason) == (S.HELD, SWARM_CHANGED)
    assert h.admission.grants == {}


@pytest.mark.parametrize("drift", ["swarm", "bead"])
def test_a_changed_swarm_does_not_launch_from_its_gate(h: Harness, drift: str) -> None:
    _claim(h)
    assert h.gates_stage()["gated"] == 1
    if drift == "swarm":
        _other_swarm(h)
    else:
        h.beads.stores[BOB_CLI][0].fields["swarm_fingerprint"] = "f" * 64
    outcome = h.answer("launch")
    reason = SWARM_CHANGED if drift == "swarm" else "bead changed"
    assert (outcome.status, outcome.detail) == (
        "refused",
        f"nothing launched: bob-cli-1 held ({reason})",
    )
    assert h.launcher.submits == []


def test_an_unchanged_swarm_launches_from_its_gate(h: Harness) -> None:
    _claim(h)
    assert h.gates_stage()["gated"] == 1
    assert "swarm_agents" not in h.gates.specs[GATE]["payload"]
    # Only new requests ask because of a new limit.
    h.block["swarms"] = {"enabled": True, "ask_over": 1}
    assert h.answer("launch").status == "ok"
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]


def test_turning_swarms_off_stops_a_waiting_one(h: Harness) -> None:
    _claim(h)
    h.gates_stage()
    h.block["swarms"] = {"enabled": False}
    assert h.answer("launch").status == "refused"
    assert h.launcher.submits == []


def test_a_redo_plans_and_saves_the_swarm_again(tmp_path: Path) -> None:
    h = ReactionHarness(tmp_path / "dispatch.sqlite", Clock())  # type: ignore[arg-type]
    h.block.update(ON)
    h.analyzer = _analyzer()
    _task, claimed = _claim(h)
    first = h.to_review(claimed)
    h.analyzer = _analyzer(_chain_plan())
    h.vault.set_note_state(str(first.bead_id), "review")
    h.vault.set_change_request(str(first.bead_id), "chg-1", "Also test it")
    assert h.react()["redo_claimed"] == 1
    again = h.ledger.current_request(first.anchor)
    assert again is not None and again.generation == 2
    assert again.swarm == TaskSwarm("b" * 64, owner="s3", agents=3)
    assert again.lead_agent == f"{again.bead_id}.s3"
    assert h.beads.get(str(again.bead_id)).fields["swarm_fingerprint"] == "b" * 64
    h.ledger.close()


# --------------------------------------------------------------------------- #
# Size
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("authority", ["gate", "approved"])
def test_a_big_swarm_asks_by_itself_and_lists_its_agents(
    h: Harness, authority: str
) -> None:
    h.block["swarms"] = {"enabled": True, "ask_over": 2}
    _claim(h)
    h.ledger._set_launch_authority(authority)
    assert h.gates_stage()["gated"] == 1
    assert h.admission.grants == {}
    spec = h.gates.specs[GATE]
    assert spec["presentation"]["title"] == "Launch 3 agents for bob-cli-1?"
    notes = spec["presentation"]["notes"]
    assert notes[0] == "3 agents: opus, sonnet, land (owner)"
    assert notes[1].startswith("bob-cli-1 → ")
    assert spec["payload"]["swarm_agents"] == 3
    assert "Fix the cache." not in json.dumps(spec)
    assert h.answer("launch").status == "ok"
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]


def test_a_swarm_at_the_limit_is_granted_without_asking(h: Harness) -> None:
    h.block["swarms"] = {"enabled": True, "ask_over": 3}
    _task, request = _claim(h)
    h.ledger._set_launch_authority("approved")
    assert h.gates_stage()["granted"] == 1
    assert (BOB_CLI, request.request_id) in h.admission.grants
    assert h.gates.creates == []


def test_a_big_swarm_with_shell_text_shows_both_reasons(h: Harness) -> None:
    h.block["swarms"] = {"enabled": True, "ask_over": 2}
    h.analyzer = _analyzer(has_command_substitution=True)
    _claim(h, "%{%m:opus | %m:sonnet} Fix $(date).\n")
    assert h.gates_stage()["gated"] == 1
    spec = h.gates.specs[GATE]
    assert spec["presentation"]["title"] == "Confirm $(...) launch bob-cli-1?"
    assert spec["presentation"]["notes"][0] == "3 agents: opus, sonnet, land (owner)"
    assert spec["payload"]["requires_cmdsub_gate"] is True


def test_a_big_swarm_that_changed_never_reaches_its_gate(h: Harness) -> None:
    h.block["swarms"] = {"enabled": True, "ask_over": 2}
    _claim(h)
    _other_swarm(h)
    assert h.gates_stage()["held"] == 1
    assert h.request().reason == SWARM_CHANGED
    assert h.gates.creates == []


def test_a_size_gate_holds_one_task() -> None:
    from bob_sase.launch_gate import gate_spec

    big = _member("sase-x7", swarm_agents=("a", "b (owner)"))
    with pytest.raises(ValueError, match="must be individual"):
        gate_spec("gate-1", [big, _member("sase-x8")], command_script=str)


# --------------------------------------------------------------------------- #
# The owner
# --------------------------------------------------------------------------- #


def test_the_owner_is_found_by_its_name(h: Harness) -> None:
    _task, request = _claim(h)
    assert request.swarm_owner == "bob-cli-1.land"
    assert harvest._worker_agent_for(request) == "bob-cli-1.land"
    assert reactions._worker_agent_for(request) == "bob-cli-1.land"
    # Before the claim confirms the ID, the name comes from the plan.
    assert replace(request, lead_agent=None).swarm_owner == "bob-cli-1.land"


def test_the_owners_run_proves_the_launch(tmp_path: Path) -> None:
    """Its members run under other names, and no agent has the bead's own name."""
    h = ReactionHarness(tmp_path / "dispatch.sqlite", Clock())  # type: ignore[arg-type]
    h.block.update(ON)
    h.analyzer = _analyzer()
    _task, request = _claim(h)
    rid = request.request_id
    h.ledger.transition(rid, expect=S.CLAIMED, to=S.GATED, gate_request_id=GATE)
    h.ledger.transition(rid, expect=S.GATED, to=S.LAUNCHING)
    h.ledger.annotate(rid, expect=S.LAUNCHING, launch_submitted_at=h.clock.now)
    h.agents.seed("bob-cli-1.land", is_live=True)
    h.tick()
    launched = h.ledger.request(rid)
    assert launched is not None and launched.state is S.LAUNCHED
    assert launched.acknowledged and launched.lead_agent == "bob-cli-1.land"
    h.ledger.close()


def test_an_agent_that_takes_over_becomes_the_owner(h: Harness) -> None:
    _task, request = _claim(h)
    rid = request.request_id
    h.ledger.transition(rid, expect=S.CLAIMED, to=S.GATED, gate_request_id=GATE)
    for state, to in (
        (S.GATED, S.LAUNCHING),
        (S.LAUNCHING, S.LAUNCHED),
        (S.LAUNCHED, S.FAILED),
    ):
        h.ledger.transition(rid, expect=state, to=to)
    h.ledger.take_over(rid, worker_agent="coder-2", worker_run="run-2")
    taken = h.request()
    assert (taken.lead_agent, taken.swarm_owner) == ("coder-2", "coder-2")
    assert harvest._worker_agent_for(taken) == "coder-2"


def test_a_running_agent_cannot_claim_a_swarm_task(tmp_path: Path) -> None:
    h = ClaimHarness(tmp_path, AgentClock())
    h.block["swarms"] = {"enabled": True}
    h.vault.add(
        "bob.md",
        tagged("Mine", block_id="m1", sase_block=present_block(FORK_BLOCK)),
    )
    result = h.claim("bob.md#^m1", analyzer=_analyzer())
    assert (result.status, result.reason) == ("refused", "swarm_requires_launch")
    assert "Fix the cache." not in f"{result.message} {result.hint}"
    h.assert_zero_mutations()


@pytest.mark.usefixtures("use_config")
def test_only_the_owner_answers_a_question(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bob_sase.cli import main

    fake_bob.modern()
    monkeypatch.setattr(
        "bob_sase.answer.swarm_owner_refusal",
        lambda bead_id, **_kw: f"{bead_id}.land owns {bead_id}",
    )
    assert main(["answer", "sase-q1", "Forty-two."], prog="sase bob") == 2
    err = capsys.readouterr().err
    assert "sase-q1.land owns sase-q1" in err
    assert "report your answer to the owner instead" in err
    argv = ["answer", "-f", "json", "sase-q1", "Forty-two."]
    assert main(argv, prog="sase bob") == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not_the_owner"
    # Nothing was written: neither the task's answer nor the bead's return.
    assert fake_bob.argvs() == [] and fake_sase.argvs() == []


# --------------------------------------------------------------------------- #
# The installed sase
# --------------------------------------------------------------------------- #


@pytest.mark.contract
@needs_task_swarm_planner
@pytest.mark.parametrize(
    "block",
    [FORK_BLOCK, CHAIN_BLOCK, f"#plan\n{FORK_BLOCK}"],
    ids=["fork", "chain", "plan"],
)
def test_the_saved_fingerprint_is_the_one_sase_compares_at_the_launch(
    pinned_sase_catalogs: Callable[..., None], block: str
) -> None:
    """The draft plans before the bead has an ID, and the launch plans after."""
    pinned_sase_catalogs(plan="Propose a plan.")
    decision = decide_sase_block(
        _block_request(block),
        projects=_projects(),
        config=parse_config({**ON, "modes": {"plan": True}}, source="test"),
        analyzer=SaseBlockAnalyzerImpl(),
        capabilities=READY_ALL,
    )
    assert decision.refusals == () and decision.resolved is not None
    assert decision.swarm is not None
    assert decision.swarm.bead_id == PREVIEW_SWARM_BEAD_ID
    launched = TaskSwarmPlannerImpl().plan(
        block,
        bead_id="bob-cli-7",
        project="gh_bobs-org__bob-cli",
        size=decision.resolved.size,
    )
    assert launched is not None and launched.refusal is None
    assert len(launched.fingerprint) == 64
    assert launched.fingerprint == decision.swarm.fingerprint
    assert launched.owner_name == decision.swarm.owner_name
