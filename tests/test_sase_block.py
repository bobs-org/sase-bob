"""Two-pass ``sase``-block static analysis, ``+project`` routing, and derived flags."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from bob_sase.config import parse_config
from bob_sase.enforcement import (
    EnforcementSupport,
    ModeCapabilities,
    PlanSupport,
    ResearchSupport,
)
from bob_sase.models import AgentRequest, sase_block_digest
from bob_sase.sase_api import (
    FakeSaseBlockAnalyzer,
    SaseBlockAnalysisDiagnostic,
    SaseBlockAnalysisFacts,
    SaseBlockDirectiveFacts,
    SaseBlockMacroFacts,
    SaseBlockProjectRefFacts,
    SaseBlockTaskDispatchFacts,
)
from bob_sase.sase_block import (
    analyze_request_sase_block,
    block_size,
    decide_sase_block,
    project_target_wires,
)
from bob_sase.sase_client import SaseProject
from bob_sase.visibility import MODE_STORES
from fakes.fake_vault import absent_block, invalid_block, present_block
from fakes.sase_data import PROJECTS, project_row

FIXTURE = Path(__file__).parent / "fixtures" / "bob" / "agents_requests.json"

READY_ENFORCEMENT = EnforcementSupport(True, True)
READY_PLAN = ModeCapabilities(READY_ENFORCEMENT, PlanSupport(True), None, None)
READY_RESEARCH = ModeCapabilities(
    READY_ENFORCEMENT, None, ResearchSupport(True, True), True
)
READY_ALL = ModeCapabilities(
    READY_ENFORCEMENT, PlanSupport(True), ResearchSupport(True, True), True
)


def _projects(*rows: dict[str, Any]) -> list[SaseProject]:
    return [
        SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(rows or PROJECTS)
    ]


def _request(**changes: Any) -> AgentRequest:
    """The gkeep-images request, changed; ``sase_block=...`` sets the block."""
    data = copy.deepcopy(json.loads(FIXTURE.read_text()))["requests"][0]
    block = changes.pop("sase_block", None)
    chain = changes.pop("chain", None)
    if chain is not None:
        data["parent_chain"] = [
            {
                "stem": entry[0],
                "kind": "project",
                "project_name_aliases": list(entry[1]) if len(entry) > 1 else [],
                "sase_project": entry[2] if len(entry) > 2 else None,
            }
            for entry in chain
        ]
    data.update(changes)
    data["sase_block"] = absent_block() if block is None else block
    return AgentRequest.from_json(data)


def _config(**changes: Any) -> Any:
    base: dict[str, Any] = {}
    base.update(changes)
    return parse_config(base, source="test")


def _ref(
    target: str,
    *,
    identity: str | None = None,
    leading: bool = True,
    nested: bool = False,
    resolved: bool = True,
    disabled: bool = False,
    ambiguous: bool = False,
) -> SaseBlockProjectRefFacts:
    return SaseBlockProjectRefFacts(
        form="plus_tag",
        name=target,
        target=target,
        workflow=None,
        leading=leading,
        nested=nested,
        identity=identity,
        resolved=resolved,
        disabled=disabled,
        ambiguous=ambiguous,
    )


def _error(code: str) -> SaseBlockAnalysisDiagnostic:
    return SaseBlockAnalysisDiagnostic(
        code=code, severity="error", line=0, message=f"{code} boom"
    )


def _direct_facts(**changes: Any) -> SaseBlockAnalysisFacts:
    base: dict[str, Any] = {
        "output_stores": ("beads", "agents", "primary"),
        "plan_requested": False,
        "linker_requested": False,
    }
    base.update(changes)
    return SaseBlockAnalysisFacts(**base)


# --------------------------------------------------------------------------- #
# project_target_wires
# --------------------------------------------------------------------------- #


def test_wires_mirror_the_enabled_catalog() -> None:
    wires = project_target_wires(_projects())
    assert wires == [
        {
            "key": "gh_bobs-org__bob-cli",
            "name": "bob-cli",
            "aliases": [],
            "workflow_type": None,
            "state": "enabled",
            "workspace_dir": None,
        },
        {
            "key": "gh_sase-org__sase",
            "name": "sase",
            "aliases": [],
            "workflow_type": None,
            "state": "enabled",
            "workspace_dir": None,
        },
        {
            "key": "gh_sase-org__sase-spotify",
            "name": "sase-spotify",
            "aliases": ["spotify"],
            "workflow_type": None,
            "state": "enabled",
            "workspace_dir": None,
        },
        {
            "key": "gh_bbugyi200__dev",
            "name": "dev",
            "aliases": [],
            "workflow_type": None,
            "state": "enabled",
            "workspace_dir": None,
        },
    ]


# --------------------------------------------------------------------------- #
# Absent blocks and retired-tag refusal
# --------------------------------------------------------------------------- #


def test_absent_block_keeps_legacy_routing_and_stores() -> None:
    route, resolved, refusals = analyze_request_sase_block(
        _request(),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(),
    )
    assert refusals == []
    assert route is not None and route.project.name == "bob-cli"
    assert route.via != "sase_block"
    assert resolved is not None
    assert resolved.present is False
    assert resolved.digest is None
    assert resolved.mode == "direct"
    assert resolved.size == "medium"
    assert resolved.output_stores == tuple(MODE_STORES["direct"])
    assert resolved.has_command_substitution is False
    assert resolved.explicit_project is None


def test_absent_retired_agent_plan_tag_is_refused() -> None:
    _, resolved, refusals = analyze_request_sase_block(
        _request(mode="agent_plan"),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(),
    )
    assert resolved is None
    assert [r.code for r in refusals] == ["retired_agent_tag"]
    assert "#plan" in refusals[0].message


def test_retired_tag_with_a_present_block_refuses_without_rewriting_it() -> None:
    route, resolved, refusals = analyze_request_sase_block(
        _request(mode="agent_plan", sase_block=present_block("#plan\n")),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(),
    )
    assert route is None and resolved is None
    assert [r.code for r in refusals] == ["retired_agent_tag"]
    assert "block was left unchanged" in refusals[0].message


def test_retired_tag_with_an_invalid_block_refuses_before_block_analysis() -> None:
    route, resolved, refusals = analyze_request_sase_block(
        _request(
            mode="agent_research",
            sase_block=invalid_block("unclosed_sase_block"),
        ),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(),
    )
    assert route is None and resolved is None
    assert [r.code for r in refusals] == ["retired_agent_tag"]


# --------------------------------------------------------------------------- #
# Invalid blocks
# --------------------------------------------------------------------------- #


def test_invalid_block_uses_the_first_bob_code() -> None:
    route, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=invalid_block("duplicate_sase_block")),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(),
    )
    assert route is None and resolved is None
    assert [r.code for r in refusals] == ["duplicate_sase_block"]


def test_invalid_block_without_diagnostics_falls_back() -> None:
    import dataclasses

    from bob_sase.models import SaseBlock

    base = _request(sase_block=invalid_block("unclosed_sase_block"))
    bare = dataclasses.replace(base, sase_block=SaseBlock(state="invalid"))
    _, _, refusals = analyze_request_sase_block(
        bare,
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(),
    )
    assert [r.code for r in refusals] == ["invalid_sase_block"]


# --------------------------------------------------------------------------- #
# Pass 1: +project override resolution
# --------------------------------------------------------------------------- #


def test_valid_project_override_routes_via_sase_block() -> None:
    text = "+sase\n#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts(project_refs=(_ref("sase"),))},
        results={text: _direct_facts()},
    )
    route, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert refusals == []
    assert route is not None
    assert (route.project.name, route.via, route.value) == (
        "sase",
        "sase_block",
        "sase",
    )
    assert resolved is not None and resolved.present is True
    assert resolved.explicit_project is not None
    assert resolved.explicit_project.name == "sase"
    assert resolved.explicit_project_raw == "sase"
    assert resolved.digest == sase_block_digest(text)


def test_unknown_project_override_refuses() -> None:
    text = "+nope\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts(project_refs=(_ref("nope"),))},
    )
    route, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert route is None and resolved is None
    assert [r.code for r in refusals] == ["sase_block_unknown_project"]
    assert "gh_" not in refusals[0].message


def test_ambiguous_project_override_refuses() -> None:
    projects = _projects(
        project_row("gh_a__x", "ex", ["same"]),
        project_row("gh_b__y", "why", ["same"]),
    )
    text = "+same\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts(project_refs=(_ref("same"),))},
    )
    route, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text), chain=[("here",)]),
        projects=projects,
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert route is None and resolved is None
    assert [r.code for r in refusals] == ["ambiguous_route"]


def test_pass1_error_diagnostic_refuses_fail_closed() -> None:
    text = "+nope\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={
            text: _direct_facts(
                project_refs=(_ref("nope", resolved=False),),
                diagnostics=(_error("unresolved_project_override"),),
            )
        },
    )
    route, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert route is None and resolved is None
    assert [r.code for r in refusals] == ["unresolved_project_override"]


def test_multiple_project_targets_refuse() -> None:
    text = "+sase\n+dev\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts(project_refs=(_ref("sase"), _ref("dev")))},
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert [r.code for r in refusals] == ["multiple_projects_in_sase_block"]


def test_two_models_refuse_with_a_readable_fix() -> None:
    from bob_sase.intake import refusal_row

    text = "%m:sonnet #m_opus\n"
    facts = _direct_facts(diagnostics=(_error("multiple_models_in_sase_block"),))
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(
            discovery={text: _direct_facts()}, results={text: facts}
        ),
        capabilities=READY_ALL,
    )
    (refusal,) = refusals
    assert refusal.code == "multiple_models_in_sase_block"
    assert refusal.message == "the sase block sets the model twice · keep one"
    assert refusal_row(refusal) == (
        "its sase block sets the model twice",
        "keep one, or remove the sase block",
    )


def test_no_override_falls_back_to_legacy_routing() -> None:
    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={text: _direct_facts()},
    )
    route, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert refusals == []
    assert route is not None and route.via != "sase_block"


def test_missing_analyzer_defers_fail_closed() -> None:
    text = "#plan\n"
    route, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(unavailable=True),
        capabilities=READY_ALL,
    )
    assert route is None and resolved is None
    assert [r.code for r in refusals] == ["sase_block_analyzer_unavailable"]


def test_analyzer_failure_refuses_diagnostic() -> None:
    text = "#plan\n"
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(failure=RuntimeError("boom")),
        capabilities=READY_ALL,
    )
    assert [r.code for r in refusals] == ["sase_block_diagnostic"]


# --------------------------------------------------------------------------- #
# Pass 2: semantic checks and derived flags
# --------------------------------------------------------------------------- #


def test_pass2_error_keeps_the_route_but_refuses() -> None:
    text = "+sase\n%bogus\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts(project_refs=(_ref("sase"),))},
        results={text: _direct_facts(diagnostics=(_error("unknown_directive"),))},
    )
    route, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert route is not None and route.project.name == "sase"
    assert resolved is None
    assert [r.code for r in refusals] == ["unknown_directive"]
    assert "gh_" not in refusals[0].message


def test_unresolved_controls_refuse() -> None:
    text = "#research_swarm\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={text: _direct_facts(plan_requested=None, linker_requested=None)},
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert [r.code for r in refusals] == ["sase_block_unresolved_controls"]


def _swarm_macro(*, plan: bool | None = False) -> SaseBlockMacroFacts:
    return SaseBlockMacroFacts(
        name="#research_swarm",
        is_dispatch=True,
        plan_requested=plan,
        linker_requested=False,
        resolved_name="#research_swarm",
        task_dispatch=SaseBlockTaskDispatchFacts(
            delivery_kind="research",
            output_stores=("beads", "research", "agents"),
        ),
    )


def test_multiple_swarms_refuse() -> None:
    text = "#research_swarm\n#research_swarm\n"
    macro = _swarm_macro()
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={text: _direct_facts(macros=(macro, macro))},
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(modes={"research": True}),
        analyzer=analyzer,
        capabilities=READY_RESEARCH,
    )
    assert [r.code for r in refusals] == ["sase_block_multiple_swarms"]


def test_swarm_with_worker_refuses() -> None:
    text = "#research_swarm\n#work_task_bead\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={
            text: _direct_facts(
                macros=(
                    _swarm_macro(),
                    SaseBlockMacroFacts(name="#work_task_bead", is_worker=True),
                )
            )
        },
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(modes={"research": True}),
        analyzer=analyzer,
        capabilities=READY_RESEARCH,
    )
    assert [r.code for r in refusals] == ["sase_block_invalid_composition"]


def test_competing_workers_refuse() -> None:
    text = "#a\n#b\n"

    def worker(name: str) -> SaseBlockMacroFacts:
        return SaseBlockMacroFacts(name=name, is_worker=True)

    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={text: _direct_facts(macros=(worker("#a"), worker("#b")))},
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert [r.code for r in refusals] == ["sase_block_competing_workers"]


@pytest.mark.parametrize("directive", ["id", "repeat"])
def test_forbidden_directives_refuse(directive: str) -> None:
    text = f"%{directive}\n"
    facts = _direct_facts(
        directives=(
            SaseBlockDirectiveFacts(
                raw_name=directive,
                canonical_name="identity" if directive == "id" else "repeat",
                is_identity=directive == "id",
            ),
        )
    )
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()}, results={text: facts}
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert [r.code for r in refusals] == ["sase_block_forbidden_directive"]


def test_plan_block_derives_plan_mode_and_stores() -> None:
    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={
            text: _direct_facts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    _, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(
            enforcement={"enabled": True}, modes={"plan": True, "research": True}
        ),
        analyzer=analyzer,
        capabilities=READY_PLAN,
    )
    assert refusals == []
    assert resolved is not None
    assert resolved.mode == "plan"
    assert resolved.size == "large"
    assert resolved.plan_requested is True
    assert resolved.output_stores == ("beads", "plans", "agents", "primary")
    assert resolved.has_command_substitution is False


def test_research_swarm_derives_research_mode() -> None:
    text = "#research_swarm\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={
            text: _direct_facts(
                macros=(_swarm_macro(),),
                output_stores=("beads", "research", "agents"),
            )
        },
    )
    _, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(
            enforcement={"enabled": True}, modes={"plan": True, "research": True}
        ),
        analyzer=analyzer,
        capabilities=READY_RESEARCH,
    )
    assert refusals == []
    assert resolved is not None
    assert resolved.mode == "research"
    assert resolved.size == "medium"
    assert resolved.output_stores == ("beads", "research", "agents")


def test_research_swarm_without_macro_support_refuses() -> None:
    text = "#research_swarm\n"
    caps = ModeCapabilities(READY_ENFORCEMENT, None, ResearchSupport(True, True), False)
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={
            text: _direct_facts(
                macros=(
                    SaseBlockMacroFacts(
                        name="#research_swarm",
                        is_dispatch=True,
                        task_dispatch=SaseBlockTaskDispatchFacts(
                            delivery_kind="research",
                            output_stores=("beads", "research", "agents"),
                        ),
                    ),
                ),
                output_stores=("beads", "research", "agents"),
            )
        },
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(
            enforcement={"enabled": True}, modes={"plan": True, "research": True}
        ),
        analyzer=analyzer,
        capabilities=caps,
    )
    assert [r.code for r in refusals] == ["research_swarm_unavailable"]


def test_plan_requested_without_plan_mode_refuses() -> None:
    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={
            text: _direct_facts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(modes={"plan": False, "research": False}),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert [r.code for r in refusals] == ["mode_disabled"]


def test_command_substitution_flag_survives() -> None:
    text = "$(echo hi)\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={text: _direct_facts(has_command_substitution=True)},
    )
    _, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert refusals == []
    assert resolved is not None and resolved.has_command_substitution is True


def test_incomplete_capabilities_are_gap_filled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A direct-only probe still grants a plan block when sase is ready."""
    from bob_sase import enforcement

    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={
            text: _direct_facts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    seen: list[dict[str, Any]] = []

    def _probe(**kwargs: Any) -> ModeCapabilities:
        seen.append(kwargs)
        return READY_PLAN

    monkeypatch.setattr(enforcement, "detect_mode_capabilities", _probe)
    _, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(
            enforcement={"enabled": True}, modes={"plan": True, "research": True}
        ),
        analyzer=analyzer,
        capabilities=ModeCapabilities(),
    )
    assert refusals == []
    assert resolved is not None and resolved.mode == "plan"
    assert seen and seen[0]["plan_enabled"] is True


def test_refusal_messages_hide_vault_text_and_keys() -> None:
    secret = "gh_topsecret__vault-words-hunter2"
    text = f"+sase\n{secret}\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts(project_refs=(_ref("sase"),))},
        results={text: _direct_facts(diagnostics=(_error("sase_block_diagnostic"),))},
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert refusals
    for refusal in refusals:
        assert secret not in refusal.message
        assert "gh_" not in refusal.message


def test_empty_output_stores_refuse() -> None:
    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={
            text: _direct_facts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=(),
            )
        },
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(
            enforcement={"enabled": True}, modes={"plan": True, "research": True}
        ),
        analyzer=analyzer,
        capabilities=READY_PLAN,
    )
    assert [r.code for r in refusals] == ["sase_block_diagnostic"]


def test_analyzer_calls_carry_project_wires() -> None:
    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={text: _direct_facts()},
    )
    analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_config(),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert len(analyzer.calls) == 2
    discovery, effective = analyzer.calls
    assert discovery.include_macros is False
    assert discovery.project is None
    assert effective.include_macros is True
    for call in analyzer.calls:
        assert call.project_targets is not None
        keys = [str(wire["key"]) for wire in call.project_targets]
        assert "gh_bobs-org__bob-cli" in keys
        assert all(wire["state"] == "enabled" for wire in call.project_targets)


# --------------------------------------------------------------------------- #
# Planning swarms: plan and research prerequisites are independent
# --------------------------------------------------------------------------- #

PLANNING_SWARM = "#research_swarm(plan=true) Check docs\n"
PLANNING_STORES = ("beads", "research", "agents", "plans", "primary")


def _planning_swarm_analyzer(*, plan: bool = True) -> FakeSaseBlockAnalyzer:
    stores = PLANNING_STORES if plan else ("beads", "research", "agents")
    return FakeSaseBlockAnalyzer(
        discovery={PLANNING_SWARM: _direct_facts()},
        results={
            PLANNING_SWARM: _direct_facts(
                macros=(_swarm_macro(plan=plan),),
                plan_requested=plan,
                output_stores=stores,
            )
        },
    )


def _both_modes(**changes: Any) -> Any:
    base: dict[str, Any] = {
        "enforcement": {"enabled": True},
        "modes": {"plan": True, "research": True},
    }
    base.update(changes)
    return _config(**base)


def test_block_size_follows_plan_requested_only() -> None:
    assert block_size(plan_requested=True) == "large"
    assert block_size(plan_requested=False) == "medium"


def test_planning_swarm_keeps_research_delivery_and_is_large() -> None:
    _, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(PLANNING_SWARM)),
        projects=_projects(),
        config=_both_modes(),
        analyzer=_planning_swarm_analyzer(),
        capabilities=READY_ALL,
    )
    assert refusals == []
    assert resolved is not None
    assert resolved.mode == "research"
    assert resolved.size == "large"
    assert resolved.plan_requested is True
    assert resolved.output_stores == PLANNING_STORES


def test_planning_swarm_refuses_when_plan_mode_is_disabled() -> None:
    decision = decide_sase_block(
        _request(sase_block=present_block(PLANNING_SWARM)),
        projects=_projects(),
        config=_both_modes(modes={"plan": False, "research": True}),
        analyzer=_planning_swarm_analyzer(),
        capabilities=READY_ALL,
    )
    assert decision.resolved is None
    assert [r.code for r in decision.refusals] == ["mode_disabled"]
    assert "bob_sase.modes.plan" in decision.refusals[0].message
    # The refused recipe still reports its own derived decision.
    assert decision.derived is not None
    assert decision.facts is decision.derived
    assert decision.derived.mode == "research"
    assert decision.derived.size == "large"
    assert decision.derived.output_stores == PLANNING_STORES
    assert decision.route is not None


def test_planning_swarm_refuses_when_research_mode_is_disabled() -> None:
    _, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(PLANNING_SWARM)),
        projects=_projects(),
        config=_both_modes(modes={"plan": True, "research": False}),
        analyzer=_planning_swarm_analyzer(),
        capabilities=READY_ALL,
    )
    assert resolved is None
    assert [r.code for r in refusals] == ["mode_disabled"]
    assert "bob_sase.modes.research" in refusals[0].message


def test_planning_swarm_refuses_both_disabled_modes() -> None:
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(PLANNING_SWARM)),
        projects=_projects(),
        config=_both_modes(modes={"plan": False, "research": False}),
        analyzer=_planning_swarm_analyzer(),
        capabilities=READY_ALL,
    )
    messages = [r.message for r in refusals]
    assert [r.code for r in refusals] == ["mode_disabled", "mode_disabled"]
    assert any("bob_sase.modes.research" in m for m in messages)
    assert any("bob_sase.modes.plan" in m for m in messages)


def test_planning_swarm_without_enforcement_refuses_once() -> None:
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(PLANNING_SWARM)),
        projects=_projects(),
        config=_both_modes(enforcement={"enabled": False}),
        analyzer=_planning_swarm_analyzer(),
        capabilities=READY_ALL,
    )
    assert [r.code for r in refusals] == ["enforcement_required"]


def test_plan_block_without_enforcement_keeps_plan_copy() -> None:
    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: _direct_facts()},
        results={
            text: _direct_facts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(text)),
        projects=_projects(),
        config=_both_modes(enforcement={"enabled": False}),
        analyzer=analyzer,
        capabilities=READY_ALL,
    )
    assert [r.code for r in refusals] == ["plan_enforcement_required"]


def test_planning_swarm_without_delegated_close_refuses() -> None:
    caps = ModeCapabilities(
        READY_ENFORCEMENT, PlanSupport(False), ResearchSupport(True, True), True
    )
    _, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(PLANNING_SWARM)),
        projects=_projects(),
        config=_both_modes(),
        analyzer=_planning_swarm_analyzer(),
        capabilities=caps,
    )
    assert resolved is None
    assert [r.code for r in refusals] == ["delegated_close_unavailable"]


def test_planning_swarm_needs_research_support_and_enforcement_too() -> None:
    caps = ModeCapabilities(
        EnforcementSupport(False, True),
        PlanSupport(True),
        ResearchSupport(False, True),
        True,
    )
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(PLANNING_SWARM)),
        projects=_projects(),
        config=_both_modes(),
        analyzer=_planning_swarm_analyzer(),
        capabilities=caps,
    )
    assert [r.code for r in refusals] == [
        "enforcement_support_unavailable",
        "research_lookup_unavailable",
    ]


def test_planning_swarm_probes_plan_support_when_only_research_was_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bob_sase import enforcement

    seen: list[dict[str, Any]] = []

    def _probe(**kwargs: Any) -> ModeCapabilities:
        seen.append(kwargs)
        return ModeCapabilities(READY_ENFORCEMENT, PlanSupport(False), None, None)

    monkeypatch.setattr(enforcement, "detect_mode_capabilities", _probe)
    _, _, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(PLANNING_SWARM)),
        projects=_projects(),
        config=_both_modes(),
        analyzer=_planning_swarm_analyzer(),
        capabilities=READY_RESEARCH,
    )
    assert seen and seen[0]["plan_enabled"] is True
    assert [r.code for r in refusals] == ["delegated_close_unavailable"]


def test_non_planning_swarm_stays_medium_and_ignores_plan_mode() -> None:
    _, resolved, refusals = analyze_request_sase_block(
        _request(sase_block=present_block(PLANNING_SWARM)),
        projects=_projects(),
        config=_both_modes(modes={"plan": False, "research": True}),
        analyzer=_planning_swarm_analyzer(plan=False),
        capabilities=READY_RESEARCH,
    )
    assert refusals == []
    assert resolved is not None
    assert resolved.mode == "research"
    assert resolved.size == "medium"
    assert resolved.plan_requested is False
    assert resolved.output_stores == ("beads", "research", "agents")


def test_decision_has_no_derived_facts_before_pass_two() -> None:
    decision = decide_sase_block(
        _request(sase_block=invalid_block("unclosed_sase_block")),
        projects=_projects(),
        config=_config(),
        analyzer=FakeSaseBlockAnalyzer(),
        capabilities=READY_ALL,
    )
    assert decision.facts is None
    assert decision.route is None
    assert [r.code for r in decision.refusals] == ["unclosed_sase_block"]


def test_absent_block_defaults_to_medium() -> None:
    decision = decide_sase_block(
        _request(mode="agent"),
        projects=_projects(),
        config=_config(),
        capabilities=READY_ALL,
    )
    assert decision.resolved is not None
    assert decision.resolved.size == "medium"
    assert decision.derived is None
