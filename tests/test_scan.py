"""``sase bob scan --dry-run``: routing, store visibility, and refusals."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.cli import main
from bob_sase.commands import display_width
from bob_sase.config import parse_config
from bob_sase.enforcement import (
    EnforcementSupport,
    ModeCapabilities,
    PlanSupport,
    ResearchSupport,
)
from bob_sase.journal import state_dir
from bob_sase.models import AgentRequest
from bob_sase.sase_api import (
    FakeSaseBlockAnalyzer,
    SaseBlockAnalysisFacts,
    SaseBlockMacroFacts,
)
from bob_sase.sase_client import SaseProject, SaseRepo
from bob_sase.scan import (
    Destination,
    Refusal,
    Route,
    classify,
    qualify_exposure,
    recheck_destination,
    route_request,
    scan,
)
from bob_sase.visibility import (
    CACHE_FILE,
    StoreVisibility,
    VisibilityResolver,
    github_slug,
    resolve_store_visibility,
)
from fakes.fake_bob import (
    FakeBob,
    FakeCli,
    fixture_json,
    v2_envelope,
    v3_envelope,
    v4_envelope,
)
from fakes.fake_vault import invalid_block, present_block, told, untellable, waits_on
from fakes.mail import RECIPES, recipe_analyzer
from fakes.sase_data import PROJECTS, REPOS, project_row, repo_row

pytestmark = pytest.mark.usefixtures("use_config")

PRIVATE = StoreVisibility("o/r", "private", "gh")
PUBLIC = StoreVisibility("o/r", "public", "gh")
UNKNOWN = StoreVisibility(None, "unknown", "none", "`gh` is not installed")
#: Base config: every routed project dispatches; public needs explicit opt-in.
OPEN: dict[str, object] = {}


def _projects(*rows: dict[str, Any]) -> list[SaseProject]:
    return [
        SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(rows or PROJECTS)
    ]


def _request(**changes: Any) -> AgentRequest:
    """The gkeep-images request, changed: ``chain=[...]`` replaces parent_chain."""
    data = copy.deepcopy(
        v2_envelope(fixture_json("agents_requests.json"))["requests"][0]
    )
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
    flags = changes.pop("flags", None)
    if flags:
        data["flags"].update(flags)
    data.update(changes)
    return AgentRequest.from_json(data)


def _route(request: AgentRequest, routes: dict[str, str] | None = None) -> Route:
    routed = route_request(request, _projects(), routes or {})
    assert isinstance(routed, Route), routed
    return routed


def _refusal(request: AgentRequest, routes: dict[str, str] | None = None) -> Refusal:
    routed = route_request(request, _projects(), routes or {})
    assert isinstance(routed, Refusal), routed
    return routed


def _config(config: dict[str, Any] | None = None) -> Any:
    return parse_config({**OPEN, **(config or {})}, source="test")


def _classify(
    request: AgentRequest,
    *,
    store: StoreVisibility = PRIVATE,
    config: dict[str, Any] | None = None,
) -> list[str]:
    item = classify(
        request,
        projects=_projects(),
        config=_config(config),
        visibility=lambda project: store,
    )
    return [refusal.code for refusal in item.refusals]


# --------------------------------------------------------------------------- #
# Routing
# --------------------------------------------------------------------------- #


def test_route_by_sase_project_frontmatter() -> None:
    route = _route(_request())
    assert (route.project.key, route.via, route.note) == (
        "gh_bobs-org__bob-cli",
        "sase_project",
        "bob",
    )


def test_route_by_note_stem_ignoring_case() -> None:
    route = _route(_request(chain=[("Sase",), ("dev",)]))
    assert (route.project.name, route.via, route.value) == ("sase", "stem", "Sase")


def test_route_by_alias_and_by_sase_alias() -> None:
    route = _route(_request(chain=[("bob", ["bob-cli"])]))
    assert (route.project.name, route.via) == ("bob-cli", "alias")
    # The SASE project's own alias (spotify -> sase-spotify) also answers.
    route = _route(_request(chain=[("music", ["spotify"])]))
    assert route.project.name == "sase-spotify"


def test_the_first_matching_note_up_the_chain_wins() -> None:
    route = _route(_request(chain=[("gkeep",), ("bob", ["bob-cli"]), ("dev",)]))
    assert (route.project.name, route.note) == ("bob-cli", "bob")


def test_stem_beats_aliases_on_the_same_note() -> None:
    route = _route(_request(chain=[("sase", ["bob-cli"])]))
    assert (route.project.name, route.via) == ("sase", "stem")


def test_sase_project_beats_stem_on_the_same_note() -> None:
    route = _route(_request(chain=[("sase", [], "dev")]))
    assert (route.project.name, route.via) == ("dev", "sase_project")


def test_a_route_override_beats_every_signal_on_its_note() -> None:
    request = _request(chain=[("sase", ["bob-cli"], "bob-cli")])
    route = _route(request, {"SASE": "dev"})
    assert (route.project.name, route.via, route.note) == ("dev", "override", "sase")


def test_a_nearer_note_beats_a_farther_override() -> None:
    request = _request(chain=[("bob", ["bob-cli"]), ("dev",)])
    route = _route(request, {"dev": "sase"})
    assert (route.project.name, route.via) == ("bob-cli", "alias")
    # ...but a note with no signal of its own falls through to the override.
    route = _route(_request(chain=[("gkeep",), ("dev",)]), {"dev": "sase"})
    assert (route.project.name, route.via) == ("sase", "override")


def test_an_override_to_an_unknown_project_refuses() -> None:
    refusal = _refusal(_request(chain=[("bob", ["bob-cli"])]), {"bob": "nope"})
    assert refusal.code == "route_unknown_project"
    assert "bob_sase.routes sends bob to nope" in refusal.message


def test_an_unknown_sase_project_refuses_instead_of_falling_through() -> None:
    refusal = _refusal(_request(chain=[("gkeep", [], "ghost"), ("dev",)]))
    assert refusal.code == "sase_project_unknown"
    assert refusal.message == (
        "sase_project: ghost on gkeep is not an enabled SASE project"
    )


def test_no_route_refuses_with_a_hint() -> None:
    refusal = _refusal(_request(chain=[("gkeep",), ("home",)]))
    assert refusal == Refusal(
        "no_route",
        "no SASE project for gkeep · add project_name_aliases or sase_project:",
    )


def test_an_empty_chain_falls_back_to_the_residence_note() -> None:
    route = _route(_request(chain=[], residence="projects/sase.md"))
    assert (route.project.name, route.note) == ("sase", "sase")
    refusal = _refusal(_request(chain=[], residence="inbox.md"))
    assert "no SASE project for inbox" in refusal.message


# --------------------------------------------------------------------------- #
# Refusals
# --------------------------------------------------------------------------- #


def test_a_clean_task_on_a_private_store_would_launch() -> None:
    assert _classify(_request()) == []


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        (
            {"lane": "blocked", "blocked_reason": "waits on x", "eligible": False},
            "blocked",
        ),
        ({"mode": "agent_plan"}, "retired_agent_tag"),
        ({"mode": "agent_research"}, "retired_agent_tag"),
        ({"flags": {"gmail": True}}, "gmail"),
        ({"flags": {"recurring": True}}, "recurring"),
        ({"flags": {"prj_line": True}}, "prj_line"),
        ({"chain": [("inbox",)]}, "no_route"),
    ],
)
def test_each_refusal(changes: dict[str, Any], code: str) -> None:
    assert _classify(_request(**changes)) == [code]


def test_mixed_tag_order_mode_from_bob_is_a_retired_refusal_signal() -> None:
    """Bob reports a retired tag as mode even when #agent comes first."""
    assert _classify(_request(mode="agent_plan")) == ["retired_agent_tag"]
    assert _classify(_request(mode="agent_research")) == ["retired_agent_tag"]


def test_retired_tag_refuses_before_mode_override_and_recipe_analysis() -> None:
    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={text: SaseBlockAnalysisFacts()},
    )
    item = classify(
        _block_request(text, mode="agent_research"),
        projects=_projects(),
        config=_config(),
        visibility=lambda _project: PRIVATE,
        mode="direct",
        analyzer=analyzer,
    )
    assert [refusal.code for refusal in item.refusals] == ["retired_agent_tag"]
    assert analyzer.calls == []


def test_refusal_messages() -> None:
    item = classify(
        _request(
            lane="blocked",
            blocked_reason=None,
            eligible=False,
            mode="agent_research",
            flags={"gmail": True, "recurring": True, "prj_line": True},
        ),
        projects=_projects(),
        config=_config(),
        visibility=lambda project: PRIVATE,
    )
    assert [refusal.message for refusal in item.refusals] == [
        "#agent_research is retired · replace it with #agent and add a bare sase "
        "block containing #research_swarm",
        "derived Blocked (unknown)",
        "this bob cannot read the task's email · update bob-cli",
        "recurring task",
        "a ^prj project line",
    ]
    assert not item.launchable


def test_a_public_store_refuses_unless_the_project_is_allowed() -> None:
    assert _classify(_request(), store=PUBLIC) == ["public_store"]
    allowed = {"allow_public": True}
    assert _classify(_request(), store=PUBLIC, config=allowed) == []
    item = classify(
        _request(),
        projects=_projects(),
        config=_config(),
        visibility=lambda project: PUBLIC,
    )
    assert item.refusals[0].message == (
        "public bead store o/r · set bob_sase.allow_public: true to authorize "
        "public output, or route it to a 🔒 project"
    )
    # Missing, false, or malformed settings all refuse.
    assert _classify(_request(), store=PUBLIC, config={"allow_public": False}) == [
        "public_store"
    ]
    assert _classify(_request(), store=PUBLIC, config={"allow_public": "yes"}) == [
        "public_store"
    ]


def test_unknown_visibility_holds_even_when_allow_public() -> None:
    item = classify(
        _request(),
        projects=_projects(),
        config=_config(),
        visibility=lambda project: UNKNOWN,
    )
    assert [refusal.code for refusal in item.refusals] == ["store_unknown"]
    assert item.refusals[0].message == (
        "bead store visibility unknown: `gh` is not installed · retry once its "
        "visibility can be read"
    )
    assert UNKNOWN.glyph == "🌐"
    # allow_public never opens a store whose visibility is unknown.
    allowed = {"allow_public": True}
    assert _classify(_request(), store=UNKNOWN, config=allowed) == ["store_unknown"]


# --------------------------------------------------------------------------- #
# Ambiguity
# --------------------------------------------------------------------------- #

#: ``notes`` is one project's display name and another's SASE alias.
TWINS = [
    project_row("gh_alpha__notes", "notes"),
    project_row("gh_beta__notes-app", "notes-app", ["notes"]),
    project_row("gh_sase-org__sase", "sase"),
]


def _twin_route(
    request: AgentRequest, routes: dict[str, str] | None = None
) -> Route | Refusal:
    return route_request(request, _projects(*TWINS), routes or {})


@pytest.mark.parametrize(
    ("chain", "routes", "name", "note"),
    [
        ([("notes",)], None, "notes", "notes"),
        ([("home", ["notes"])], None, "notes", "home"),
        ([("home", [], "notes")], None, "notes", "home"),
        ([("home",)], {"home": "NOTES"}, "NOTES", "home"),
    ],
)
def test_a_name_matching_two_projects_refuses(
    chain: list[Any], routes: dict[str, str] | None, name: str, note: str
) -> None:
    refusal = _twin_route(_request(chain=chain), routes)
    assert refusal == Refusal(
        "ambiguous_route",
        f"{name} on {note} matches 2 projects (notes, notes-app) · pick one with "
        "sase_project: or bob_sase.routes",
    )
    assert "gh_" not in refusal.message  # display names only, never keys


def test_ambiguity_refuses_instead_of_falling_through_to_a_farther_note() -> None:
    refusal = _twin_route(_request(chain=[("notes",), ("sase",)]))
    assert isinstance(refusal, Refusal)
    assert refusal.code == "ambiguous_route"


def test_an_unambiguous_name_still_routes_among_twins() -> None:
    route = _twin_route(_request(chain=[("notes-app",)]))
    assert isinstance(route, Route)
    assert route.destination == Destination("gh_beta__notes-app", "notes-app")
    # A key is always unambiguous, so an override can pick one twin.
    route = _twin_route(_request(chain=[("home",)]), {"home": "gh_alpha__notes"})
    assert isinstance(route, Route)
    assert route.destination.to_json() == {"key": "gh_alpha__notes", "name": "notes"}


def test_an_ambiguous_route_is_a_scan_refusal() -> None:
    item = classify(
        _request(chain=[("notes",)]),
        projects=_projects(*TWINS),
        config=_config(),
        visibility=lambda project: PRIVATE,
    )
    assert item.route is None
    assert [refusal.code for refusal in item.refusals] == ["ambiguous_route"]


# --------------------------------------------------------------------------- #
# Exposure
# --------------------------------------------------------------------------- #


def _exposure(
    request: AgentRequest,
    store: StoreVisibility,
    config: dict[str, Any],
) -> list[str]:
    route = _route(request)
    refusals = qualify_exposure(
        request, route, store, parse_config(config, source="test")
    )
    return [refusal.code for refusal in refusals]


def test_every_routed_destination_dispatches_without_enrollment() -> None:
    request = _request()
    assert _exposure(request, PRIVATE, {}) == []
    route = _route(request)
    assert (
        qualify_exposure(request, route, PRIVATE, parse_config({}, source="test")) == ()
    )
    # Private routes need no opt-in, whatever the project answers to.
    for _name in ("bob-cli", "BOB-CLI", "gh_bobs-org__bob-cli"):
        assert _exposure(request, PRIVATE, {"allow_public": False}) == []


def test_exposure_lists_every_problem_in_order() -> None:
    request = _request(chain=[("health",), ("bob", ["bob-cli"])])
    config = {"private_sources": ["health"]}
    assert _exposure(request, PUBLIC, config) == [
        "private_source",
        "public_store",
    ]
    assert _exposure(request, UNKNOWN, config) == [
        "store_unknown",
        "private_source",
    ]


def test_a_private_source_never_reaches_a_public_store() -> None:
    # The route comes from the ancestor `bob`; the nearer `health` is private.
    request = _request(chain=[("health",), ("bob", ["bob-cli"])])
    config: dict[str, object] = {"private_sources": ["Health"]}
    assert _exposure(request, PUBLIC, config) == ["private_source", "public_store"]
    # allow_public cannot lift it.
    allowed = {**config, "allow_public": True}
    assert _exposure(request, PUBLIC, allowed) == ["private_source"]
    route = _route(request)
    (refusal,) = qualify_exposure(
        request, route, PUBLIC, parse_config(allowed, source="test")
    )
    assert refusal.message == (
        "health is a private source · route it to a 🔒 project, or remove the tag"
    )
    # A 🔒 store may take it.
    assert _exposure(request, PRIVATE, config) == []


def test_a_private_source_covers_its_whole_subtree() -> None:
    # `journal` is above the note that routes: the task is still beneath it.
    request = _request(chain=[("bob", ["bob-cli"]), ("journal",)])
    config: dict[str, object] = {
        "allow_public": True,
        "private_sources": ["journal"],
    }
    assert _exposure(request, PUBLIC, config) == ["private_source"]
    # ...and the routing note itself can be the private one.
    config["private_sources"] = ["bob"]
    assert _exposure(request, PUBLIC, config) == ["private_source"]
    config["private_sources"] = ["elsewhere"]
    assert _exposure(request, PUBLIC, config) == []
    # A +project override to a public store still hits the ancestor source.
    assert _exposure(request, PUBLIC, {"private_sources": ["journal"]}) == [
        "private_source",
        "public_store",
    ]


def _email(request: AgentRequest) -> AgentRequest:
    """``request`` as a Gmail Task from a bob that can read its email."""
    flags = replace(request.flags, gmail=True)
    return replace(request, flags=flags, mail_readable=True)


@pytest.mark.parametrize("allow_public", [True, False])
def test_an_email_task_only_goes_to_a_private_store(allow_public: bool) -> None:
    request = _email(_request(chain=[("health",), ("bob", ["bob-cli"])]))
    config: dict[str, Any] = {"allow_public": allow_public}
    switch = [] if allow_public else ["public_store"]
    assert _exposure(request, PRIVATE, config) == []
    assert _exposure(request, PUBLIC, config) == ["gmail_private_required", *switch]
    # An unreadable visibility keeps its own reason first: that one can pass.
    assert _exposure(request, UNKNOWN, config) == [
        "store_unknown",
        "gmail_private_required",
    ]
    config["private_sources"] = ["health"]
    assert _exposure(request, PUBLIC, config) == [
        "private_source",
        "gmail_private_required",
        *switch,
    ]


#: Each store a mode writes to; opening any one of them must refuse.
_MODE_STORES = [
    ("direct", "beads"),
    ("direct", "agents"),
    ("direct", "primary"),
    ("plan", "plans"),
    ("plan", "primary"),
    ("research", "research"),
    ("research", "agents"),
]


@pytest.mark.parametrize("state", ["public", "unknown"])
@pytest.mark.parametrize(("mode", "store"), _MODE_STORES)
def test_one_open_store_refuses_an_email_task_at_scan_and_recheck(
    mode: str, store: str, state: str
) -> None:
    ordinary = (
        _request(chain=LIFE_CHAIN)
        if mode == "direct"
        else _block_request(RECIPES[mode], chain=LIFE_CHAIN)
    )

    def codes(request: AgentRequest, **stores: tuple[str, ...]) -> list[str]:
        project, directory = _life_directory(**stores)
        facts: dict[str, Any] = {
            "projects": [project],
            "config": _life_config(),
            "visibility": directory.visibility,
            "capabilities": READY_ALL,
            "analyzer": recipe_analyzer(),
        }
        item = classify(request, **facts)
        assert item.effective_mode == mode
        rechecked = recheck_destination(request, Destination.of(project), **facts)
        assert rechecked == item.refusals
        return [refusal.code for refusal in item.refusals]

    unknown = ["store_unknown"] if state == "unknown" else []
    opened = {state: (store,)}
    assert codes(_email(ordinary), **opened) == [*unknown, "gmail_private_required"]
    assert codes(ordinary, **opened) == unknown
    assert codes(_email(ordinary)) == []
    # A store this mode never writes to does not matter.
    elsewhere = {state: ("plans",) if mode == "research" else ("research",)}
    assert codes(_email(ordinary), **elsewhere) == []


def test_an_email_refusal_names_the_open_store_and_what_to_do() -> None:
    project, directory = _life_directory(public=("agents",))
    item = classify(
        _email(_request(chain=LIFE_CHAIN)),
        projects=[project],
        config=_life_config(),
        visibility=directory.visibility,
    )
    assert [refusal.message for refusal in item.refusals] == [
        "an email task needs a project whose stores are all private (public store: "
        "agents) · route it to a 🔒 project, or write a normal task in your own words"
    ]


def test_scan_classify_applies_exposure() -> None:
    assert _classify(_request(), config={}) == []
    private = {"private_sources": ["bob"], "allow_public": True}
    assert _classify(_request(), store=PUBLIC, config=private) == ["private_source"]


# --------------------------------------------------------------------------- #
# Destination re-check
# --------------------------------------------------------------------------- #


def _recheck(
    request: AgentRequest,
    destination: Destination,
    *,
    store: StoreVisibility = PRIVATE,
    config: dict[str, Any] | None = None,
) -> list[Refusal]:
    return list(
        recheck_destination(
            request,
            destination,
            projects=_projects(),
            config=_config(config),
            visibility=lambda project: store,
        )
    )


def test_recheck_passes_while_nothing_drifted() -> None:
    request = _request()
    destination = _route(request).destination
    assert destination == Destination("gh_bobs-org__bob-cli", "bob-cli")
    assert _recheck(request, destination) == []


def test_recheck_refuses_a_moved_route() -> None:
    destination = Destination("gh_bbugyi200__dev", "dev")
    refusals = _recheck(_request(), destination)
    assert refusals == [
        Refusal(
            "destination_changed",
            "now routes to bob-cli, not dev · re-tag it to dispatch there",
        )
    ]


def test_recheck_refuses_exposure_drift_and_a_lost_route() -> None:
    request = _request()
    destination = _route(request).destination
    closed = _recheck(request, destination, config={})
    assert [refusal.code for refusal in closed] == []
    gone_public = _recheck(request, destination, store=PUBLIC)
    assert [refusal.code for refusal in gone_public] == ["public_store"]
    lost = _recheck(_request(chain=[("inbox",)]), destination)
    assert [refusal.code for refusal in lost] == ["no_route"]


# --------------------------------------------------------------------------- #
# Store visibility
# --------------------------------------------------------------------------- #


def _resolver(
    repos: list[dict[str, Any]] | None = None, **kwargs: Any
) -> VisibilityResolver:
    rows = REPOS["repos"] if repos is None else repos
    return VisibilityResolver(
        [SaseRepo.from_json(row, f"r[{i}]") for i, row in enumerate(rows)], **kwargs
    )


def _bob_cli() -> SaseProject:
    return _projects()[0]


def _gh_answers(fake_gh: FakeCli, slug: str, visibility: str) -> None:
    fake_gh.respond(
        ["repo", "view", slug, "--json", "visibility"],
        json_data={"visibility": visibility},
    )


@pytest.mark.parametrize(
    ("remote", "slug"),
    [
        ("git@github.com:bobs-org/bob-cli--beads.git", "bobs-org/bob-cli--beads"),
        ("https://github.com/o/r", "o/r"),
        ("https://github.com/o/r.git/", "o/r"),
        ("ssh://git@github.com/o/r.git", "o/r"),
        ("git@gitlab.com:o/r.git", None),
        (None, None),
    ],
)
def test_github_slug(remote: str | None, slug: str | None) -> None:
    assert github_slug(remote) == slug


def test_visibility_from_gh_is_cached(fake_gh: FakeCli) -> None:
    _gh_answers(fake_gh, "bobs-org/bob-cli--beads", "PRIVATE")
    first = _resolver().for_project(_bob_cli())
    assert first == StoreVisibility("bobs-org/bob-cli--beads", "private", "gh")
    assert first.glyph == "🔒"
    cache = json.loads((state_dir() / CACHE_FILE).read_text())
    assert cache["repos"]["bobs-org/bob-cli--beads"]["visibility"] == "private"

    resolver = _resolver()
    again = resolver.for_project(_bob_cli())
    assert again.source == "cache"
    assert resolver.for_project(_bob_cli()) is again
    assert len(fake_gh.argvs()) == 1


def test_a_stale_cache_asks_gh_again(fake_gh: FakeCli) -> None:
    _gh_answers(fake_gh, "bobs-org/bob-cli--beads", "PUBLIC")
    past = datetime.now(UTC) - timedelta(days=3)
    _resolver(now=past).for_project(_bob_cli())
    fresh = _resolver().for_project(_bob_cli())
    assert (fresh.visibility, fresh.source) == ("public", "gh")
    assert len(fake_gh.argvs()) == 2


def test_a_broken_cache_is_ignored(fake_gh: FakeCli) -> None:
    _gh_answers(fake_gh, "bobs-org/bob-cli--beads", "INTERNAL")
    path = state_dir() / CACHE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    for broken in ("not json", '{"repos": []}', '{"repos": {"x": 1, "y": {}}}'):
        path.write_text(broken)
        assert _resolver().for_project(_bob_cli()).visibility == "private"


def test_an_expired_cache_with_a_failed_refresh_holds(fake_gh: FakeCli) -> None:
    _gh_answers(fake_gh, "bobs-org/bob-cli--beads", "PRIVATE")
    past = datetime.now(UTC) - timedelta(days=3)
    _resolver(now=past).for_project(_bob_cli())
    fake_gh.respond(
        ["repo", "view", "bobs-org/bob-cli--beads", "--json", "visibility"],
        stderr="HTTP 502: Bad Gateway\n",
        exit=1,
    )
    store = _resolver().for_project(_bob_cli())
    assert (store.visibility, store.source) == ("unknown", "gh")
    assert store.detail == (
        "the cached answer expired and `gh repo view` failed: HTTP 502: Bad Gateway"
    )
    # ...and an unknown store holds the task (it is never treated as private).
    assert _classify(_request(), store=store) == ["store_unknown"]


def test_gh_failures_mean_unknown(fake_gh: FakeCli) -> None:
    fake_gh.respond(["repo", "view"], stderr="HTTP 404: Not Found\n", exit=1)
    store = _resolver().for_project(_bob_cli())
    assert (store.visibility, store.source) == ("unknown", "gh")
    assert store.detail == "`gh repo view`: HTTP 404: Not Found"
    assert not (state_dir() / CACHE_FILE).exists()
    fake_gh.respond(["repo", "view"], stdout="{}")
    assert _resolver().for_project(_bob_cli()).visibility == "unknown"
    fake_gh.respond(["repo", "view"], stdout="nope")
    assert _resolver().for_project(_bob_cli()).visibility == "unknown"


def test_no_gh_means_unknown(tmp_path: Path) -> None:
    store = _resolver(env={"PATH": str(tmp_path), "SASE_HOME": str(tmp_path)})
    result = store.for_project(_bob_cli())
    assert (result.visibility, result.detail) == ("unknown", "`gh` is not installed")


def test_repo_metadata_visibility_wins() -> None:
    rows = [
        repo_row(
            "bob-cli",
            "gh_bobs-org__bob-cli",
            remote_url="git@github.com:o/r.git",
            visibility="PUBLIC",
        )
    ]
    assert _resolver(rows).for_project(_bob_cli()) == StoreVisibility(
        "o/r", "public", "metadata"
    )
    rows = [repo_row("bob-cli", "gh_bobs-org__bob-cli", private=True)]
    assert _resolver(rows).for_project(_bob_cli()).visibility == "private"


def test_a_store_without_a_github_remote_is_unknown() -> None:
    rows = [repo_row("bob-cli", "gh_bobs-org__bob-cli", remote_url=None)]
    store = _resolver(rows).for_project(_bob_cli())
    assert (store.visibility, store.detail) == (
        "unknown",
        "the bead store has no GitHub remote",
    )


def test_an_in_tree_store_uses_the_primary_repo(fake_gh: FakeCli) -> None:
    _gh_answers(fake_gh, "bobs-org/bob-cli", "PUBLIC")
    rows = [repo_row("bob-cli", "gh_bobs-org__bob-cli", name="bob-cli", kind="primary")]
    store = _resolver(rows).for_project(_bob_cli())
    assert (store.repo, store.visibility) == ("bobs-org/bob-cli", "public")
    # Not a gh project key and no repos at all: nothing to ask.
    odd = SaseProject.from_json(project_row("local_thing", "thing"), "p")
    assert _resolver([]).for_project(odd).source == "none"


# --------------------------------------------------------------------------- #
# The command
# --------------------------------------------------------------------------- #


@pytest.fixture
def scan_world(
    fake_bob: FakeBob, fake_sase: FakeCli, fake_gh: FakeCli
) -> Callable[..., tuple[int, str, str]]:
    fake_bob.modern()
    fake_sase.respond(["project", "list", "--json"], json_data=PROJECTS)
    fake_sase.respond(["repo", "list", "--all", "--json"], json_data=REPOS)
    _gh_answers(fake_gh, "bobs-org/bob-cli--beads", "PRIVATE")
    _gh_answers(fake_gh, "bobs-org/bob-cli", "PRIVATE")

    def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
        code = main(["scan", *argv], prog="sase bob")
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run


def test_scan_requires_dry_run(
    scan_world: Callable[..., tuple[int, str, str]],
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, err = scan_world(capsys)
    assert code == 2
    assert out == ""
    assert "pass --dry-run" in err
    assert fake_bob.argvs() == []


def test_scan_json(
    scan_world: Callable[..., tuple[int, str, str]],
    fake_bob: FakeBob,
    vault: Path,
    capsys: pytest.CaptureFixture[str],
    use_config: Callable[[Any], None],
) -> None:
    use_config({})
    code, out, _ = scan_world(capsys, "--dry-run", "-f", "json")
    assert code == 0
    data = json.loads(out)
    assert data["schema_version"] == 1
    assert data["dry_run"] is True
    assert data["counts"] == {
        "tagged": 4,
        "launchable": 2,
        "waiting": 0,
        "refused": 2,
    }
    first = data["tasks"][0]
    assert first == {
        "locator": "bob.md#^gkeep-images",
        "block_id": "gkeep-images",
        "digest": "234ada6d5833",
        "lane": "ready",
        "mode": "agent",
        "effective_mode": "direct",
        "size": "medium",
        "title": "Fix images from Google Keep!",
        "residence": "bob.md",
        "route": {
            "project": "bob-cli",
            "project_key": "gh_bobs-org__bob-cli",
            "via": "sase_project",
            "note": "bob",
            "value": "bob-cli",
        },
        "store": {
            "repo": "bobs-org/bob-cli--beads",
            "visibility": "private",
            "source": "gh",
            "detail": None,
        },
        "sase_block_digest": None,
        "output_stores": ["beads", "agents", "primary"],
        "requires_cmdsub_gate": False,
        "launchable": True,
        "waiting": False,
        "waits_for": [],
        "stopping": [],
        "machine": {
            "name": "athena",
            "source": "default",
            "known": True,
            "owner": "athena",
            "owned": True,
        },
        "refusal": None,
        "refusals": [],
    }
    # The third is an email task, and its project is private.
    assert [(task["refusal"] or {}).get("code") for task in data["tasks"][1:]] == [
        "retired_agent_tag",
        None,
        "retired_agent_tag",
    ]
    assert [r["code"] for r in data["tasks"][1]["refusals"]] == [
        "retired_agent_tag",
        "blocked",
    ]
    # Write nothing anywhere: only read verbs, and the vault stays empty.
    assert fake_bob.argvs() == [
        ["agents", "requests", "-f", "json"],
        ["agents", "requests", "--help"],
    ]
    assert list(vault.iterdir()) == []


def test_scan_text(
    scan_world: Callable[..., tuple[int, str, str]],
    capsys: pytest.CaptureFixture[str],
    use_config: Callable[[Any], None],
) -> None:
    use_config({"routez": {}})
    code, out, _ = scan_world(capsys, "--dry-run")
    assert code == 0
    lines = out.splitlines()
    assert lines[0].split() == ["ROUTE", "MODE", "SIZE", "TASK", "MACHINE", "REFUSAL"]
    assert lines[1].startswith("🔒 bob-cli  agent")
    assert lines[1].endswith("✓ would launch")
    assert "#agent_plan is retired" in lines[2] and "(+1 more)" in lines[2]
    assert lines[3].endswith("✓ would launch")
    assert "#agent_research is retired" in lines[4]
    # Columns line up on screen even though the lock glyph is two cells wide.
    route_cell = lines[1][: lines[1].index("agent")]
    assert display_width(route_cell) == lines[0].index("MODE")
    assert (
        "⚠ bob_sase.routez: unknown key (did you mean `routes`?); it is ignored" in out
    )
    assert lines[-1] == (
        "4 tagged · 2 would launch · 2 refused · dry run: nothing was written "
        "or launched"
    )


def test_scan_reports_the_dispatch_refusals_by_default(
    scan_world: Callable[..., tuple[int, str, str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The packaged defaults dispatch private routes; only non-private refusals remain.
    code, out, _ = scan_world(capsys, "--dry-run", "-f", "json")
    assert code == 0
    data = json.loads(out)
    assert data["schema_version"] == 1
    assert data["counts"] == {
        "tagged": 4,
        "launchable": 2,
        "waiting": 0,
        "refused": 2,
    }
    first = data["tasks"][0]
    assert first["refusal"] is None
    assert first["route"]["project_key"] == "gh_bobs-org__bob-cli"
    assert [r["code"] for r in data["tasks"][1]["refusals"]] == [
        "retired_agent_tag",
        "blocked",
    ]


@pytest.mark.parametrize(
    ("primary", "modern", "codes", "reason"),
    [
        ("PUBLIC", True, ["gmail_private_required"], "whose stores are all private"),
        ("PRIVATE", False, ["gmail"], "cannot read the task's email · update bob-cli"),
    ],
)
def test_scan_says_why_an_email_task_stays(
    scan_world: Callable[..., tuple[int, str, str]],
    fake_bob: FakeBob,
    fake_gh: FakeCli,
    capsys: pytest.CaptureFixture[str],
    use_config: Callable[[Any], None],
    primary: str,
    modern: bool,
    codes: list[str],
    reason: str,
) -> None:
    use_config({"allow_public": True})
    _gh_answers(fake_gh, "bobs-org/bob-cli", primary)
    if not modern:
        fake_bob.without_image_export()
    _, out, _ = scan_world(capsys, "--dry-run", "-f", "json")
    refusals = json.loads(out)["tasks"][2]["refusals"]
    assert [refusal["code"] for refusal in refusals] == codes
    _, out, _ = scan_world(capsys, "--dry-run")
    assert reason in out.splitlines()[3]


def test_scan_with_nothing_tagged_skips_sase(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    empty = v3_envelope(copy.deepcopy(fixture_json("agents_requests_v2.json")))
    empty["requests"] = []
    fake_bob.respond(["agents", "requests"], json_data=empty)
    code = main(["scan", "--dry-run"], prog="sase bob")
    out = capsys.readouterr().out
    assert code == 0
    assert "0 tagged · 0 would launch · 0 refused" in out
    assert fake_sase.argvs() == []


def test_scan_fails_cleanly_when_sase_does(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    fake_sase.respond(["project", "list"], stderr="no config\n", exit=1)
    code = main(["scan", "--dry-run", "-f", "json"], prog="sase bob")
    data = json.loads(capsys.readouterr().out)
    assert code == 1
    assert data["ok"] is False
    assert "no config" in data["error"]["message"]


# --------------------------------------------------------------------------- #
# Multi-store visibility and research mode gating
# --------------------------------------------------------------------------- #


def _sidecar_project() -> SaseProject:
    return SaseProject.from_json(
        project_row("gh_bobs-org__life-area", "life-area"), "p"
    )


def _sidecar_repo(
    name: str,
    *,
    kind: str = "sidecar",
    visibility: str | None = None,
    remote: str | None = None,
) -> SaseRepo:
    extra: dict[str, Any] = {}
    if visibility is not None:
        extra["visibility"] = visibility
    row = repo_row(
        "life-area",
        "gh_bobs-org__life-area",
        name=name,
        kind=kind,
        remote_url=remote,
        **extra,
    )
    return SaseRepo.from_json(row, name)


def test_for_project_mode_checks_required_stores_and_fails_closed() -> None:
    project = _sidecar_project()
    # Private beads + private research + private agents + PUBLIC primary:
    # research only touches beads/research/agents -> private!
    # direct and plan also touch primary -> public!
    repos = [
        _sidecar_repo("life-area", kind="primary", visibility="public"),
        _sidecar_repo("beads", visibility="private"),
        _sidecar_repo("research", visibility="private"),
        _sidecar_repo("agents", visibility="private"),
        _sidecar_repo("plans", visibility="private"),
    ]
    resolver = VisibilityResolver(repos)
    res_vis = resolver.for_project_mode(project, "research")
    assert res_vis.visibility == "private"
    assert res_vis.detail is None

    direct_vis = resolver.for_project_mode(project, "direct")
    assert direct_vis.visibility == "public"
    assert direct_vis.detail == "public store: primary"

    plan_vis = resolver.for_project_mode(project, "plan")
    assert plan_vis.visibility == "public"
    assert plan_vis.detail == "public store: primary"


def test_for_project_mode_private_beads_with_nonprivate_sidecar_fails_closed() -> None:
    project = _sidecar_project()
    # Private beads, PUBLIC research sidecar -> research mode is public!
    resolver_pub = VisibilityResolver(
        [
            _sidecar_repo("life-area", kind="primary", visibility="private"),
            _sidecar_repo("beads", visibility="private"),
            _sidecar_repo("agents", visibility="private"),
            _sidecar_repo("research", visibility="public"),
        ]
    )
    vis = resolver_pub.for_project_mode(project, "research")
    assert vis.visibility == "public"
    assert vis.treated_public is True
    assert "research" in (vis.detail or "")

    # Private beads, UNKNOWN research sidecar (no remote, no metadata) -> unknown!
    resolver_unk = VisibilityResolver(
        [
            _sidecar_repo("life-area", kind="primary", visibility="private"),
            _sidecar_repo("beads", visibility="private"),
            _sidecar_repo("agents", visibility="private"),
            _sidecar_repo("research", remote=None),
        ]
    )
    unk = resolver_unk.for_project_mode(project, "research")
    assert unk.visibility == "unknown"
    assert unk.treated_public is True
    assert "research" in (unk.detail or "")

    # Private beads + public plans -> plan mode fails closed as public.
    resolver_plan = VisibilityResolver(
        [
            _sidecar_repo("life-area", kind="primary", visibility="private"),
            _sidecar_repo("beads", visibility="private"),
            _sidecar_repo("agents", visibility="private"),
            _sidecar_repo("plans", visibility="public"),
        ]
    )
    plan_vis = resolver_plan.for_project_mode(project, "plan")
    assert plan_vis.visibility == "public"
    assert "plans" in (plan_vis.detail or "")

    # Private beads + unknown agents -> all modes fail closed as unknown.
    resolver_agents = VisibilityResolver(
        [
            _sidecar_repo("life-area", kind="primary", visibility="private"),
            _sidecar_repo("beads", visibility="private"),
            _sidecar_repo("research", visibility="private"),
            _sidecar_repo("agents", remote=None),
        ]
    )
    for mode in ("direct", "plan", "research"):
        got = resolver_agents.for_project_mode(project, mode)
        assert got.visibility == "unknown"
        assert "agents" in (got.detail or "")


def test_for_project_mode_missing_sidecar_falls_back_to_primary() -> None:
    project = _sidecar_project()
    # Only beads sidecar + primary (no research/agents sidecars):
    # research/agents fall back to primary.
    resolver = VisibilityResolver(
        [
            _sidecar_repo("life-area", kind="primary", visibility="public"),
            _sidecar_repo("beads", visibility="private"),
        ]
    )
    got = resolver.for_project_mode(project, "research")
    assert got.visibility == "public"
    assert "research" in (got.detail or "")
    assert "agents" in (got.detail or "")

    # Unknown mode fails closed.
    bad = resolver.for_project_mode(project, "bogus")
    assert bad.visibility == "unknown"


def test_qualify_exposure_and_recheck_destination_respect_mode_visibility() -> None:
    project = _sidecar_project()
    resolver = VisibilityResolver(
        [
            _sidecar_repo("life-area", kind="primary", visibility="public"),
            _sidecar_repo("beads", visibility="private"),
            _sidecar_repo("research", visibility="private"),
            _sidecar_repo("agents", visibility="private"),
        ]
    )
    config = parse_config(
        {
            "enforcement": {"enabled": True},
            "modes": {"research": True},
        },
        source="test",
    )
    req_research = _request(
        mode="agent_research",
        chain=[("life", (), "life-area")],
    )
    route = route_request(req_research, [project], config.routes)
    assert isinstance(route, Route)
    # Research passes because beads, research, agents are all private.
    assert (
        qualify_exposure(
            req_research,
            route,
            resolver,
            config,
            mode="research",
        )
        == ()
    )
    # Direct fails because primary is public and allow_public is off.
    direct_refusals = qualify_exposure(
        _request(mode="agent", chain=[("life", (), "life-area")]),
        route,
        resolver,
        config,
        mode="direct",
    )
    assert [r.code for r in direct_refusals] == ["public_store"]
    assert "public store: primary" in direct_refusals[0].message

    # recheck_destination accepts explicit mode (e.g. after claim stripped the tag).
    from bob_sase.enforcement import (
        EnforcementSupport,
        ModeCapabilities,
        ResearchSupport,
    )

    research_caps = ModeCapabilities(
        enforcement=EnforcementSupport(True, True),
        research=ResearchSupport(True, True),
        research_swarm_macro=True,
    )
    claimed_line = _request(mode=None, chain=[("life", (), "life-area")])
    rechecked = recheck_destination(
        claimed_line,
        route.destination,
        projects=[project],
        visibility=resolver,
        config=config,
        mode="research",
        capabilities=research_caps,
    )
    assert rechecked == ()
    # Same claimed line in direct mode fails because primary is public.
    rechecked_direct = recheck_destination(
        claimed_line,
        route.destination,
        projects=[project],
        visibility=resolver,
        config=config,
        mode="direct",
    )
    assert [r.code for r in rechecked_direct] == ["public_store"]


def test_research_mode_gating_off_without_enforcement_and_enabled() -> None:
    project = _sidecar_project()
    research_req = _request(mode="agent", chain=[("life", (), "life-area")])

    # Explicit manual mode still obeys the configured mode switch.
    off_cfg = parse_config({}, source="test")
    off_item = classify(
        research_req,
        projects=[project],
        visibility=lambda _p: PRIVATE,
        config=off_cfg,
        mode="research",
    )
    assert [r.code for r in off_item.refusals] == ["mode_disabled"]

    # modes.research=true without enforcement -> enforcement_required refusal.
    no_enf_cfg = parse_config(
        {"modes": {"research": True}},
        source="test",
    )
    no_enf = classify(
        research_req,
        projects=[project],
        visibility=lambda _p: PRIVATE,
        config=no_enf_cfg,
        mode="research",
    )
    assert [r.code for r in no_enf.refusals] == ["enforcement_required"]
    assert "research mode needs enforcement enabled" in no_enf.refusals[0].message

    # modes.research=true + enforcement.enabled=true -> launchable, medium size.
    on_cfg = parse_config(
        {
            "enforcement": {"enabled": True},
            "modes": {"research": True},
        },
        source="test",
    )
    on_item = classify(
        research_req,
        projects=[project],
        visibility=lambda _p: PRIVATE,
        config=on_cfg,
        mode="research",
        capabilities=ModeCapabilities(
            enforcement=EnforcementSupport(True, True),
            research=ResearchSupport(True, True),
            research_swarm_macro=True,
        ),
    )
    assert on_item.launchable is True
    assert on_item.refusals == ()
    assert on_item.size == "medium"


def test_plan_mode_is_default_off_requires_enforcement_and_uses_large_size() -> None:
    project = _sidecar_project()
    plan_req = _request(mode="agent", chain=[("life", (), "life-area")])
    off = classify(
        plan_req,
        projects=[project],
        visibility=lambda _p, _mode: PRIVATE,
        config=parse_config({}, source="test"),
        mode="plan",
    )
    assert [refusal.code for refusal in off.refusals] == ["mode_disabled"]

    no_enforcement = classify(
        plan_req,
        projects=[project],
        visibility=lambda _p, _mode: PRIVATE,
        config=parse_config(
            {"modes": {"plan": True}},
            source="test",
        ),
        mode="plan",
    )
    assert [refusal.code for refusal in no_enforcement.refusals] == [
        "plan_enforcement_required"
    ]

    enabled = classify(
        plan_req,
        projects=[project],
        visibility=lambda _p, _mode: PRIVATE,
        config=parse_config(
            {
                "enforcement": {"enabled": True},
                "modes": {"plan": True},
            },
            source="test",
        ),
        capabilities=ModeCapabilities(
            enforcement=EnforcementSupport(True, True), plan=PlanSupport(True)
        ),
        mode="plan",
    )
    assert enabled.launchable and enabled.refusals == ()
    assert enabled.size == "large"


def test_enabled_modes_fail_closed_on_injected_missing_sase_support() -> None:
    project = _sidecar_project()
    plan_req = _request(mode="agent", chain=[("life", (), "life-area")])
    plan_config = parse_config(
        {
            "enforcement": {"enabled": True},
            "modes": {"plan": True},
        },
        source="test",
    )
    plan_capabilities = ModeCapabilities(
        enforcement=EnforcementSupport(True, True), plan=PlanSupport(False)
    )
    plan = classify(
        plan_req,
        projects=[project],
        visibility=lambda _p, _mode: PRIVATE,
        config=plan_config,
        capabilities=plan_capabilities,
        mode="plan",
    )
    assert [item.code for item in plan.refusals] == ["delegated_close_unavailable"]
    route = route_request(plan_req, [project], plan_config.routes)
    assert isinstance(route, Route)
    assert [
        item.code
        for item in recheck_destination(
            plan_req,
            route.destination,
            projects=[project],
            config=plan_config,
            visibility=lambda _p, _mode: PRIVATE,
            capabilities=plan_capabilities,
            mode="plan",
        )
    ] == ["delegated_close_unavailable"]

    research_req = _request(mode="agent", chain=[("life", (), "life-area")])
    research_config = parse_config(
        {
            "enforcement": {"enabled": True},
            "modes": {"research": True},
        },
        source="test",
    )
    research = classify(
        research_req,
        projects=[project],
        visibility=lambda _p, _mode: PRIVATE,
        config=research_config,
        mode="research",
        capabilities=ModeCapabilities(
            enforcement=EnforcementSupport(False, True),
            research=ResearchSupport(False, True),
            research_swarm_macro=False,
        ),
    )
    assert [item.code for item in research.refusals] == [
        "enforcement_support_unavailable",
        "research_lookup_unavailable",
        "research_swarm_unavailable",
    ]

    for support in (
        EnforcementSupport(False, True),
        EnforcementSupport(True, False),
    ):
        item = classify(
            research_req,
            projects=[project],
            visibility=lambda _p, _mode: PRIVATE,
            config=research_config,
            mode="research",
            capabilities=ModeCapabilities(
                enforcement=support,
                research=ResearchSupport(True, True),
                research_swarm_macro=True,
            ),
        )
        assert [refusal.code for refusal in item.refusals] == [
            "enforcement_support_unavailable"
        ]

    for support in (
        ResearchSupport(False, True),
        ResearchSupport(True, False),
    ):
        item = classify(
            research_req,
            projects=[project],
            visibility=lambda _p, _mode: PRIVATE,
            config=research_config,
            mode="research",
            capabilities=ModeCapabilities(
                enforcement=EnforcementSupport(True, True),
                research=support,
                research_swarm_macro=True,
            ),
        )
        assert [refusal.code for refusal in item.refusals] == [
            "research_lookup_unavailable"
        ]


def test_scan_resolves_enabled_capabilities_once_and_skips_disabled_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bob_sase.enforcement as enforcement

    project = _sidecar_project()
    real_detect_mode_capabilities = enforcement.detect_mode_capabilities
    text = "#plan\n"
    plan_req = _block_request(text, mode="agent", chain=[("life", (), "life-area")])
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    enabled = parse_config(
        {
            "enforcement": {"enabled": True},
            "modes": {"plan": True},
        },
        source="test",
    )
    calls: list[tuple[bool, bool]] = []
    capabilities = ModeCapabilities(
        enforcement=EnforcementSupport(True, True), plan=PlanSupport(False)
    )
    monkeypatch.setattr(
        enforcement,
        "detect_mode_capabilities",
        lambda **kwargs: (
            calls.append((kwargs["plan_enabled"], kwargs["research_enabled"]))
            or capabilities
        ),
    )
    report = scan(
        [plan_req, plan_req],
        projects=[project],
        config=enabled,
        visibility=lambda _p, _mode: PRIVATE,
        analyzer=analyzer,
    )
    assert calls == [(True, False)]
    assert [[refusal.code for refusal in item.refusals] for item in report.items] == [
        ["delegated_close_unavailable"],
        ["delegated_close_unavailable"],
    ]

    monkeypatch.setattr(
        enforcement,
        "detect_mode_capabilities",
        real_detect_mode_capabilities,
    )
    monkeypatch.setattr(
        enforcement,
        "detect_enforcement_support",
        lambda: (_ for _ in ()).throw(AssertionError("disabled mode was probed")),
    )
    disabled = parse_config({"modes": {"plan": True}}, source="test")
    held = scan(
        [plan_req],
        projects=[project],
        config=disabled,
        visibility=lambda _p, _mode: PRIVATE,
        analyzer=analyzer,
    )
    assert [refusal.code for refusal in held.items[0].refusals] == [
        "plan_enforcement_required"
    ]


# --------------------------------------------------------------------------- #
# Dynamic output stores (sase_block routing)
# --------------------------------------------------------------------------- #


def _block_request(text: str, **changes: Any) -> AgentRequest:
    """The gkeep-images request carrying a present ``sase`` block."""
    data = copy.deepcopy(
        v2_envelope(fixture_json("agents_requests.json"))["requests"][0]
    )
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
    data["sase_block"] = present_block(text)
    return AgentRequest.from_json(data)


def test_for_stores_aggregates_explicit_tuples_and_memoizes() -> None:
    project = _sidecar_project()
    resolver = VisibilityResolver(
        [
            _sidecar_repo("life-area", kind="primary", visibility="public"),
            _sidecar_repo("beads", visibility="private"),
            _sidecar_repo("research", visibility="private"),
            _sidecar_repo("agents", visibility="private"),
        ]
    )
    pair = resolver.for_stores(project, ("beads", "research"))
    assert pair.visibility == "private"
    assert pair.detail is None
    assert resolver.for_stores(project, ("beads", "research")) is pair
    # A mode-wide aggregate still delegates to the same per-store answers.
    assert resolver.for_project_mode(project, "research").visibility == "private"
    with_primary = resolver.for_stores(project, ("beads", "primary"))
    assert with_primary.visibility == "public"
    assert with_primary.detail == "public store: primary"
    assert resolver.for_stores(project, ()).visibility == "unknown"


def test_resolve_store_visibility_prefers_stores_over_mode() -> None:
    project = _sidecar_project()
    resolver = VisibilityResolver(
        [
            _sidecar_repo("life-area", kind="primary", visibility="public"),
            _sidecar_repo("beads", visibility="private"),
            _sidecar_repo("research", visibility="private"),
            _sidecar_repo("agents", visibility="private"),
        ]
    )
    assert (
        resolve_store_visibility(
            resolver, project, "direct", stores=("beads", "research")
        ).visibility
        == "private"
    )
    assert resolve_store_visibility(resolver, project, "direct").visibility == "public"


def test_classify_direct_block_reports_digest_stores_and_cmdsub() -> None:
    text = "$(echo hi)\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={text: SaseBlockAnalysisFacts(has_command_substitution=True)},
    )
    item = classify(
        _block_request(text),
        projects=_projects(),
        config=_config(),
        visibility=lambda project: PRIVATE,
        analyzer=analyzer,
    )
    assert item.launchable is True
    assert item.effective_mode == "direct"
    assert item.size == "medium"
    assert item.output_stores == ("beads", "agents", "primary")
    assert item.requires_cmdsub_gate is True
    assert item.research_linker is False
    assert item.sase_block_digest is not None


def test_classify_derived_plan_uses_derived_stores() -> None:
    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    seen: list[tuple[str, ...] | None] = []

    def _visibility(
        project: SaseProject, mode: str = "direct", *, stores: Any = None
    ) -> StoreVisibility:
        seen.append(tuple(stores) if stores is not None else None)
        return PRIVATE

    item = classify(
        _block_request(text),
        projects=_projects(),
        config=_config(
            {"enforcement": {"enabled": True}, "modes": {"plan": True}},
        ),
        visibility=_visibility,
        capabilities=ModeCapabilities(
            enforcement=EnforcementSupport(True, True),
            plan=PlanSupport(True),
        ),
        analyzer=analyzer,
    )
    assert item.launchable is True
    assert item.effective_mode == "plan"
    assert item.size == "large"
    assert item.output_stores == ("beads", "plans", "agents", "primary")
    assert ("beads", "plans", "agents", "primary") in seen


def test_classify_private_source_uses_derived_stores() -> None:
    text = "#plan\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    request = _block_request(text, chain=[("priv", ["bob-cli"])])
    config = _config(
        {
            "private_sources": ["priv"],
            "allow_public": True,
            "enforcement": {"enabled": True},
            "modes": {"plan": True},
        }
    )
    refused = classify(
        request,
        projects=_projects(),
        config=config,
        visibility=lambda project: PUBLIC,
        capabilities=ModeCapabilities(
            enforcement=EnforcementSupport(True, True),
            plan=PlanSupport(True),
        ),
        analyzer=analyzer,
    )
    assert [r.code for r in refused.refusals] == ["private_source"]
    allowed = classify(
        request,
        projects=_projects(),
        config=config,
        visibility=lambda project: PRIVATE,
        capabilities=ModeCapabilities(
            enforcement=EnforcementSupport(True, True),
            plan=PlanSupport(True),
        ),
        analyzer=analyzer,
    )
    assert allowed.launchable is True


def test_classify_invalid_block_never_consults_the_analyzer() -> None:
    analyzer = FakeSaseBlockAnalyzer()
    data = copy.deepcopy(
        v2_envelope(fixture_json("agents_requests.json"))["requests"][0]
    )
    data["sase_block"] = invalid_block("duplicate_sase_block")
    item = classify(
        AgentRequest.from_json(data),
        projects=_projects(),
        config=_config(),
        visibility=lambda project: PRIVATE,
        analyzer=analyzer,
    )
    assert [r.code for r in item.refusals] == ["duplicate_sase_block"]
    assert analyzer.calls == []


def test_classify_retired_tag_never_consults_the_analyzer() -> None:
    analyzer = FakeSaseBlockAnalyzer()
    item = classify(
        _block_request("#plan\n", mode="agent_plan"),
        projects=_projects(),
        config=_config(),
        visibility=lambda project: PRIVATE,
        analyzer=analyzer,
    )
    assert "retired_agent_tag" in [r.code for r in item.refusals]
    assert analyzer.calls == []


# --------------------------------------------------------------------------- #
# Planning swarms through the real SaseDirectory.visibility forwarding
# --------------------------------------------------------------------------- #

PLANNING_SWARM = "#research_swarm(plan=true) Check docs\n"
PLANNING_STORES = ("beads", "research", "agents", "plans", "primary")
READY_ALL = ModeCapabilities(
    enforcement=EnforcementSupport(True, True),
    plan=PlanSupport(True),
    research=ResearchSupport(True, True),
    research_swarm_macro=True,
)


def _swarm_analyzer(*, plan: bool = True) -> FakeSaseBlockAnalyzer:
    from bob_sase.sase_api import SaseBlockTaskDispatchFacts

    stores = PLANNING_STORES if plan else ("beads", "research", "agents")
    macro = SaseBlockMacroFacts(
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
    return FakeSaseBlockAnalyzer(
        discovery={PLANNING_SWARM: SaseBlockAnalysisFacts()},
        results={
            PLANNING_SWARM: SaseBlockAnalysisFacts(
                macros=(macro,),
                plan_requested=plan,
                linker_requested=False,
                output_stores=stores,
            )
        },
    )


def _life_directory(
    *, public: tuple[str, ...] = (), unknown: tuple[str, ...] = ()
) -> tuple[SaseProject, Any]:
    """The life-area project behind a real resolver in a real SaseDirectory."""
    from bob_sase.intake import SaseDirectory

    project = _sidecar_project()
    repos = []
    for name in ("life-area", "beads", "research", "agents", "plans"):
        kind = "primary" if name == "life-area" else "sidecar"
        store = "primary" if name == "life-area" else name
        if store in unknown:
            repos.append(_sidecar_repo(name, kind=kind))
        else:
            visibility = "public" if store in public else "private"
            repos.append(_sidecar_repo(name, kind=kind, visibility=visibility))
    # Never ask a real `gh`: an undeclared store must stay unknown.
    resolver = VisibilityResolver(repos, gh_bin="bob-sase-test-no-gh")
    return project, SaseDirectory(lambda: [project], lambda: resolver)


def _life_config(**changes: Any) -> Any:
    block: dict[str, Any] = {
        "allow_public": True,
        "enforcement": {"enabled": True},
        "modes": {"plan": True, "research": True},
    }
    block.update(changes)
    return parse_config(block, source="test")


#: A task under the private ``journal`` note, routed to life-area by ``life``.
PRIVATE_CHAIN = [("journal",), ("life", (), "life-area")]
LIFE_CHAIN = [("life", (), "life-area")]


def _swarm_item(
    directory: Any,
    project: SaseProject,
    *,
    chain: list[tuple[Any, ...]] = LIFE_CHAIN,
    plan: bool = True,
    config: Any | None = None,
) -> Any:
    return classify(
        _block_request(PLANNING_SWARM, chain=chain),
        projects=[project],
        config=config or _life_config(),
        visibility=directory.visibility,
        capabilities=READY_ALL,
        analyzer=_swarm_analyzer(plan=plan),
    )


def test_planning_swarm_classifies_as_large_research_with_all_stores() -> None:
    project, directory = _life_directory()
    item = _swarm_item(directory, project)
    assert item.launchable is True
    assert item.effective_mode == "research"
    assert item.size == "large"
    assert item.output_stores == PLANNING_STORES
    assert item.store is not None and item.store.visibility == "private"


@pytest.mark.parametrize("store", ["plans", "primary"])
def test_planning_swarm_refuses_when_only_plans_or_primary_is_public(
    store: str,
) -> None:
    project, directory = _life_directory(public=(store,))
    item = _swarm_item(directory, project, config=_life_config(allow_public=False))
    assert [r.code for r in item.refusals] == ["public_store"]
    assert f"public store: {store}" in item.refusals[0].message
    assert "gh_" not in item.refusals[0].message
    # The same swarm without planning never writes plans or primary.
    assert _swarm_item(directory, project, plan=False).launchable is True


@pytest.mark.parametrize("store", ["plans", "primary"])
def test_planning_swarm_holds_when_plans_or_primary_is_unknown(store: str) -> None:
    project, directory = _life_directory(unknown=(store,))
    item = _swarm_item(directory, project)
    assert [r.code for r in item.refusals] == ["store_unknown"]
    assert store in item.refusals[0].message
    assert _swarm_item(directory, project, plan=False).launchable is True


@pytest.mark.parametrize("store", ["plans", "primary"])
def test_planning_swarm_protects_private_sources_on_classify_and_recheck(
    store: str,
) -> None:
    project, directory = _life_directory(public=(store,))
    config = _life_config(private_sources=["journal"], allow_public=True)
    item = _swarm_item(directory, project, chain=PRIVATE_CHAIN, config=config)
    assert [r.code for r in item.refusals] == ["private_source"]
    assert "Check docs" not in item.refusals[0].message
    rechecked = recheck_destination(
        _block_request(PLANNING_SWARM, chain=PRIVATE_CHAIN),
        Destination.of(project),
        projects=[project],
        config=config,
        visibility=directory.visibility,
        mode="research",
        capabilities=READY_ALL,
        analyzer=_swarm_analyzer(),
    )
    assert [r.code for r in rechecked] == ["private_source"]
    # A private chain is fine once every derived store is proven private.
    private_project, private_directory = _life_directory()
    assert (
        recheck_destination(
            _block_request(PLANNING_SWARM, chain=PRIVATE_CHAIN),
            Destination.of(private_project),
            projects=[private_project],
            config=config,
            visibility=private_directory.visibility,
            mode="research",
            capabilities=READY_ALL,
            analyzer=_swarm_analyzer(),
        )
        == ()
    )


def test_refused_planning_swarm_still_reports_its_derived_decision() -> None:
    project, directory = _life_directory(public=("plans",))
    item = _swarm_item(
        directory,
        project,
        config=_life_config(
            allow_public=False, modes={"plan": False, "research": True}
        ),
    )
    assert [r.code for r in item.refusals] == ["mode_disabled", "public_store"]
    assert item.effective_mode == "research"
    assert item.size == "large"
    assert item.output_stores == PLANNING_STORES
    assert item.sase_block_digest is not None
    assert item.store is not None and item.store.visibility == "public"


# --------------------------------------------------------------------------- #
# agent_instructions
# --------------------------------------------------------------------------- #


def _instructed(*values: dict[str, Any] | None, **changes: Any) -> AgentRequest:
    """The gkeep-images request with instructions on ``bob``, then on ``dev``."""
    chain = copy.deepcopy(fixture_json("agents_requests.json"))["requests"][0][
        "parent_chain"
    ]
    for entry, value in zip(chain, values, strict=True):
        entry["agent_instructions"] = value
    return _request(parent_chain=chain, **changes)


def test_unreadable_instructions_refuse_and_name_each_note() -> None:
    assert _classify(_instructed(told("Check."), None)) == []
    request = _instructed(untellable("item 2 is a number, not text"), untellable())
    item = classify(
        request,
        projects=_projects(),
        config=_config(),
        visibility=lambda project: PRIVATE,
    )
    assert [refusal.to_json() for refusal in item.refusals] == [
        {
            "code": "invalid_agent_instructions",
            "message": f"agent_instructions on {note} cannot be read: {problem} · "
            f"put quotes around each item in {note}.md",
        }
        for note, problem in (
            ("bob", "item 2 is a number, not text"),
            ("dev", "item 1 is cut short at an unquoted #"),
        )
    ]


def test_unreadable_instructions_come_after_the_tasks_own_refusals() -> None:
    request = _instructed(None, untellable(), flags={"prj_line": True})
    assert _classify(request, store=PUBLIC) == [
        "prj_line",
        "invalid_agent_instructions",
        "public_store",
    ]


def _waiting_scan(
    scan: Callable[..., tuple[int, str, str]],
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
    *waits: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """The scan of one task as JSON and as text."""
    data = fixture_json("agents_requests_migrated.json")
    data["requests"] = data["requests"][:1]
    fake_bob.respond(["agents", "requests"], json_data=v4_envelope(data, waits))
    answers = [scan(capsys, "--dry-run", *more)[1] for more in (["-f", "json"], [])]
    return json.loads(answers[0]), answers[1]


def test_scan_lists_a_waiting_task_and_what_it_waits_for(
    scan_world: Callable[..., tuple[int, str, str]],
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
) -> None:
    waits = (
        waits_on("waiting", "agent_active", title="Mix the soil"),
        waits_on("finished", "landed", title="Buy the soil"),
        waits_on("needs_you", "agent_failed"),
    )
    data, text = _waiting_scan(scan_world, fake_bob, capsys, *waits)
    assert data["counts"] == {
        "tagged": 1,
        "launchable": 0,
        "waiting": 1,
        "refused": 0,
    }
    (task,) = data["tasks"]
    assert (task["waiting"], task["launchable"], task["refusal"]) == (True, False, None)
    assert task["waits_for"] == list(waits)
    assert text.splitlines()[1].endswith(
        "⧗ after “Fix the parser” (needs you: agent_failed), “Mix the soil” "
        "(waiting: agent_active)"
    )
    assert "1 tagged · 0 would launch · 1 waiting · 0 refused · dry run" in text


def test_scan_refuses_a_wait_that_can_never_end(
    scan_world: Callable[..., tuple[int, str, str]],
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
) -> None:
    waits = (waits_on("waiting", "agent_active"), waits_on("refused", "target_missing"))
    data, text = _waiting_scan(scan_world, fake_bob, capsys, *waits)
    assert (data["counts"]["waiting"], data["counts"]["refused"]) == (0, 1)
    (task,) = data["tasks"]
    assert (task["waiting"], task["launchable"]) == (False, False)
    assert task["refusal"] == {
        "code": "wait_target_missing",
        "message": "a task it starts after can't be found · fix or remove that link",
    }
    assert "a task it starts after can't be found" in text and "waiting" not in text


def test_a_task_with_finished_waits_would_launch(
    scan_world: Callable[..., tuple[int, str, str]],
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data, text = _waiting_scan(
        scan_world, fake_bob, capsys, waits_on("finished", "landed")
    )
    assert data["counts"]["launchable"] == 1
    assert "✓ would launch" in text and "waiting" not in text
