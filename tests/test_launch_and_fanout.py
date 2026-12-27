"""Launch facts (with the agent_meta.json fallback) and the bind-once rule."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bob_sase.fanout import (
    LEAD_SUFFIX,
    LINKER_SUFFIX,
    decide,
    is_fanout,
    lead_of,
    linker_of,
    planner_of,
    role_of,
)
from bob_sase.launch import (
    LaunchFacts,
    project_label,
    resolve_launch,
    run_key_for,
)
from bob_sase.swarm_owner import swarm_has_planner
from fakes.fake_agents import FakeAgents

PROJECT_FILE = "/p/gh_bobs-org__bob-cli/gh_bobs-org__bob-cli.sase"


def _artifacts(tmp_path: Path, meta: object | None = None) -> Path:
    artifacts = tmp_path / "artifacts" / "20261214183300"
    artifacts.mkdir(parents=True)
    if meta is not None:
        text = meta if isinstance(meta, str) else json.dumps(meta)
        (artifacts / "agent_meta.json").write_text(text)
    return artifacts


def test_facts_from_env_and_agent_meta(tmp_path: Path) -> None:
    artifacts = _artifacts(
        tmp_path,
        {
            "name": "from-meta",
            "model": "opus",
            "agent_clan": "research.6t",
            "clan_tribe": "research",
            "workspace_num": 3,
        },
    )
    facts = resolve_launch(
        {
            "SASE_AGENT_NAME": "bob-cli-k3",
            "SASE_ARTIFACTS_DIR": str(artifacts),
            "SASE_AGENT_PROJECT_FILE": PROJECT_FILE,
        }
    )
    assert facts.agent == "bob-cli-k3"
    assert facts.agent_source == "env"
    assert facts.run == "20261214183300"
    assert facts.model == "opus"
    assert facts.project == "bob-cli"
    assert facts.project_key == "gh_bobs-org__bob-cli"
    assert facts.clan == "research.6t"
    assert facts.clan_tribe == "research"
    assert facts.artifacts_dir == artifacts
    assert facts.meta["workspace_num"] == 3
    assert facts.clan_members == ()


@pytest.mark.parametrize(
    ("stored", "members"),
    [
        (["research.6t.cdx", "research.6t.plan"],) * 2,
        ("research.6t.plan", []),
        (["research.6t.plan", 3], []),
        (None, []),
    ],
)
def test_clan_members_are_read_only_as_a_whole_list(
    tmp_path: Path, stored: object, members: list[str]
) -> None:
    artifacts = _artifacts(tmp_path, {"name": "a", "agent_clan_members": stored})
    facts = resolve_launch({"SASE_ARTIFACTS_DIR": str(artifacts)})
    assert facts.clan_members == tuple(members)


@pytest.mark.parametrize(
    ("stored", "tribe"),
    [
        ({"agent_clan_tribe": "research"}, "research"),
        # The declaration beats a tribe inherited from an earlier generation.
        ({"agent_clan_tribe": "research", "clan_tribe": "epic"}, "research"),
        ({"agent_clan_tribe": " ", "clan_tribe": "epic"}, "epic"),
        ({"agent_clan_tribe": 3}, None),
    ],
)
def test_the_tribe_a_launch_declares_beats_the_one_it_inherits(
    tmp_path: Path, stored: dict[str, object], tribe: str | None
) -> None:
    artifacts = _artifacts(tmp_path, {"name": "a", **stored})
    facts = resolve_launch({"SASE_ARTIFACTS_DIR": str(artifacts)})
    assert facts.clan_tribe == tribe


def test_agent_name_falls_back_to_agent_meta(tmp_path: Path) -> None:
    artifacts = _artifacts(
        tmp_path, {"name": "bob-cli-k3", "project_file": "/p/home/home.sase"}
    )
    facts = resolve_launch(
        {"SASE_ARTIFACTS_DIR": str(artifacts), "SASE_AGENT_NAME": ""}
    )
    assert facts.agent == "bob-cli-k3"
    assert facts.agent_source == "agent_meta.json"
    assert facts.project == "home"
    assert facts.project_key == "home"


@pytest.mark.parametrize("meta", [None, "not json", "[1, 2]", {"name": "  "}])
def test_no_name_anywhere(tmp_path: Path, meta: object | None) -> None:
    artifacts = _artifacts(tmp_path, meta)
    facts = resolve_launch({"SASE_ARTIFACTS_DIR": str(artifacts)})
    assert facts.project_key is None
    assert facts.agent is None
    assert facts.agent_source is None
    assert facts.clan is None and facts.model is None
    assert facts.clan_tribe is None


def test_without_artifacts_dir_the_timestamp_is_the_run() -> None:
    facts = resolve_launch(
        {"SASE_AGENT_NAME": "a", "SASE_AGENT_TIMESTAMP": "20261214183300"}
    )
    assert facts.run == "20261214183300"
    assert facts.artifacts_dir is None
    assert resolve_launch({}).run is None


def test_run_key_and_project_label() -> None:
    assert run_key_for(Path("/x/ace-run/202612/14/20261214183300")) == "20261214183300"
    assert project_label("gh_bbugyi200__dev") == "dev"
    assert project_label("gh_sase-org__sase") == "sase"
    assert project_label("home") == "home"
    assert project_label("odd__") == "odd__"


# --------------------------------------------------------------------------- #
# The bind-once rule
# --------------------------------------------------------------------------- #


def test_a_single_launch_binds_itself() -> None:
    decision = decide("bob-cli-k3", None)
    assert decision.binds
    assert decision.lead == "bob-cli-k3"
    assert decision.clan is None


@pytest.mark.parametrize(
    ("clan", "tribe", "listed"),
    [
        ("research.6t", "research", False),
        ("research.6t", None, False),
        # A swarm named after its bead, or with an auto name.
        ("dev-7.2", "research", False),
        ("dev-7.2", None, True),
        ("km", "research", False),
        ("km", None, True),
    ],
)
def test_a_research_swarm_binds_exactly_once_through_its_final(
    clan: str, tribe: str | None, listed: bool
) -> None:
    members = [
        f"{clan}.{name}"
        for name in ("cdx", "cld", "grk", "mus", "final", "image", "linker")
    ]
    recorded = members if listed else ()
    decisions = [decide(member, clan, tribe, recorded) for member in members]
    binders = [d for d in decisions if d.binds]
    assert len(binders) == 1
    assert binders[0].lead == f"{clan}.{LEAD_SUFFIX}" == lead_of(clan)
    assert binders[0].clan == clan
    skipped = [d for d in decisions if not d.binds]
    assert all(d.lead == f"{clan}.final" for d in skipped)
    assert f"fan-out member of swarm {clan}" in skipped[0].reason


def test_a_planning_swarm_binds_exactly_once_through_its_planner() -> None:
    clan = "research.6t"
    members = ["cdx", "final", "image", "audio", "linker", "plan"]
    decisions = [
        decide(f"{clan}.{member}", clan, "research", planner=True) for member in members
    ]
    assert [d.binds for d in decisions] == [False] * 5 + [True]
    assert {d.lead for d in decisions} == {planner_of(clan)} == {"research.6t.plan"}
    assert "its planner research.6t.plan binds" in decisions[1].reason
    # A clan that is not a swarm never defers to a planner.
    assert decide("beads-2.land", "beads-2", "epic", planner=True).binds


def _facts(
    agent: str,
    *,
    members: tuple[str, ...] = (),
    generation: str | None = "G1",
) -> LaunchFacts:
    meta = {} if generation is None else {"agent_clan_generation": generation}
    return LaunchFacts(
        agent=agent,
        run="r",
        model=None,
        project=None,
        clan="research.6t",
        artifacts_dir=None,
        clan_tribe="research",
        meta=meta,
        clan_members=members,
    )


def test_the_launch_member_list_answers_before_any_planner_is_indexed() -> None:
    agents = FakeAgents()
    with_planner = ("research.6t.cdx", "research.6t.final", "research.6t.plan")
    assert swarm_has_planner(_facts("research.6t.cdx", members=with_planner), agents)
    assert (
        swarm_has_planner(_facts("research.6t.cdx", members=with_planner[:2]), agents)
        is False
    )
    assert swarm_has_planner(_facts("research.6t.plan"), agents) is True
    assert agents.finds == []


@pytest.mark.parametrize(
    ("found", "caller_generation", "expected"),
    [
        ({"agent_clan": "research.6t", "agent_clan_generation": "G1"}, "G1", True),
        ({"agent_clan": "research.6t", "agent_clan_generation": "G0"}, "G1", False),
        ({"agent_clan": "research.6t"}, "G1", False),
        ({"agent_clan": "research.6t", "agent_clan_generation": "G1"}, None, False),
        (None, "G1", False),
    ],
)
def test_without_a_member_list_only_a_same_generation_planner_counts(
    tmp_path: Path,
    found: dict[str, str] | None,
    caller_generation: str | None,
    expected: bool,
) -> None:
    agents = FakeAgents()
    if found is not None:
        (tmp_path / "agent_meta.json").write_text(json.dumps(found))
        agents.seed("research.6t.plan", artifacts_dir=tmp_path, is_done=True)
    facts = _facts("research.6t.final", generation=caller_generation)
    assert swarm_has_planner(facts, agents) is expected


def test_an_unavailable_planner_lookup_is_unknown_not_absent() -> None:
    agents = FakeAgents(unavailable=True)
    assert swarm_has_planner(_facts("research.6t.final"), agents) is None


@pytest.mark.parametrize(
    ("agent", "clan", "tribe"),
    [
        ("beads-2.land", "beads-2", "epic"),
        ("beads-2.7", "beads-2", "epic"),
        ("triage.4", "triage", "chop"),
        ("beads-2.land", "beads-2", None),  # older SASE: not a research.<id> clan
        ("research.6t.cdx", "research.6t", "epic"),  # the tribe beats the name
    ],
)
def test_a_clan_that_is_not_a_swarm_binds_each_member(
    agent: str, clan: str, tribe: str | None
) -> None:
    decision = decide(agent, clan, tribe)
    assert decision.binds
    assert decision.lead == agent
    assert decision.clan is None
    assert (
        f"{clan} is a" in decision.reason and "not a fan-out swarm" in decision.reason
    )


def test_an_epic_that_a_swarm_planned_binds_each_phase() -> None:
    """The epic of bead ``dev-7`` is ``dev-7.1``, next to its swarm ``dev-7``."""
    members = ("dev-7.1.1", "dev-7.1.2", "dev-7.1.land")
    for tribe in ("epic", None):
        for agent in members:
            decision = decide(agent, "dev-7.1", tribe, members)
            assert decision.binds and decision.clan is None
            assert decision.lead == agent
            assert role_of(agent, "dev-7.1", tribe, members) == "single"


def test_which_clans_are_swarms() -> None:
    assert is_fanout("research.6t", "research")
    assert is_fanout("research.6t")
    assert is_fanout("anything", "research")
    assert not is_fanout("research")  # no swarm id
    assert not is_fanout("research.")
    assert not is_fanout("beads-2", None)
    assert not is_fanout("beads-2", "epic")
    assert not is_fanout(None, "research")
    # The member list decides only while no tribe is recorded.
    assert is_fanout("dev-7", None, ("dev-7.cdx", "dev-7.final"))
    assert not is_fanout("dev-7", None, ("dev-7.cdx", "dev-7.1.final"))
    assert not is_fanout("dev-7", "epic", ("dev-7.final",))
    assert not is_fanout(None, None, ("dev-7.final",))


def test_a_swarm_without_a_final_never_binds_automatically() -> None:
    assert not decide("research.6t.cdx", "research.6t", "research").binds


def test_linker_suffix_names_the_canonical_report_publisher() -> None:
    assert LINKER_SUFFIX == "linker"
    assert linker_of("research.6t") == "research.6t.linker"
    assert lead_of("research.6t") == "research.6t.final"


@pytest.mark.parametrize(
    ("agent", "clan", "tribe", "role"),
    [
        ("bob-cli-k3", None, None, "single"),
        ("beads-2.land", "beads-2", "epic", "single"),
        ("research.6t.final", "research.6t", "research", "lead"),
        ("research.6t.final", "research.6t", None, "lead"),
        ("research.6t.linker", "research.6t", "research", "linker"),
        ("research.6t.linker", "research.6t", None, "linker"),
        ("research.6t.cdx", "research.6t", "research", "member"),
        ("research.6t.plan", "research.6t", "research", "planner"),
        ("research.6t.cdx", "research.6t", "epic", "single"),
    ],
)
def test_role_classifier(
    agent: str, clan: str | None, tribe: str | None, role: str
) -> None:
    assert role_of(agent, clan, tribe) == role


@pytest.mark.parametrize("clan", ["dev-7.2", "km"])
def test_roles_come_from_the_member_list_without_a_tribe(clan: str) -> None:
    roles = {"cdx": "member", "final": "lead", "linker": "linker", "plan": "planner"}
    members = [f"{clan}.{name}" for name in roles]
    assert [role_of(name, clan, None, members) for name in members] == list(
        roles.values()
    )
