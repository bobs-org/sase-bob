"""The ``bob_sase:`` config block."""

from __future__ import annotations

import json
import sys
from importlib import resources

import pytest
import yaml
from jsonschema import Draft7Validator
from jsonschema.exceptions import ValidationError

from bob_sase import config as config_mod
from bob_sase.config import (
    DISPATCH_KEYS,
    ENFORCEMENT_KEYS,
    EVIDENCE_LINKS_KEYS,
    GATEWAY_KEYS,
    KNOWN_KEYS,
    LINKED_TASKS_KEYS,
    LIVE_UPDATES_KEYS,
    MODES_KEYS,
    RESEARCH_KEYS,
    STANDING_TASKS_KEYS,
    SWARMS_KEYS,
    DispatchConfig,
    EnforcementConfig,
    EvidenceLinksConfig,
    GatewayConfig,
    LinkedTasksConfig,
    LiveUpdatesConfig,
    ModesConfig,
    ResearchConfig,
    StandingTasksConfig,
    SwarmsConfig,
    load_config,
    load_packaged_defaults,
    parse_config,
)

INERT_DISPATCH = {
    "enabled": False,
    "tick_launch_cap": 5,
    "batch_gate_over": 5,
    "settle_seconds": 10,
    "heartbeat_seconds": 600,
    "rest_seconds": 300,
    "held_revoke_hours": 24,
    "max_failed_launches": 2,
    "default_model": "",
}
INERT_ENFORCEMENT = {"enabled": False}
INERT_MODES = {"plan": False, "research": False}
INERT_RESEARCH = {"linker": False}
INERT_GATEWAY = {"gate_id": False}
INERT_EVIDENCE_LINKS = {"enabled": True, "budget_seconds": 30}
INERT_LINKED_TASKS = {"enabled": True}
INERT_LIVE_UPDATES = {"enabled": False}
STANDING_TASKS = {"agent": True}
DEFAULT_SWARMS = {"enabled": True, "ask_over": 8}


def test_packaged_defaults_are_clean_and_fail_closed() -> None:
    defaults = load_packaged_defaults()
    assert defaults.issues == ()
    assert defaults.bob_bin == "bob"
    assert defaults.allow_public is False  # no public output ships in the repo
    assert dict(defaults.routes) == {}


def test_packaged_dispatch_defaults_are_inert() -> None:
    defaults = load_packaged_defaults()
    assert defaults.private_sources == ()
    assert defaults.dispatch == DispatchConfig()
    assert defaults.dispatch.enabled is False
    assert defaults.dispatch.summary() == INERT_DISPATCH
    assert defaults.enforcement == EnforcementConfig()
    assert defaults.enforcement.enabled is False
    assert defaults.enforcement.summary() == INERT_ENFORCEMENT
    assert defaults.modes == ModesConfig()
    assert defaults.modes.plan is False
    assert defaults.modes.research is False
    assert defaults.modes.summary() == INERT_MODES
    assert defaults.research == ResearchConfig()
    assert defaults.research.linker is False
    assert defaults.research.summary() == INERT_RESEARCH
    assert defaults.gateway == GatewayConfig()
    assert defaults.gateway.gate_id is False
    assert defaults.gateway.summary() == INERT_GATEWAY
    assert defaults.evidence_links == EvidenceLinksConfig()
    assert defaults.evidence_links.enabled is True
    assert defaults.evidence_links.summary() == INERT_EVIDENCE_LINKS
    assert defaults.linked_tasks == LinkedTasksConfig(enabled=True)
    assert defaults.live_updates == LiveUpdatesConfig(enabled=False)
    assert defaults.standing_tasks == StandingTasksConfig(agent=True)
    assert defaults.swarms == SwarmsConfig(enabled=True, ask_over=8)


def test_default_config_declares_exactly_the_known_keys() -> None:
    text = resources.files("bob_sase").joinpath("default_config.yml").read_text()
    raw = yaml.safe_load(text)
    # `bob_sase:` plus the disabled dispatch routines (test_tick.py, test_lane.py).
    assert list(raw) == ["bob_sase", "axe"]
    assert list(raw["axe"]) == ["routines"]
    assert list(raw["axe"]["routines"]) == ["bob_dispatch", "bob_dispatch_lane"]
    assert tuple(raw["bob_sase"]) == KNOWN_KEYS
    assert tuple(raw["bob_sase"]["dispatch"]) == DISPATCH_KEYS
    assert tuple(raw["bob_sase"]["enforcement"]) == ENFORCEMENT_KEYS
    assert tuple(raw["bob_sase"]["modes"]) == MODES_KEYS
    assert tuple(raw["bob_sase"]["research"]) == RESEARCH_KEYS
    assert tuple(raw["bob_sase"]["gateway"]) == GATEWAY_KEYS
    assert tuple(raw["bob_sase"]["evidence_links"]) == EVIDENCE_LINKS_KEYS
    assert tuple(raw["bob_sase"]["linked_tasks"]) == LINKED_TASKS_KEYS
    assert tuple(raw["bob_sase"]["live_updates"]) == LIVE_UPDATES_KEYS
    assert tuple(raw["bob_sase"]["standing_tasks"]) == STANDING_TASKS_KEYS
    assert tuple(raw["bob_sase"]["swarms"]) == SWARMS_KEYS


def test_packaged_config_schema_matches_the_config_contract() -> None:
    schema_text = resources.files("bob_sase").joinpath("config.schema.json").read_text()
    schema = json.loads(schema_text)
    Draft7Validator.check_schema(schema)
    bob_schema = schema["properties"]["bob_sase"]
    properties = bob_schema["properties"]
    from bob_sase.config import RETIRED_DISPATCH_KEYS, RETIRED_KEYS

    assert set(properties) == set(KNOWN_KEYS) | set(RETIRED_KEYS)
    assert properties["dispatch_ok"].get("deprecated") is True
    assert properties["public_ok"].get("deprecated") is True
    assert "default" not in properties["dispatch_ok"]
    assert "default" not in properties["public_ok"]
    dispatch = properties["dispatch"]["properties"]
    assert set(dispatch) == set(DISPATCH_KEYS) | set(RETIRED_DISPATCH_KEYS)
    for key in RETIRED_DISPATCH_KEYS:
        assert dispatch[key].get("deprecated") is True
        assert "default" not in dispatch[key]
    assert set(properties["enforcement"]["properties"]) == set(ENFORCEMENT_KEYS)
    assert set(properties["modes"]["properties"]) == set(MODES_KEYS)
    assert set(properties["research"]["properties"]) == set(RESEARCH_KEYS)
    assert set(properties["gateway"]["properties"]) == set(GATEWAY_KEYS)
    assert set(properties["evidence_links"]["properties"]) == set(EVIDENCE_LINKS_KEYS)
    assert set(properties["linked_tasks"]["properties"]) == set(LINKED_TASKS_KEYS)
    assert set(properties["live_updates"]["properties"]) == set(LIVE_UPDATES_KEYS)
    assert set(properties["standing_tasks"]["properties"]) == set(STANDING_TASKS_KEYS)
    swarms = properties["swarms"]["properties"]
    assert {key: swarms[key]["default"] for key in SWARMS_KEYS} == DEFAULT_SWARMS
    allow_description = properties["allow_public"]["description"].casefold()
    assert "public" in allow_description
    assert properties["allow_public"]["type"] == "boolean"

    defaults_text = (
        resources.files("bob_sase").joinpath("default_config.yml").read_text()
    )
    defaults = yaml.safe_load(defaults_text)
    validator = Draft7Validator(bob_schema)
    validator.validate(defaults["bob_sase"])
    validator.validate(
        {
            **defaults["bob_sase"],
            "allow_public": True,
            "routes": {"gkeep": "bob-cli"},
            "private_sources": ["health"],
            "dispatch": {
                **defaults["bob_sase"]["dispatch"],
                "enabled": True,
                "default_model": "@xlarge",
            },
            "enforcement": {"enabled": True},
            "modes": {"plan": True, "research": False},
            "research": {"linker": True},
            "gateway": {"gate_id": True},
            "evidence_links": {"enabled": False, "budget_seconds": 5},
            "linked_tasks": {"enabled": False},
            "live_updates": {"enabled": True},
            "standing_tasks": {"agent": False},
            "swarms": {"enabled": True, "ask_over": 0},
        }
    )
    # Retired lists still validate when well-formed (back-compat).
    validator.validate({**defaults["bob_sase"], "public_ok": ["sase"]})
    validator.validate({**defaults["bob_sase"], "dispatch_ok": ["sase"]})
    validator.validate(
        {**defaults["bob_sase"], "dispatch": {"daily_cap": 12, "unreviewed_hold": 8}}
    )


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("typo",), True),
        (("dispatch", "enabeld"), True),
        (("bob_bin",), "  "),
        (("allow_public",), "yes"),
        (("allow_public",), 1),
        (("public_ok",), [""]),
        (("routes",), {"": "sase"}),
        (("routes",), {"stem": "  "}),
        (("dispatch_ok",), "sase"),
        (("dispatch_ok",), [""]),
        (("dispatch", "unreviewed_hold"), 0),
        (("dispatch", "daily_cap"), -1),
        (("dispatch", "held_revoke_hours"), 0),
        (("dispatch", "max_failed_launches"), 0),
        (("dispatch", "default_model"), 5),
        (("dispatch", "default_model"), "claude opus"),
        (("dispatch", "default_model"), "@large|@xlarge"),
        (("gateway",), True),
        (("gateway", "gate_id"), "yes"),
        (("evidence_links",), True),
        (("evidence_links", "enabled"), "yes"),
        (("evidence_links", "budget_seconds"), -1),
        (("linked_tasks",), True),
        (("linked_tasks", "enabled"), "yes"),
        (("live_updates",), True),
        (("live_updates", "enabled"), "yes"),
        (("standing_tasks",), True),
        (("standing_tasks", "agent"), "yes"),
        (("swarms",), True),
        (("swarms", "enabled"), "yes"),
        (("swarms", "ask_over"), -1),
    ],
)
def test_config_schema_rejects_invalid_plugin_values(
    path: tuple[str, ...], value: object
) -> None:
    schema = json.loads(
        resources.files("bob_sase").joinpath("config.schema.json").read_text()
    )["properties"]["bob_sase"]
    config: dict[str, object] = {
        "bob_bin": "bob",
        "allow_public": False,
        "routes": {},
        "private_sources": [],
        "dispatch": dict(INERT_DISPATCH),
        "enforcement": dict(INERT_ENFORCEMENT),
        "modes": dict(INERT_MODES),
        "research": dict(INERT_RESEARCH),
        "gateway": dict(INERT_GATEWAY),
        "evidence_links": dict(INERT_EVIDENCE_LINKS),
        "linked_tasks": dict(INERT_LINKED_TASKS),
        "live_updates": dict(INERT_LIVE_UPDATES),
        "standing_tasks": dict(STANDING_TASKS),
        "swarms": dict(DEFAULT_SWARMS),
    }
    target = config
    for key in path[:-1]:
        child = target[key]
        assert isinstance(child, dict)
        target = child
    target[path[-1]] = value
    with pytest.raises(ValidationError):
        Draft7Validator(schema).validate(config)


def test_custom_values() -> None:
    config = parse_config(
        {
            "bob_bin": " ~/bin/bob ",
            "allow_public": True,
            "routes": {"gkeep": "bob-cli"},
        },
        source="test",
    )
    assert config.bob_bin == "~/bin/bob"
    assert config.allow_public is True
    assert dict(config.routes) == {"gkeep": "bob-cli"}
    assert config.issues == ()
    assert config.summary() == {
        "source": "test",
        "bob_bin": "~/bin/bob",
        "allow_public": True,
        "routes": {"gkeep": "bob-cli"},
        "private_sources": [],
        "dispatch": INERT_DISPATCH,
        "enforcement": INERT_ENFORCEMENT,
        "modes": INERT_MODES,
        "research": INERT_RESEARCH,
        "gateway": INERT_GATEWAY,
        "evidence_links": INERT_EVIDENCE_LINKS,
        "linked_tasks": INERT_LINKED_TASKS,
        "live_updates": INERT_LIVE_UPDATES,
        "standing_tasks": STANDING_TASKS,
        "swarms": DEFAULT_SWARMS,
        "issues": [],
    }


def test_custom_dispatch_values() -> None:
    config = parse_config(
        {
            "allow_public": True,
            "private_sources": ["health", "journal"],
            "dispatch": {
                "enabled": True,
                "tick_launch_cap": 1,
                "batch_gate_over": 2,
                "settle_seconds": 0,
                "heartbeat_seconds": 0,
                "held_revoke_hours": 6,
                "max_failed_launches": 1,
                "default_model": " @xlarge ",
            },
        },
        source="test",
    )
    assert config.issues == ()
    assert config.allow_public is True
    assert config.private_sources == ("health", "journal")
    assert config.dispatch == DispatchConfig(
        enabled=True,
        tick_launch_cap=1,
        batch_gate_over=2,
        settle_seconds=0,
        heartbeat_seconds=0,
        held_revoke_hours=6,
        max_failed_launches=1,
        default_model="@xlarge",
    )
    summary = config.summary()
    assert summary["allow_public"] is True
    assert summary["private_sources"] == ["health", "journal"]
    assert summary["dispatch"]["enabled"] is True


def test_a_partial_dispatch_block_keeps_the_other_defaults() -> None:
    config = parse_config({"dispatch": {"tick_launch_cap": 3}}, source="test")
    assert config.issues == ()
    assert config.dispatch.tick_launch_cap == 3
    assert config.dispatch.enabled is False
    assert config.dispatch.settle_seconds == 10
    assert config.dispatch.heartbeat_seconds == 600


@pytest.mark.parametrize(
    ("dispatch", "issue"),
    [
        ({"enabled": "yes"}, "bob_sase.dispatch.enabled: expected true or false"),
        ({"enabled": 1}, "bob_sase.dispatch.enabled: expected true or false"),
        (
            {"tick_launch_cap": -1},
            "bob_sase.dispatch.tick_launch_cap: expected a whole number",
        ),
        (
            {"tick_launch_cap": True},
            "bob_sase.dispatch.tick_launch_cap: expected a whole number",
        ),
        (
            {"tick_launch_cap": 2.5},
            "bob_sase.dispatch.tick_launch_cap: expected a whole number",
        ),
        (
            {"rest_seconds": 301},
            "bob_sase.dispatch.rest_seconds: expected a whole number from 0 to 300",
        ),
        (
            {"rest_seconds": True},
            "bob_sase.dispatch.rest_seconds: expected a whole number from 0 to 300",
        ),
        (
            {"heartbeat_seconds": -1},
            "bob_sase.dispatch.heartbeat_seconds: expected a whole number",
        ),
        (
            {"held_revoke_hours": 0},
            "bob_sase.dispatch.held_revoke_hours: expected a whole number of at "
            "least 1",
        ),
        (
            {"max_failed_launches": 0},
            "bob_sase.dispatch.max_failed_launches: expected a whole number of "
            "at least 1",
        ),
        ({"default_model": 5}, "bob_sase.dispatch.default_model: expected a model"),
        (
            {"default_model": "claude opus"},
            "bob_sase.dispatch.default_model: expected one model",
        ),
        (
            {"default_model": "@large|@xlarge"},
            "bob_sase.dispatch.default_model: expected one model",
        ),
    ],
)
def test_a_bad_dispatch_value_keeps_its_default(
    dispatch: dict[str, object], issue: str
) -> None:
    config = parse_config({"dispatch": dispatch}, source="test")
    assert len(config.issues) == 1
    assert config.issues[0].startswith(issue)
    assert config.issues[0].endswith("using the default")
    (key,) = dispatch
    assert getattr(config.dispatch, key) == getattr(DispatchConfig(), key)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_an_unset_default_model_is_empty_and_clean(value: str | None) -> None:
    config = parse_config({"dispatch": {"default_model": value}}, source="test")
    assert config.issues == ()
    assert config.dispatch.default_model == ""


@pytest.mark.parametrize(
    "value",
    ["", "@xlarge", " @xlarge ", "claude/opus@high", 5, "a b", "a\nb", "a|b", "a||b"],
)
def test_the_default_model_schema_agrees_with_the_parser(value: object) -> None:
    schema = json.loads(
        resources.files("bob_sase").joinpath("config.schema.json").read_text()
    )["properties"]["bob_sase"]
    block = {"dispatch": {"default_model": value}}
    parsed = parse_config(block, source="test")
    assert Draft7Validator(schema).is_valid(block) is (parsed.issues == ())


def test_dispatch_problems_report_without_breaking_the_rest() -> None:
    config = parse_config(
        {"dispatch": {"enabeld": True, "tick_launch_cap": 2}, "dispatch_okk": []},
        source="test",
    )
    assert config.issues == (
        "bob_sase.dispatch_okk: unknown key (did you mean `dispatch`?); it is ignored",
        "bob_sase.dispatch.enabeld: unknown key (did you mean `enabled`?); it is "
        "ignored",
    )
    assert config.dispatch.enabled is False  # a typo never turns intake on
    assert config.dispatch.tick_launch_cap == 2
    flat = parse_config({"dispatch": True}, source="test")
    assert flat.issues == (
        "bob_sase.dispatch: expected a mapping, got bool; using the defaults",
    )
    assert flat.dispatch == DispatchConfig()


def test_custom_enforcement_values() -> None:
    config = parse_config({"enforcement": {"enabled": True}}, source="test")
    assert config.issues == ()
    assert config.enforcement.enabled is True
    assert config.summary()["enforcement"] == {"enabled": True}
    bad = parse_config({"enforcement": {"enabled": "yes"}}, source="test")
    assert bad.enforcement.enabled is False
    assert bad.issues[0].startswith(
        "bob_sase.enforcement.enabled: expected true or false"
    )
    typo = parse_config({"enforcement": {"enabeld": True}}, source="test")
    assert typo.enforcement.enabled is False
    assert "bob_sase.enforcement.enabeld" in typo.issues[0]


def test_custom_gateway_values() -> None:
    config = parse_config({"gateway": {"gate_id": True}}, source="test")
    assert config.issues == ()
    assert config.gateway.gate_id is True
    assert config.summary()["gateway"] == {"gate_id": True}
    bad = parse_config({"gateway": {"gate_id": "yes"}}, source="test")
    assert bad.gateway.gate_id is False
    assert bad.issues[0].startswith("bob_sase.gateway.gate_id: expected true or false")
    typo = parse_config({"gateway": {"gateid": True}}, source="test")
    assert typo.gateway.gate_id is False
    assert "bob_sase.gateway.gateid" in typo.issues[0]
    flat = parse_config({"gateway": True}, source="test")
    assert flat.gateway == GatewayConfig()
    assert flat.issues == (
        "bob_sase.gateway: expected a mapping, got bool; using the defaults",
    )


def test_the_standing_tasks_block() -> None:
    off = parse_config({"standing_tasks": {"agent": False}}, source="test")
    assert off.standing_tasks.agent is False and off.issues == ()
    for bad in (True, {"agnet": False}, {"agent": "no"}):
        config = parse_config({"standing_tasks": bad}, source="test")
        assert config.standing_tasks.agent is True and len(config.issues) == 1


def test_the_swarms_block() -> None:
    off = parse_config({"swarms": {"enabled": False, "ask_over": 3}}, source="test")
    assert off.issues == () and off.swarms == SwarmsConfig(enabled=False, ask_over=3)
    for bad in (
        True,
        {"enabeld": True},
        {"enabled": "yes"},
        {"ask_over": -1},
        {"ask_over": True},
    ):
        config = parse_config({"swarms": bad}, source="test")
        assert config.swarms == SwarmsConfig() and len(config.issues) == 1
        assert config.issues[0].startswith("bob_sase.swarms")


def test_the_linked_tasks_switch() -> None:
    off = parse_config({"linked_tasks": {"enabled": False}}, source="test")
    assert off.linked_tasks.enabled is False and off.issues == ()
    assert off.summary()["linked_tasks"] == {"enabled": False}

    for block, issue in (
        ({"enabled": "no"}, "bob_sase.linked_tasks.enabled: expected true or false"),
        ({"enabeld": False}, "bob_sase.linked_tasks.enabeld: unknown key"),
        (False, "bob_sase.linked_tasks: expected a mapping, got bool"),
    ):
        bad = parse_config({"linked_tasks": block}, source="test")
        assert bad.linked_tasks.enabled is True
        assert bad.issues[0].startswith(issue)


def test_the_live_updates_switch() -> None:
    on = parse_config({"live_updates": {"enabled": True}}, source="test")
    assert on.live_updates.enabled is True and on.issues == ()
    assert on.summary()["live_updates"] == {"enabled": True}

    for block, issue in (
        ({"enabled": "yes"}, "bob_sase.live_updates.enabled: expected true or false"),
        ({"enabeld": True}, "bob_sase.live_updates.enabeld: unknown key"),
        (True, "bob_sase.live_updates: expected a mapping, got bool"),
    ):
        bad = parse_config({"live_updates": block}, source="test")
        assert bad.live_updates.enabled is False
        assert bad.issues[0].startswith(issue)


def test_custom_evidence_links_values() -> None:
    config = parse_config(
        {"evidence_links": {"enabled": False, "budget_seconds": 5}}, source="test"
    )
    assert config.issues == ()
    assert config.evidence_links == EvidenceLinksConfig(enabled=False, budget_seconds=5)
    assert config.summary()["evidence_links"] == {
        "enabled": False,
        "budget_seconds": 5,
    }
    bad = parse_config({"evidence_links": {"enabled": "yes"}}, source="test")
    assert bad.evidence_links.enabled is True
    assert bad.issues[0].startswith(
        "bob_sase.evidence_links.enabled: expected true or false"
    )
    bad_budget = parse_config({"evidence_links": {"budget_seconds": -1}}, source="test")
    assert bad_budget.evidence_links.budget_seconds == 30
    assert bad_budget.issues[0].startswith(
        "bob_sase.evidence_links.budget_seconds: expected a whole number"
    )
    typo = parse_config({"evidence_links": {"enabeld": True}}, source="test")
    assert typo.evidence_links.enabled is True
    assert "bob_sase.evidence_links.enabeld" in typo.issues[0]
    flat = parse_config({"evidence_links": True}, source="test")
    assert flat.evidence_links == EvidenceLinksConfig()
    assert flat.issues == (
        "bob_sase.evidence_links: expected a mapping, got bool; using the defaults",
    )


def test_custom_modes_and_research_values() -> None:
    config = parse_config(
        {
            "modes": {"plan": True, "research": True},
            "research": {"linker": True},
        },
        source="test",
    )
    assert config.issues == ()
    assert config.modes == ModesConfig(plan=True, research=True)
    assert config.research == ResearchConfig(linker=True)
    assert config.summary()["modes"] == {"plan": True, "research": True}
    assert config.summary()["research"] == {"linker": True}

    partial = parse_config({"modes": {"research": True}}, source="test")
    assert partial.issues == ()
    assert partial.modes == ModesConfig(plan=False, research=True)

    bad_modes = parse_config(
        {"modes": {"plan": "yes", "research": 1, "researh": True}}, source="test"
    )
    assert bad_modes.modes == ModesConfig()
    assert len(bad_modes.issues) == 3
    assert any("bob_sase.modes.plan" in issue for issue in bad_modes.issues)
    assert any("bob_sase.modes.research" in issue for issue in bad_modes.issues)
    assert any("did you mean `research`?" in issue for issue in bad_modes.issues)

    flat_modes = parse_config({"modes": True}, source="test")
    assert flat_modes.modes == ModesConfig()
    assert flat_modes.issues == (
        "bob_sase.modes: expected a mapping, got bool; using the defaults",
    )

    bad_research = parse_config(
        {"research": {"linker": "true", "linkr": True}}, source="test"
    )
    assert bad_research.research == ResearchConfig()
    assert len(bad_research.issues) == 2
    assert any("bob_sase.research.linker" in issue for issue in bad_research.issues)
    assert any("did you mean `linker`?" in issue for issue in bad_research.issues)

    flat_research = parse_config({"research": ["linker"]}, source="test")
    assert flat_research.research == ResearchConfig()
    assert flat_research.issues == (
        "bob_sase.research: expected a mapping, got list; using the defaults",
    )


def test_unknown_keys_suggest_a_fix() -> None:
    config = parse_config({"public_okk": ["sase"], "zzz": 1}, source="test")
    assert config.issues == (
        "bob_sase.public_okk: unknown key; it is ignored",
        "bob_sase.zzz: unknown key; it is ignored",
    )


@pytest.mark.parametrize(
    ("block", "issue"),
    [
        ({"bob_bin": ""}, "bob_sase.bob_bin: expected a non-empty string"),
        ({"allow_public": "yes"}, "bob_sase.allow_public: expected true or false"),
        ({"allow_public": 1}, "bob_sase.allow_public: expected true or false"),
        ({"routes": ["sase"]}, "bob_sase.routes: expected a mapping"),
        ({"routes": {"a": ""}}, "bob_sase.routes: expected a mapping"),
        ({"private_sources": [""]}, "bob_sase.private_sources: expected a list"),
    ],
)
def test_bad_values_fall_back_with_an_issue(
    block: dict[str, object], issue: str
) -> None:
    config = parse_config(block, source="test")
    assert len(config.issues) == 1
    assert config.issues[0].startswith(issue)
    assert config.issues[0].endswith("using the default")
    defaults = load_packaged_defaults()
    assert (config.bob_bin, config.allow_public, dict(config.routes)) == (
        defaults.bob_bin,
        defaults.allow_public,
        dict(defaults.routes),
    )
    assert config.private_sources == defaults.private_sources


def test_null_values_mean_default() -> None:
    config = parse_config({"bob_bin": None, "routes": None}, source="test")
    assert config.issues == ()
    assert config.bob_bin == "bob"


def test_non_mapping_block() -> None:
    config = parse_config(["bob"], source="test")
    assert config.issues == ("bob_sase: expected a mapping, got list",)
    assert parse_config(None, source="test").issues == ()


def test_load_config_from_a_given_root() -> None:
    config = load_config({"bob_sase": {"allow_public": True}, "other": 1})
    assert config.source == "sase config"
    assert config.allow_public is True


def test_load_config_reads_the_merged_sase_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sase.config

    monkeypatch.setattr(
        sase.config,
        "load_merged_config",
        lambda: {"bob_sase": {"routes": {"inbox": "dev"}}},
    )
    config = load_config()
    assert config.source == "sase config"
    assert dict(config.routes) == {"inbox": "dev"}

    monkeypatch.setattr(sase.config, "load_merged_config", lambda: ["not", "a", "map"])
    assert load_config().issues == ()


def test_load_config_without_sase_uses_packaged_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "sase.config", None)
    config = load_config()
    assert config.source == "packaged defaults"
    assert config.bob_bin == "bob"
    assert config.dispatch == DispatchConfig()
    assert len(config.issues) == 1
    assert "could not load the merged sase config" in config.issues[0]


def test_module_attribute_is_the_loader_the_cli_calls() -> None:
    # The CLI imports load_config at call time so tests (and future callers)
    # can swap it; keep that seam.
    assert config_mod.load_config is load_config


def test_retired_keys_are_ignored_with_one_issue_each() -> None:
    config = parse_config(
        {"dispatch_ok": ["sase"], "public_ok": ["sase"], "allow_public": True},
        source="test",
    )
    assert config.allow_public is False
    assert len(config.issues) == 2
    assert any("bob_sase.dispatch_ok is retired" in i for i in config.issues)
    assert any("bob_sase.public_ok is retired" in i for i in config.issues)
    assert any("remove it to clear this warning" in i for i in config.issues)
    # Any type is ignored with a single issue, never a type error as well.
    weird = parse_config({"dispatch_ok": 123, "public_ok": "sase"}, source="test")
    assert len(weird.issues) == 2
    assert weird.allow_public is False


def test_retired_dispatch_limits_are_ignored_with_one_issue_each() -> None:
    config = parse_config(
        {
            "dispatch": {
                "enabled": True,
                "daily_cap": 12,
                "unreviewed_hold": 8,
                "tick_launch_cap": 2,
            }
        },
        source="test",
    )
    assert config.issues == (
        "bob_sase.dispatch.daily_cap is retired and ignored; remove it to clear "
        "this warning; requests are no longer capped per day",
        "bob_sase.dispatch.unreviewed_hold is retired and ignored; remove it to "
        "clear this warning; returns awaiting review no longer hold requests",
    )
    # The rest of the block still applies, and the keys reach no summary.
    assert config.dispatch == DispatchConfig(enabled=True, tick_launch_cap=2)
    assert not {"daily_cap", "unreviewed_hold"} & set(config.dispatch.summary())
    # Any type is ignored with a single issue, never a type error as well.
    weird = parse_config(
        {"dispatch": {"daily_cap": "lots", "unreviewed_hold": 0}}, source="test"
    )
    assert len(weird.issues) == 2
    assert weird.dispatch == DispatchConfig()


def test_malformed_private_sources_blocks_public() -> None:
    from bob_sase.scan import _allow_public

    bad = parse_config({"private_sources": [""]}, source="test")
    assert len(bad.issues) == 1
    assert bad.private_sources == ()
    assert _allow_public(bad) is False
