"""Swarm block preview, scan, older-sase fallback, and snapshot tests."""

from __future__ import annotations

import copy
import io
import json
from collections.abc import Callable
from typing import Any

import pytest

import bob_sase.commands as commands
import bob_sase.config as config_module
import bob_sase.enforcement as enforcement
from bob_sase import sase_api
from bob_sase.config import parse_config
from bob_sase.enforcement import (
    EnforcementSupport,
    ModeCapabilities,
    PlanSupport,
    ResearchSupport,
)
from bob_sase.intake import _CAPABILITY_REFUSALS, refusal_row
from bob_sase.models import AgentRequest
from bob_sase.sase_api import (
    FakeSaseBlockAnalyzer,
    FakeTaskSwarmPlanner,
    SaseBlockAnalysisDiagnostic,
    SaseBlockAnalysisFacts,
    SaseBlockAnalyzerImpl,
    SaseBlockDirectiveFacts,
    SaseBlockMacroFacts,
    SaseBlockTaskDispatchFacts,
    TaskSwarmAgentFacts,
    TaskSwarmPlanFacts,
    TaskSwarmPlannerImpl,
    TaskSwarmRefusalFacts,
)
from bob_sase.sase_block import (
    PREVIEW_SWARM_BEAD_ID,
    SWARM_SUPPORT_UNAVAILABLE_CODE,
    SWARM_SUPPORT_UNAVAILABLE_MESSAGE,
    SWARMS_NOT_ENABLED_CODE,
    SWARMS_NOT_ENABLED_MESSAGE,
    decide_sase_block,
)
from bob_sase.sase_client import SaseProject, SaseRepo
from bob_sase.scan import Refusal, StoreVisibility, classify, scan
from bob_sase.visibility import VisibilityResolver
from fakes.fake_bob import fixture_json, v2_envelope, v3_envelope
from fakes.fake_vault import present_block
from fakes.sase_data import project_row, repo_row

PREVIEW_KEY = "gh_bobs-org__bob-cli"
PRIVATE = StoreVisibility("bobs-org/bob-cli--beads", "private", "metadata")
READY_ALL = ModeCapabilities(
    enforcement=EnforcementSupport(True, True),
    plan=PlanSupport(True),
    research=ResearchSupport(True, True),
    research_swarm_macro=True,
)
needs_task_swarm_planner = pytest.mark.skipif(
    not sase_api.detect_task_swarm_support().ready,
    reason="installed sase lacks plan_task_swarm",
)

FORK_BLOCK = "%{%m:opus | %m:sonnet} Fix the cache.\n"
CHAIN_BLOCK = "Research.\n---\n%wait\nBuild.\n---\n%wait\nReview.\n"
LOOSE_END_BLOCK = "%id:research R\n---\n%id:build %wait:research\nB\n---\n%id:audit A\n"
NAMED_FORK_AND_AUDIT_BLOCK = (
    "%id:impl %{%m:opus | %m:sonnet} Fix.\n---\n%m:haiku\nAudit.\n"
)
RESEARCH_SWARM_BLOCK = "#research_swarm Check docs\n"


def _projects() -> list[SaseProject]:
    return [
        SaseProject.from_json(project_row(PREVIEW_KEY, "bob-cli"), "p[0]"),
        SaseProject.from_json(project_row("gh_bbugyi200__dev", "dev"), "p[1]"),
    ]


def _resolver(*, public: tuple[str, ...] = ()) -> VisibilityResolver:
    rows: list[dict[str, Any]] = []
    for name in ("primary", "beads", "plans", "research", "agents"):
        rows.append(
            repo_row(
                "bob-cli",
                PREVIEW_KEY,
                name=name,
                kind="primary" if name == "primary" else "sidecar",
                visibility="public" if name in public else "private",
            )
        )
    return VisibilityResolver(
        [SaseRepo.from_json(row, f"r[{i}]") for i, row in enumerate(rows)],
        gh_bin="bob-sase-test-no-gh",
    )


def _block_request(text: str, **changes: Any) -> AgentRequest:
    data = copy.deepcopy(
        v2_envelope(fixture_json("agents_requests.json"))["requests"][0]
    )
    data.update(changes)
    data["sase_block"] = present_block(text)
    return AgentRequest.from_json(data)


def _config(**changes: Any) -> Any:
    base: dict[str, Any] = {
        # Most snapshots here show what a machine with swarms turned off says.
        "swarms": {"enabled": False},
        "enforcement": {"enabled": True},
        "modes": {"plan": True, "research": True},
    }
    base.update(changes)
    return parse_config(base, source="test")


def _preview(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    *,
    analyzer: Any,
    swarm_planner: Any,
    config: Any | None = None,
    public: tuple[str, ...] = (),
) -> tuple[dict[str, Any], str]:
    monkeypatch.setattr(
        enforcement, "detect_mode_capabilities", lambda **_kwargs: READY_ALL
    )
    report = commands._preview_request(
        _block_request(text),
        _projects(),
        _resolver(public=public),
        config or _config(),
        analyzer=analyzer,
        swarm_planner=swarm_planner,
    )
    out = io.StringIO()
    commands._print_preview(report, (), out)
    return report, out.getvalue()


def _fork_plan(bead_id: str = PREVIEW_SWARM_BEAD_ID) -> TaskSwarmPlanFacts:
    return TaskSwarmPlanFacts(
        bead_id=bead_id,
        agents=(
            TaskSwarmAgentFacts(
                name="opus",
                full_name=f"{bead_id}.opus",
                step=1,
                model="opus",
                saves_diff=True,
            ),
            TaskSwarmAgentFacts(
                name="sonnet",
                full_name=f"{bead_id}.sonnet",
                step=1,
                model="sonnet",
                saves_diff=True,
            ),
            TaskSwarmAgentFacts(
                name="land",
                full_name=f"{bead_id}.land",
                step=2,
                model=None,
                waits_for=(f"{bead_id}.opus", f"{bead_id}.sonnet"),
            ),
        ),
        owner=f"{bead_id}.land",
        owner_added=True,
        output_stores=("beads", "agents", "primary"),
        fingerprint="a" * 64,
    )


def _chain_plan(bead_id: str = PREVIEW_SWARM_BEAD_ID) -> TaskSwarmPlanFacts:
    return TaskSwarmPlanFacts(
        bead_id=bead_id,
        agents=(
            TaskSwarmAgentFacts(name="s1", full_name=f"{bead_id}.s1", step=1),
            TaskSwarmAgentFacts(
                name="s2",
                full_name=f"{bead_id}.s2",
                step=2,
                waits_for=(f"{bead_id}.s1",),
            ),
            TaskSwarmAgentFacts(
                name="s3",
                full_name=f"{bead_id}.s3",
                step=3,
                waits_for=(f"{bead_id}.s2",),
            ),
        ),
        owner=f"{bead_id}.s3",
        owner_added=False,
        output_stores=("beads", "agents", "primary"),
        fingerprint="b" * 64,
    )


def _loose_end_plan(bead_id: str = PREVIEW_SWARM_BEAD_ID) -> TaskSwarmPlanFacts:
    return TaskSwarmPlanFacts(
        bead_id=bead_id,
        agents=(
            TaskSwarmAgentFacts(
                name="research", full_name=f"{bead_id}.research", step=1
            ),
            TaskSwarmAgentFacts(
                name="build",
                full_name=f"{bead_id}.build",
                step=2,
                waits_for=(f"{bead_id}.research",),
            ),
            TaskSwarmAgentFacts(name="audit", full_name=f"{bead_id}.audit", step=3),
            TaskSwarmAgentFacts(
                name="land",
                full_name=f"{bead_id}.land",
                step=4,
                waits_for=(f"{bead_id}.build", f"{bead_id}.audit"),
            ),
        ),
        owner=f"{bead_id}.land",
        owner_added=True,
        output_stores=("beads", "agents", "primary"),
        fingerprint="c" * 64,
    )


def _named_fork_and_audit_plan(
    bead_id: str = PREVIEW_SWARM_BEAD_ID,
) -> TaskSwarmPlanFacts:
    return TaskSwarmPlanFacts(
        bead_id=bead_id,
        agents=(
            TaskSwarmAgentFacts(
                name="impl.opus",
                full_name=f"{bead_id}.impl.opus",
                step=1,
                model="opus",
                saves_diff=True,
            ),
            TaskSwarmAgentFacts(
                name="impl.sonnet",
                full_name=f"{bead_id}.impl.sonnet",
                step=1,
                model="sonnet",
                saves_diff=True,
            ),
            TaskSwarmAgentFacts(
                name="s2",
                full_name=f"{bead_id}.s2",
                step=2,
                model="haiku",
            ),
            TaskSwarmAgentFacts(
                name="land",
                full_name=f"{bead_id}.land",
                step=3,
                waits_for=(
                    f"{bead_id}.impl.opus",
                    f"{bead_id}.impl.sonnet",
                    f"{bead_id}.s2",
                ),
            ),
        ),
        owner=f"{bead_id}.land",
        owner_added=True,
        output_stores=("beads", "agents", "primary"),
        fingerprint="d" * 64,
    )


def _research_swarm_analyzer(text: str = RESEARCH_SWARM_BLOCK) -> FakeSaseBlockAnalyzer:
    macro = SaseBlockMacroFacts(
        name="#research_swarm",
        is_dispatch=True,
        plan_requested=False,
        linker_requested=False,
        resolved_name="#research_swarm",
        task_dispatch=SaseBlockTaskDispatchFacts(
            delivery_kind="research",
            output_stores=("beads", "research", "agents"),
        ),
    )
    return FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                macros=(macro,),
                plan_requested=False,
                linker_requested=False,
                output_stores=("beads", "research", "agents"),
            )
        },
    )


# --------------------------------------------------------------------------- #
# Snapshots: fork, chain, loose end, model column, undeclared macro, research
# --------------------------------------------------------------------------- #


def test_preview_snapshot_fork(monkeypatch: pytest.MonkeyPatch) -> None:
    analyzer = FakeSaseBlockAnalyzer(
        default=SaseBlockAnalysisFacts(fork_count=1, step_count=1, sets_model=True)
    )
    planner = FakeTaskSwarmPlanner(results={FORK_BLOCK: _fork_plan()})
    report, text = _preview(
        monkeypatch, FORK_BLOCK, analyzer=analyzer, swarm_planner=planner
    )

    assert text == (
        "→ bob-cli 🔒\n"
        "  via sase_project from bob\n"
        "  sase block · swarm · 3 agents\n"
        "    1  opus    saves a diff\n"
        "       sonnet  saves a diff\n"
        "    2  land ◆  waits for opus and sonnet, commits, returns the task\n"
        "  ◆ added by SASE, because 2 agents finish last\n"
        "  ✗ refused · swarm blocks are disabled in bob_sase.swarms\n"
        "  recipe controls model\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · large · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
    )
    assert report["swarm"] == {
        "agent_count": 3,
        "steps": [
            {
                "step": 1,
                "agents": [
                    {
                        "name": "opus",
                        "model": "opus",
                        "waits_for": [],
                        "saves_diff": True,
                        "drafts_plan": False,
                    },
                    {
                        "name": "sonnet",
                        "model": "sonnet",
                        "waits_for": [],
                        "saves_diff": True,
                        "drafts_plan": False,
                    },
                ],
            },
            {
                "step": 2,
                "agents": [
                    {
                        "name": "land",
                        "model": None,
                        "waits_for": ["opus", "sonnet"],
                        "saves_diff": False,
                        "drafts_plan": False,
                    }
                ],
            },
        ],
        "owner": "land",
        "owner_added": True,
        "plans": False,
        "asks_first": False,
        "refusal": {
            "code": SWARMS_NOT_ENABLED_CODE,
            "message": SWARMS_NOT_ENABLED_MESSAGE,
        },
    }
    # Existing preview keys stay intact.
    assert report["sase_block"]["present"] is True
    assert report["sase_block"]["mode"] == "direct"
    assert report["sase_block"]["size"] == "medium"
    assert report["sase_block"]["output_stores"] == ["beads", "agents", "primary"]
    assert report["model"] == {"source": "recipe", "value": None}
    assert PREVIEW_KEY not in text + json.dumps(report)
    assert "Fix the cache." not in text + json.dumps(report)


def test_preview_snapshot_allowed_layout_matches_what_you_will_see(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When allowed (once launch enables swarms), header ends with ✓ allowed."""
    analyzer = FakeSaseBlockAnalyzer(
        default=SaseBlockAnalysisFacts(
            fork_count=1,
            step_count=1,
            sets_model=True,
            has_command_substitution=True,
        )
    )
    planner = FakeTaskSwarmPlanner(results={FORK_BLOCK: _fork_plan()})
    report, _ = _preview(
        monkeypatch, FORK_BLOCK, analyzer=analyzer, swarm_planner=planner
    )
    allowed_report = copy.deepcopy(report)
    allowed_report["modes"]["direct"]["allowed"] = True
    allowed_report["modes"]["direct"]["refusal"] = None
    allowed_report["swarm"]["refusal"] = None
    out = io.StringIO()
    commands._print_preview(allowed_report, (), out)
    lines = out.getvalue().splitlines()
    assert lines[2:7] == [
        "  sase block · swarm · 3 agents · $(...) gate · ✓ allowed",
        "    1  opus    saves a diff",
        "       sonnet  saves a diff",
        "    2  land ◆  waits for opus and sonnet, commits, returns the task",
        "  ◆ added by SASE, because 2 agents finish last",
    ]
    assert "  ✗ refused" not in out.getvalue()


def test_preview_snapshot_chain_omits_added_mark_and_legend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    analyzer = FakeSaseBlockAnalyzer(default=SaseBlockAnalysisFacts(step_count=3))
    planner = FakeTaskSwarmPlanner(results={CHAIN_BLOCK: _chain_plan()})
    report, text = _preview(
        monkeypatch, CHAIN_BLOCK, analyzer=analyzer, swarm_planner=planner
    )

    assert text == (
        "→ bob-cli 🔒\n"
        "  via sase_project from bob\n"
        "  sase block · swarm · 3 agents\n"
        "    1  s1\n"
        "    2  s2  waits for s1\n"
        "    3  s3  waits for s2, returns the task\n"
        "  ✗ refused · swarm blocks are disabled in bob_sase.swarms\n"
        "  model @medium (by size)\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · large · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
    )
    assert "◆" not in text
    assert report["swarm"]["owner"] == "s3"
    assert report["swarm"]["owner_added"] is False
    assert report["swarm"]["agent_count"] == 3


def test_preview_snapshot_loose_end(monkeypatch: pytest.MonkeyPatch) -> None:
    analyzer = FakeSaseBlockAnalyzer(default=SaseBlockAnalysisFacts(step_count=3))
    planner = FakeTaskSwarmPlanner(results={LOOSE_END_BLOCK: _loose_end_plan()})
    report, text = _preview(
        monkeypatch, LOOSE_END_BLOCK, analyzer=analyzer, swarm_planner=planner
    )

    assert text == (
        "→ bob-cli 🔒\n"
        "  via sase_project from bob\n"
        "  sase block · swarm · 4 agents\n"
        "    1  research\n"
        "    2  build     waits for research\n"
        "    3  audit\n"
        "    4  land ◆    waits for build and audit, returns the task\n"
        "  ◆ added by SASE, because 2 agents finish last\n"
        "  ✗ refused · swarm blocks are disabled in bob_sase.swarms\n"
        "  model @medium (by size)\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · large · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
    )
    assert report["swarm"]["agent_count"] == 4
    assert report["swarm"]["owner"] == "land"
    assert report["swarm"]["owner_added"] is True


def test_preview_snapshot_shows_model_only_when_it_differs_from_agent_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    analyzer = FakeSaseBlockAnalyzer(
        default=SaseBlockAnalysisFacts(step_count=2, fork_count=1, sets_model=True)
    )
    planner = FakeTaskSwarmPlanner(
        results={NAMED_FORK_AND_AUDIT_BLOCK: _named_fork_and_audit_plan()}
    )
    report, text = _preview(
        monkeypatch,
        NAMED_FORK_AND_AUDIT_BLOCK,
        analyzer=analyzer,
        swarm_planner=planner,
    )

    assert text == (
        "→ bob-cli 🔒\n"
        "  via sase_project from bob\n"
        "  sase block · swarm · 4 agents\n"
        "    1  impl.opus           saves a diff\n"
        "       impl.sonnet         saves a diff\n"
        "    2  s2           haiku\n"
        "    3  land ◆              waits for impl.opus, impl.sonnet and s2, "
        "commits, returns the task\n"
        "  ◆ added by SASE, because 3 agents finish last\n"
        "  ✗ refused · swarm blocks are disabled in bob_sase.swarms\n"
        "  recipe controls model\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · large · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
    )
    assert report["swarm"]["steps"][1]["agents"] == [
        {
            "name": "s2",
            "model": "haiku",
            "waits_for": [],
            "saves_diff": False,
            "drafts_plan": False,
        }
    ]


def test_preview_snapshot_undeclared_macro_swarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    block = "#three_phase(login)\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={block: SaseBlockAnalysisFacts(step_count=1)},
        results={block: SaseBlockAnalysisFacts(step_count=3)},
    )
    planner = FakeTaskSwarmPlanner(results={block: _chain_plan()})
    report, text = _preview(
        monkeypatch, block, analyzer=analyzer, swarm_planner=planner
    )

    assert text == (
        "→ bob-cli 🔒\n"
        "  via sase_project from bob\n"
        "  sase block · swarm · 3 agents\n"
        "    1  s1\n"
        "    2  s2  waits for s1\n"
        "    3  s3  waits for s2, returns the task\n"
        "  ✗ refused · swarm blocks are disabled in bob_sase.swarms\n"
        "  model @medium (by size)\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · large · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
        f"  #agent · medium · private · ✗ refused · {SWARMS_NOT_ENABLED_MESSAGE}\n"
    )
    assert report["swarm"]["agent_count"] == 3
    assert report["swarm"]["owner"] == "s3"
    assert report["swarm"]["owner_added"] is False


def test_preview_snapshot_research_swarm_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planner = FakeTaskSwarmPlanner(default=None)
    report, text = _preview(
        monkeypatch,
        RESEARCH_SWARM_BLOCK,
        analyzer=_research_swarm_analyzer(),
        swarm_planner=planner,
    )

    assert "swarm" not in report
    assert text == (
        "→ bob-cli 🔒\n"
        "  via sase_project from bob\n"
        "  sase block · research · medium · stores beads,research,agents · ✓ allowed\n"
        "  models set by the swarm\n"
        "  #agent · medium · private · ✓ allowed\n"
        "  #agent · large · private · ✓ allowed\n"
        "  #agent · medium · private · ✓ allowed\n"
    )


# --------------------------------------------------------------------------- #
# Older sase fallback & planner errors
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("block", "discovery_errors", "pass2_errors", "step_count", "fork_count"),
    [
        (FORK_BLOCK, ("raw_fan_out",), ("raw_fan_out",), 0, 0),
        (CHAIN_BLOCK, ("raw_segment_separator",), ("raw_segment_separator",), 0, 0),
        (
            LOOSE_END_BLOCK,
            ("user_identity_directive", "raw_segment_separator"),
            ("user_identity_directive", "raw_segment_separator"),
            0,
            0,
        ),
        ("#three_phase(login)\n", (), ("missing_task_dispatch",), 0, 0),
        (FORK_BLOCK, (), (), 1, 1),
    ],
    ids=["raw_fan_out", "raw_segment_separator", "id_with_separator", "macro", "shape"],
)
def test_older_sase_gives_swarm_support_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    block: str,
    discovery_errors: tuple[str, ...],
    pass2_errors: tuple[str, ...],
    step_count: int,
    fork_count: int,
) -> None:
    def _diags(codes: tuple[str, ...]) -> tuple[SaseBlockAnalysisDiagnostic, ...]:
        return tuple(
            SaseBlockAnalysisDiagnostic(
                code=code, severity="error", line=0, message=code
            )
            for code in codes
        )

    analyzer = FakeSaseBlockAnalyzer(
        discovery={block: SaseBlockAnalysisFacts(diagnostics=_diags(discovery_errors))},
        results={
            block: SaseBlockAnalysisFacts(
                diagnostics=_diags(pass2_errors),
                step_count=step_count,
                fork_count=fork_count,
            )
        },
    )
    planner = FakeTaskSwarmPlanner(unavailable=True)
    report, text = _preview(
        monkeypatch, block, analyzer=analyzer, swarm_planner=planner
    )

    assert text == (
        "→ bob-cli 🔒\n"
        "  via sase_project from bob\n"
        f"  sase block · ✗ refused · {SWARM_SUPPORT_UNAVAILABLE_MESSAGE}\n"
        "  #agent · medium · private · ✗ refused · "
        f"{SWARM_SUPPORT_UNAVAILABLE_MESSAGE}\n"
        "  #agent · large · private · ✗ refused · "
        f"{SWARM_SUPPORT_UNAVAILABLE_MESSAGE}\n"
        "  #agent · medium · private · ✗ refused · "
        f"{SWARM_SUPPORT_UNAVAILABLE_MESSAGE}\n"
    )
    assert report["swarm"] == {
        "agent_count": 0,
        "steps": [],
        "owner": None,
        "owner_added": False,
        "plans": False,
        "asks_first": False,
        "refusal": {
            "code": SWARM_SUPPORT_UNAVAILABLE_CODE,
            "message": SWARM_SUPPORT_UNAVAILABLE_MESSAGE,
        },
    }


def test_older_sase_still_allows_single_agent_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    block = "Fix the cache.\n"
    analyzer = FakeSaseBlockAnalyzer(default=SaseBlockAnalysisFacts())
    planner = FakeTaskSwarmPlanner(unavailable=True)
    report, _ = _preview(monkeypatch, block, analyzer=analyzer, swarm_planner=planner)
    assert "swarm" not in report
    assert report["modes"]["direct"]["allowed"] is True


def test_older_sase_keeps_single_agent_directive_diagnostic_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    block = "%if::\n```bash\nexit 1\n```\nFix it.\n"
    diag = SaseBlockAnalysisDiagnostic(
        code="unsupported_if_directive", severity="error", line=0, message="x"
    )
    analyzer = FakeSaseBlockAnalyzer(
        discovery={block: SaseBlockAnalysisFacts(diagnostics=(diag,))},
        results={block: SaseBlockAnalysisFacts(diagnostics=(diag,))},
    )
    planner = FakeTaskSwarmPlanner(unavailable=True)
    report, _ = _preview(monkeypatch, block, analyzer=analyzer, swarm_planner=planner)
    assert "swarm" not in report
    assert report["modes"]["direct"]["refusal"]["code"] == "unsupported_if_directive"


def test_planner_unexpected_failure_refuses_without_leaking_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    block = "SECRET_TOKEN\n---\nReview.\n"
    analyzer = FakeSaseBlockAnalyzer(default=SaseBlockAnalysisFacts(step_count=2))
    planner = FakeTaskSwarmPlanner(failure=RuntimeError("SECRET_TOKEN boom"))
    report, text = _preview(
        monkeypatch, block, analyzer=analyzer, swarm_planner=planner
    )
    assert report["modes"]["direct"]["refusal"]["code"] == "sase_block_diagnostic"
    assert "SECRET_TOKEN" not in text + json.dumps(report)


def test_swarm_block_validation_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Plan marker inside a swarm derives plan mode + large size + checks plan mode.
    plan_fork = "#plan\n" + FORK_BLOCK
    analyzer = FakeSaseBlockAnalyzer(
        default=SaseBlockAnalysisFacts(
            fork_count=1,
            step_count=1,
            macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
            plan_requested=True,
            output_stores=("beads", "plans", "agents", "primary"),
        )
    )
    planner = FakeTaskSwarmPlanner(
        results={
            plan_fork: TaskSwarmPlanFacts(
                bead_id=PREVIEW_SWARM_BEAD_ID,
                agents=_fork_plan().agents,
                owner=_fork_plan().owner,
                owner_added=True,
                output_stores=("beads", "plans", "agents", "primary"),
                fingerprint="e" * 64,
                plans=True,
            )
        }
    )
    decision = decide_sase_block(
        _block_request(plan_fork),
        projects=_projects(),
        config=_config(modes={"plan": False, "research": True}),
        analyzer=analyzer,
        capabilities=READY_ALL,
        swarm_planner=planner,
    )
    assert decision.derived is not None
    assert (decision.derived.mode, decision.derived.size) == ("plan", "large")
    assert [r.code for r in decision.refusals] == [
        SWARMS_NOT_ENABLED_CODE,
        "mode_disabled",
    ]

    # 2. Alias of #for in a swarm refuses unreadable_for.
    for_alias = decide_sase_block(
        _block_request(FORK_BLOCK),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(
            default=SaseBlockAnalysisFacts(
                fork_count=1,
                macros=(SaseBlockMacroFacts(name="alias", resolved_name="for"),),
            )
        ),
        capabilities=READY_ALL,
        swarm_planner=FakeTaskSwarmPlanner(results={FORK_BLOCK: _fork_plan()}),
    )
    assert [r.code for r in for_alias.refusals] == ["for_unreadable"]

    # 3. Unresolved controls in a swarm refuse sase_block_unresolved_controls.
    unresolved = decide_sase_block(
        _block_request(FORK_BLOCK),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(
            default=SaseBlockAnalysisFacts(fork_count=1, plan_requested=None)
        ),
        capabilities=READY_ALL,
        swarm_planner=FakeTaskSwarmPlanner(results={FORK_BLOCK: _fork_plan()}),
    )
    assert [r.code for r in unresolved.refusals] == ["sase_block_unresolved_controls"]

    # 4. Empty output stores refuse sase_block_diagnostic.
    empty_stores = decide_sase_block(
        _block_request(FORK_BLOCK),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(
            default=SaseBlockAnalysisFacts(fork_count=1, output_stores=())
        ),
        capabilities=READY_ALL,
        swarm_planner=FakeTaskSwarmPlanner(
            results={
                FORK_BLOCK: TaskSwarmPlanFacts(
                    bead_id=PREVIEW_SWARM_BEAD_ID,
                    agents=_fork_plan().agents,
                    owner=_fork_plan().owner,
                    owner_added=True,
                    output_stores=(),
                )
            }
        ),
    )
    assert [r.code for r in empty_stores.refusals] == ["sase_block_diagnostic"]

    # 5. Multi-step block reduced to one agent re-checks with allow_swarms=False.
    reduced_analyzer = FakeSaseBlockAnalyzer(
        default=SaseBlockAnalysisFacts(step_count=2)
    )
    decide_sase_block(
        _block_request("%if(should_run=false)\nA\n---\nB\n"),
        projects=_projects(),
        config=_config(),
        analyzer=reduced_analyzer,
        capabilities=READY_ALL,
        swarm_planner=FakeTaskSwarmPlanner(default=None),
    )
    assert [call.allow_swarms for call in reduced_analyzer.calls] == [True, True, False]

    # 6. Single-agent %id is still forbidden.
    single_id = decide_sase_block(
        _block_request("%id:foo Fix it.\n"),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(
            default=SaseBlockAnalysisFacts(
                step_count=1,
                directives=(
                    SaseBlockDirectiveFacts(
                        raw_name="id", canonical_name="id", is_identity=True
                    ),
                ),
            )
        ),
        capabilities=READY_ALL,
        swarm_planner=FakeTaskSwarmPlanner(default=None),
    )
    assert [r.code for r in single_id.refusals] == ["sase_block_forbidden_directive"]


def test_intake_row_copy_and_capability_hold_for_swarm_refusals() -> None:
    assert SWARM_SUPPORT_UNAVAILABLE_CODE in _CAPABILITY_REFUSALS
    assert refusal_row(
        Refusal(SWARMS_NOT_ENABLED_CODE, SWARMS_NOT_ENABLED_MESSAGE)
    ) == (
        "swarm blocks are disabled",
        "enable bob_sase.swarms, or simplify the block to one agent",
    )
    assert refusal_row(
        Refusal(SWARM_SUPPORT_UNAVAILABLE_CODE, SWARM_SUPPORT_UNAVAILABLE_MESSAGE)
    ) == (
        "installed sase cannot plan swarm blocks",
        "upgrade sase, or remove the sase block",
    )


# --------------------------------------------------------------------------- #
# scan --dry-run: agent count on the task's row
# --------------------------------------------------------------------------- #


def test_scan_dry_run_shows_agent_count_on_swarm_rows() -> None:
    fork_req = _block_request(FORK_BLOCK)
    plain_req = copy.deepcopy(
        v2_envelope(fixture_json("agents_requests.json"))["requests"][0]
    )
    plain = AgentRequest.from_json(plain_req)
    analyzer = FakeSaseBlockAnalyzer(
        results={FORK_BLOCK: SaseBlockAnalysisFacts(fork_count=1, step_count=1)}
    )
    planner = FakeTaskSwarmPlanner(results={FORK_BLOCK: _fork_plan()})

    report = scan(
        [fork_req, plain],
        projects=_projects(),
        config=_config(),
        visibility=lambda _p: PRIVATE,
        analyzer=analyzer,
        swarm_planner=planner,
    )
    assert report.items[0].swarm_agent_count == 3
    assert report.items[1].swarm_agent_count is None
    assert report.items[0].to_json()["agent_count"] == 3
    assert "agent_count" not in report.items[1].to_json()

    out = io.StringIO()
    commands._print_scan(report, out)
    lines = out.getvalue().splitlines()
    assert lines[0].split() == ["ROUTE", "MODE", "SIZE", "TASK", "MACHINE", "REFUSAL"]
    assert "direct · 3 agents" in lines[1]
    assert SWARMS_NOT_ENABLED_MESSAGE in lines[1]
    assert "agents" not in lines[2]
    assert "✓ would launch" in lines[2]


def test_scan_classify_older_sase_reports_swarm_support_unavailable() -> None:
    diag = SaseBlockAnalysisDiagnostic(
        code="raw_fan_out", severity="error", line=0, message="x"
    )
    item = classify(
        _block_request(FORK_BLOCK),
        projects=_projects(),
        config=_config(),
        visibility=lambda _p: PRIVATE,
        analyzer=FakeSaseBlockAnalyzer(
            default=SaseBlockAnalysisFacts(diagnostics=(diag,))
        ),
        swarm_planner=FakeTaskSwarmPlanner(unavailable=True),
    )
    assert item.swarm_agent_count is None
    assert [(r.code, r.message) for r in item.refusals] == [
        (SWARM_SUPPORT_UNAVAILABLE_CODE, SWARM_SUPPORT_UNAVAILABLE_MESSAGE)
    ]


# --------------------------------------------------------------------------- #
# Real-SASE contract & refusal snapshots (all shapes + every refusal)
# --------------------------------------------------------------------------- #


@pytest.fixture
def pinned_sase_catalogs(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., None]:
    """Pin sase's catalogs so real plan_task_swarm runs hermetically."""
    from sase.agent import macro_swarm
    from sase.macro import loader, local_trust, processor
    from sase.macro.models import InputArg, InputType, Macro, macro_to_workflow
    from sase.macro.tags import MacroTag
    from sase.macro.task_dispatch import TaskDispatch
    from sase.macro.workflow_models import Workflow, WorkflowStep
    from sase.project_tags.catalog import ProjectTagCatalog, ProjectTagTarget

    catalog = ProjectTagCatalog(
        targets=(
            ProjectTagTarget(
                key=PREVIEW_KEY,
                name="bob-cli",
                aliases=(),
                workspace_dir="bob-cli",
                workflow_type="gh",
                state="enabled",
            ),
            ProjectTagTarget(
                key="gh_bbugyi200__dev",
                name="dev",
                aliases=(),
                workspace_dir="dev",
                workflow_type="git",
                state="enabled",
            ),
        )
    )
    monkeypatch.setattr(
        "sase.project_tags.catalog.load_project_tag_catalog", lambda: catalog
    )

    def install(**extra: str) -> None:
        prompts: dict[str, Workflow] = {
            "research_swarm": Workflow(
                name="research_swarm",
                inputs=[
                    InputArg(name="prompt", type=InputType.TEXT),
                    InputArg(name="plan", type=InputType.BOOL, default=False),
                ],
                steps=[WorkflowStep(name="main", prompt_part="{{ prompt }}")],
                task_dispatch=TaskDispatch(
                    prompt_input="prompt",
                    bead_input="bead_id",
                    delivery_kind="research",
                    output_stores=("beads", "research", "agents"),
                    plan_arg="plan",
                ),
            ),
            "three_phase": macro_to_workflow(
                Macro(
                    name="three_phase",
                    inputs=[InputArg(name="topic", type=InputType.WORD)],
                    content=(
                        "Research {{ topic }}.\n---\n%wait\n"
                        "Build {{ topic }}.\n---\n%wait\nReview {{ topic }}."
                    ),
                )
            ),
            "fork_macro": macro_to_workflow(
                Macro(
                    name="fork_macro",
                    content="%{%m:opus | %m:sonnet} Compare.",
                )
            ),
            "guarded_macro": macro_to_workflow(
                Macro(
                    name="guarded_macro",
                    content="%if::\n```bash\nexit 1\n```\nRun it.",
                )
            ),
            "clan_macro": macro_to_workflow(
                Macro(name="clan_macro", content="%clan:audits Read it.")
            ),
            "other_project_macro": macro_to_workflow(
                Macro(name="other_project_macro", content="#git:dev Run elsewhere.")
            ),
            "bd/land_task": macro_to_workflow(
                Macro(
                    name="bd/land_task",
                    tags=frozenset({MacroTag.land_task}),
                    inputs=[InputArg(name="bead_id", type=InputType.WORD)],
                    content="Combine the results of {{ bead_id }}.",
                )
            ),
            "untrusted_local": macro_to_workflow(
                Macro(name="untrusted_local", content="Do it.")
            ),
        }
        for name, body in extra.items():
            prompts[name] = macro_to_workflow(Macro(name=name, content=body))

        macros = {
            name: Macro(
                name=wf.name,
                content=wf.get_prompt_part_content() if wf.has_prompt_part() else "",
                inputs=list(wf.inputs),
                tags=wf.tags,
                task_dispatch=wf.task_dispatch,
            )
            for name, wf in prompts.items()
        }

        def get_prompts(project: str | None = None) -> dict[str, Workflow]:
            return prompts

        def get_macros(project: str | None = None) -> dict[str, Macro]:
            return macros

        monkeypatch.setattr(loader, "get_all_prompts", get_prompts)
        for mod in (loader, macro_swarm, processor):
            monkeypatch.setattr(mod, "get_all_macros", get_macros)
        monkeypatch.setattr(
            local_trust,
            "blocked_local_macro_message",
            lambda name, **_kwargs: (
                "untrusted local macro" if name == "untrusted_local" else None
            ),
        )

    install()
    return install


@pytest.mark.contract
@needs_task_swarm_planner
@pytest.mark.parametrize(
    ("block", "expected_lines"),
    [
        (
            FORK_BLOCK,
            [
                "  sase block · swarm · 3 agents",
                "    1  opus    saves a diff",
                "       sonnet  saves a diff",
                "    2  land ◆  waits for opus and sonnet, commits, returns the task",
                "  ◆ added by SASE, because 2 agents finish last",
                "  ✗ refused · swarm blocks are disabled in bob_sase.swarms",
            ],
        ),
        (
            CHAIN_BLOCK,
            [
                "  sase block · swarm · 3 agents",
                "    1  s1",
                "    2  s2  waits for s1",
                "    3  s3  waits for s2, returns the task",
                "  ✗ refused · swarm blocks are disabled in bob_sase.swarms",
            ],
        ),
        (
            LOOSE_END_BLOCK,
            [
                "  sase block · swarm · 4 agents",
                "    1  research",
                "    2  build     waits for research",
                "    3  audit",
                "    4  land ◆    waits for build and audit, returns the task",
                "  ◆ added by SASE, because 2 agents finish last",
                "  ✗ refused · swarm blocks are disabled in bob_sase.swarms",
            ],
        ),
        (
            "#three_phase(login)\n",
            [
                "  sase block · swarm · 3 agents",
                "    1  s1",
                "    2  s2  waits for s1",
                "    3  s3  waits for s2, returns the task",
                "  ✗ refused · swarm blocks are disabled in bob_sase.swarms",
            ],
        ),
        (
            "#fork_macro\n",
            [
                "  sase block · swarm · 3 agents",
                "    1  opus    saves a diff",
                "       sonnet  saves a diff",
                "    2  land ◆  waits for opus and sonnet, commits, returns the task",
                "  ◆ added by SASE, because 2 agents finish last",
                "  ✗ refused · swarm blocks are disabled in bob_sase.swarms",
            ],
        ),
        (
            RESEARCH_SWARM_BLOCK,
            [
                "  sase block · research · medium · stores beads,agents,research · "
                "✓ allowed",
            ],
        ),
    ],
    ids=[
        "fork",
        "chain",
        "loose_end",
        "undeclared_macro_chain",
        "undeclared_macro_fork",
        "research_swarm",
    ],
)
def test_real_sase_preview_snapshots_for_all_shapes(
    monkeypatch: pytest.MonkeyPatch,
    pinned_sase_catalogs: Callable[..., None],
    block: str,
    expected_lines: list[str],
) -> None:
    report, text = _preview(
        monkeypatch,
        block,
        analyzer=SaseBlockAnalyzerImpl(),
        swarm_planner=TaskSwarmPlannerImpl(),
    )
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("  sase block"))
    assert lines[start : start + len(expected_lines)] == expected_lines
    if block == RESEARCH_SWARM_BLOCK:
        assert "swarm" not in report
    else:
        assert report["swarm"]["refusal"] == {
            "code": SWARMS_NOT_ENABLED_CODE,
            "message": SWARMS_NOT_ENABLED_MESSAGE,
        }


@pytest.mark.contract
@needs_task_swarm_planner
@pytest.mark.parametrize(
    ("block", "expected_code", "expected_message"),
    [
        (
            "%repeat:2 SECRET\n",
            "repeat",
            "`%repeat` can't run in a block. Write each step out after `---`.",
        ),
        (
            "%dispatch:apollo SECRET\n",
            "dispatch_directive",
            "%dispatch is retired · write %sase:machine instead",
        ),
        (
            "%if::\n```bash\nexit 1\n```\nSECRET\n",
            "script_guard",
            "`%if::` can't run in a block. Use `%if(should_run=...)`, or let an "
            "agent run the check.",
        ),
        (
            "#guarded_macro\n---\nSECRET\n",
            "script_guard",
            "`%if::` can't run in a block. Use `%if(should_run=...)`, or let an "
            "agent run the check.",
        ),
        (
            '%proc(bash="echo SECRET")\n',
            "proc",
            "`%proc` can't run in a block. Ask an agent to run the command.",
        ),
        (
            "%clan:SECRET A\n---\nB\n",
            "own_identity",
            "SASE names a swarm's clan and sessions, so neither the block nor a "
            "macro it calls can set `%clan`, `clan=` or `session=`. Name a step "
            "with `%id:<name>`.",
        ),
        (
            "%id(SECRET, session=old) A\n---\nB\n",
            "own_identity",
            "SASE names a swarm's clan and sessions, so neither the block nor a "
            "macro it calls can set `%clan`, `clan=` or `session=`. Name a step "
            "with `%id:<name>`.",
        ),
        (
            "#clan_macro\n---\nSECRET\n",
            "own_identity",
            "SASE names a swarm's clan and sessions, so neither the block nor a "
            "macro it calls can set `%clan`, `clan=` or `session=`. Name a step "
            "with `%id:<name>`.",
        ),
        (
            "#research_swarm\n---\nSECRET\n",
            "mixed_swarm",
            "A swarm macro that owns its task can't run with other agents. Give "
            "it a task of its own.",
        ),
        (
            "#!SECRET\n---\nB\n",
            "standalone_workflow",
            "A standalone `#!workflow` can't run in a block. Call a macro with "
            "`#<name>`, or start the workflow with `sase run`.",
        ),
        (
            "%if(should_run=false)\nSECRET\n",
            "no_agents",
            "No agent is left to run. Change a `%if(should_run=...)`.",
        ),
        (
            "%wait SECRET\n---\nB\n",
            "nothing_before",
            "The first step has no step before it. Name an agent, as in "
            "`%wait:<name>` or `#fork:<name>`, or remove the reference.",
        ),
        (
            "#fork SECRET\n---\nB\n",
            "nothing_before",
            "The first step has no step before it. Name an agent, as in "
            "`%wait:<name>` or `#fork:<name>`, or remove the reference.",
        ),
        (
            "%id:1 SECRET\n---\nB\n",
            "numbered_name",
            "A step can't have a number as its name, because child epics use "
            "those names. Use a word, such as `%id:impl`.",
        ),
        (
            "%id:SECRET--x A\n---\nB\n",
            "step_name",
            "A step's name can use letters, digits, `_`, `-` and `.`. Write "
            "`%id:<name>`, such as `%id:impl`.",
        ),
        (
            "%{%id:SECRET %m:opus | %id:b %m:sonnet} Fix.\n",
            "branch_name",
            "One `%id` names every variant of a fork. Write it before the "
            "`%{ | }`, or label the branches, as in `%{fast=... | slow=...}`.",
        ),
        (
            "%id:land SECRET\n---\nB\n",
            "land_name",
            "SASE adds an agent named `land` here, because several agents finish "
            "last. Rename your step, or add a last step with `%wait`.",
        ),
        (
            "%id:SECRET A\n---\n%id:SECRET B\n",
            "duplicate_name",
            "Two agents have the same name. Give each step its own `%id`.",
        ),
        (
            "%wait:SECRET A\n---\n%id:SECRET B\n",
            "later_step_wait",
            "A step waits for a later step. Move it after the step it waits for.",
        ),
        (
            "#other_project_macro\n---\nSECRET\n",
            "several_projects",
            "A swarm runs in one project. Write one task per project, and name "
            "no other project or Patch in a step.",
        ),
        (
            "+bob-cli\n+dev\nSECRET\n",
            "multiple_projects_in_sase_block",
            "a sase block runs in one project · write one task per project, and "
            "name no other project or Patch in a step",
        ),
        (
            "A +dev\n---\nSECRET\n",
            "misplaced_project_override",
            "name the project once, at the start of the block",
        ),
        (
            "#untrusted_local\n---\nSECRET\n",
            "untrusted_macro",
            "The block calls a local macro that this machine doesn't trust. Run "
            "`sase config trust allow` in that project after a review.",
        ),
        (
            "#three_phase\n---\nSECRET\n",
            "invalid_block",
            "Supply the missing macro input `topic`.",
        ),
    ],
)
def test_real_sase_preview_snapshots_for_every_refusal(
    monkeypatch: pytest.MonkeyPatch,
    pinned_sase_catalogs: Callable[..., None],
    block: str,
    expected_code: str,
    expected_message: str,
) -> None:
    report, text = _preview(
        monkeypatch,
        block,
        analyzer=SaseBlockAnalyzerImpl(),
        swarm_planner=TaskSwarmPlannerImpl(),
    )
    assert "SECRET" not in text + json.dumps(report)
    assert PREVIEW_KEY not in text + json.dumps(report)
    assert f"  sase block · ✗ refused · {expected_message}\n" in text
    assert report["modes"]["direct"]["allowed"] is False
    assert report["modes"]["direct"]["refusal"] == {
        "code": expected_code,
        "message": expected_message,
    }
    if expected_code not in (
        "dispatch_directive",
        "multiple_projects_in_sase_block",
        "misplaced_project_override",
    ):
        assert report["swarm"] == {
            "agent_count": 0,
            "steps": [],
            "owner": None,
            "owner_added": False,
            "plans": False,
            "asks_first": False,
            "refusal": {"code": expected_code, "message": expected_message},
        }


def test_preview_snapshot_wait_cycle_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snapshot the wait_cycle refusal through the preview pipeline."""
    block = "%id:a %wait:b A\n---\n%id:b %wait:a B\n"
    msg = "Some agents wait for each other. Remove one of the waits."
    analyzer = FakeSaseBlockAnalyzer(default=SaseBlockAnalysisFacts(step_count=2))
    planner = FakeTaskSwarmPlanner(
        results={
            block: TaskSwarmPlanFacts(
                bead_id=PREVIEW_SWARM_BEAD_ID,
                refusal=TaskSwarmRefusalFacts("wait_cycle", msg),
            )
        }
    )
    report, text = _preview(
        monkeypatch, block, analyzer=analyzer, swarm_planner=planner
    )
    assert text == (
        "→ bob-cli 🔒\n"
        "  via sase_project from bob\n"
        f"  sase block · ✗ refused · {msg}\n"
        f"  #agent · medium · private · ✗ refused · {msg}\n"
        f"  #agent · large · private · ✗ refused · {msg}\n"
        f"  #agent · medium · private · ✗ refused · {msg}\n"
    )
    assert report["swarm"] == {
        "agent_count": 0,
        "steps": [],
        "owner": None,
        "owner_added": False,
        "plans": False,
        "asks_first": False,
        "refusal": {"code": "wait_cycle", "message": msg},
    }


def test_preview_cli_uses_real_config_without_leaking_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _preview_request integrates with default load_config cleanly."""
    analyzer = FakeSaseBlockAnalyzer(
        default=SaseBlockAnalysisFacts(fork_count=1, step_count=1, sets_model=True)
    )
    planner = FakeTaskSwarmPlanner(results={FORK_BLOCK: _fork_plan()})
    monkeypatch.setattr(
        enforcement, "detect_mode_capabilities", lambda **_kwargs: READY_ALL
    )
    report = commands._preview_request(
        _block_request(FORK_BLOCK),
        _projects(),
        _resolver(),
        config_module.parse_config({}, source="test"),
        analyzer=analyzer,
        swarm_planner=planner,
    )
    assert report["swarm"]["agent_count"] == 3
    assert report["swarm"]["owner"] == "land"


@pytest.mark.contract
@needs_task_swarm_planner
@pytest.mark.parametrize("on", [True, False])
def test_preview_and_scan_cli_end_to_end_with_real_sase(
    on: bool,
    fake_bob: Any,
    fake_sase: Any,
    capsys: pytest.CaptureFixture[str],
    use_config: Any,
    pinned_sase_catalogs: Callable[..., None],
) -> None:
    from bob_sase.cli import main

    fake_bob.modern()
    off = {} if on else {"swarms": {"enabled": False}}
    use_config({"enforcement": {"enabled": True}, **off})
    repos = [
        repo_row(
            "bob-cli",
            PREVIEW_KEY,
            name=name,
            kind="primary" if name == "primary" else "sidecar",
            visibility="private",
        )
        for name in ("primary", "beads", "plans", "research", "agents")
    ]
    fake_sase.respond(
        ["project", "list", "--json"],
        json_data=[project_row(PREVIEW_KEY, "bob-cli")],
    )
    fake_sase.respond(["repo", "list", "--all", "--json"], json_data={"repos": repos})

    # One task with a fork block for preview and scan.
    task_env = v3_envelope(fixture_json("agents_requests_task_migrated.json"))
    task_env["request"]["sase_block"] = present_block(FORK_BLOCK)
    list_env = v3_envelope(fixture_json("agents_requests.json"))
    list_env["requests"] = [copy.deepcopy(task_env["request"])]
    fake_bob.respond(["agents", "requests", "--task"], json_data=task_env)
    fake_bob.respond(["agents", "requests"], json_data=list_env)

    assert main(["preview", "--task", "bob.md#^gkeep-images"], prog="sase bob") == 0
    preview_text = capsys.readouterr().out
    allowed = " · ✓ allowed" if on else ""
    assert f"  sase block · swarm · 3 agents{allowed}\n" in preview_text
    assert "    1  opus    saves a diff\n" in preview_text
    assert "       sonnet  saves a diff\n" in preview_text
    assert (
        "    2  land ◆  waits for opus and sonnet, commits, returns the task\n"
        in preview_text
    )
    assert "  ◆ added by SASE, because 2 agents finish last\n" in preview_text
    refused = "  ✗ refused · swarm blocks are disabled in bob_sase.swarms\n"
    assert (refused in preview_text) is not on
    assert PREVIEW_KEY not in preview_text

    assert (
        main(
            ["preview", "--task", "bob.md#^gkeep-images", "-f", "json"], prog="sase bob"
        )
        == 0
    )
    preview_json = json.loads(capsys.readouterr().out)
    assert preview_json["swarm"]["agent_count"] == 3
    assert preview_json["swarm"]["owner"] == "land"
    assert preview_json["swarm"]["owner_added"] is True
    refusal = {
        "code": SWARMS_NOT_ENABLED_CODE,
        "message": SWARMS_NOT_ENABLED_MESSAGE,
    }
    assert preview_json["swarm"]["refusal"] == (None if on else refusal)

    assert main(["scan", "--dry-run"], prog="sase bob") == 0
    scan_text = capsys.readouterr().out
    assert "direct · 3 agents" in scan_text
    assert (SWARMS_NOT_ENABLED_MESSAGE in scan_text) is not on

    assert main(["scan", "--dry-run", "-f", "json"], prog="sase bob") == 0
    scan_json = json.loads(capsys.readouterr().out)
    assert scan_json["tasks"][0]["agent_count"] == 3
