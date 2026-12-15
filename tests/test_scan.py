"""``sase bob scan --dry-run``: routing, store visibility, and refusals."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.cli import main
from bob_sase.commands import display_width
from bob_sase.config import parse_config
from bob_sase.journal import state_dir
from bob_sase.models import AgentRequest
from bob_sase.sase_client import SaseProject, SaseRepo
from bob_sase.scan import Refusal, Route, classify, route_request
from bob_sase.visibility import (
    CACHE_FILE,
    StoreVisibility,
    VisibilityResolver,
    github_slug,
)
from fakes.fake_bob import FakeBob, FakeCli, fixture_json
from fakes.sase_data import PROJECTS, REPOS, project_row, repo_row

pytestmark = pytest.mark.usefixtures("use_config")

PRIVATE = StoreVisibility("o/r", "private", "gh")
PUBLIC = StoreVisibility("o/r", "public", "gh")


def _projects(*rows: dict[str, Any]) -> list[SaseProject]:
    return [
        SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(rows or PROJECTS)
    ]


def _request(**changes: Any) -> AgentRequest:
    """The gkeep-images request, changed: ``chain=[...]`` replaces parent_chain."""
    data = copy.deepcopy(fixture_json("agents_requests.json")["requests"][0])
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


def _classify(
    request: AgentRequest,
    *,
    store: StoreVisibility = PRIVATE,
    config: dict[str, Any] | None = None,
) -> list[str]:
    item = classify(
        request,
        projects=_projects(),
        config=parse_config(config or {}, source="test"),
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
        ({"mode": "agent_plan"}, "later_epic"),
        ({"mode": "agent_research"}, "later_epic"),
        ({"flags": {"gmail": True}}, "gmail"),
        ({"flags": {"recurring": True}}, "recurring"),
        ({"flags": {"prj_line": True}}, "prj_line"),
        ({"chain": [("inbox",)]}, "no_route"),
    ],
)
def test_each_refusal(changes: dict[str, Any], code: str) -> None:
    assert _classify(_request(**changes)) == [code]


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
        config=parse_config({}, source="test"),
        visibility=lambda project: PRIVATE,
    )
    assert [refusal.message for refusal in item.refusals] == [
        "derived Blocked (unknown)",
        "#agent_research is supported in a later epic",
        "Gmail-derived task",
        "recurring task",
        "a ^prj project line",
    ]
    assert not item.launchable


def test_a_public_store_refuses_unless_the_project_is_allowed() -> None:
    assert _classify(_request(), store=PUBLIC) == ["public_store"]
    allowed = {"public_ok": ["BOB-CLI"]}
    assert _classify(_request(), store=PUBLIC, config=allowed) == []
    item = classify(
        _request(),
        projects=_projects(),
        config=parse_config({}, source="test"),
        visibility=lambda project: PUBLIC,
    )
    assert item.refusals[0].message == (
        "public bead store o/r · add bob-cli to bob_sase.public_ok"
    )


def test_unknown_visibility_is_treated_as_public() -> None:
    unknown = StoreVisibility(None, "unknown", "none", "`gh` is not installed")
    item = classify(
        _request(),
        projects=_projects(),
        config=parse_config({}, source="test"),
        visibility=lambda project: unknown,
    )
    assert [refusal.code for refusal in item.refusals] == ["store_unknown"]
    assert item.refusals[0].message == (
        "bead store visibility unknown: `gh` is not installed (treated as public) "
        "· add bob-cli to bob_sase.public_ok"
    )
    assert unknown.glyph == "🌐"
    allowed = {"public_ok": ["gh_bobs-org__bob-cli"]}
    assert _classify(_request(), store=unknown, config=allowed) == []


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
) -> None:
    code, out, _ = scan_world(capsys, "--dry-run", "-f", "json")
    assert code == 0
    data = json.loads(out)
    assert data["schema_version"] == 1
    assert data["dry_run"] is True
    assert data["counts"] == {"tagged": 4, "launchable": 1, "refused": 3}
    first = data["tasks"][0]
    assert first == {
        "locator": "bob.md#^gkeep-images",
        "block_id": "gkeep-images",
        "digest": "234ada6d5833",
        "lane": "ready",
        "mode": "agent",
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
        "launchable": True,
        "refusal": None,
        "refusals": [],
    }
    assert [task["refusal"]["code"] for task in data["tasks"][1:]] == [
        "blocked",
        "gmail",
        "later_epic",
    ]
    assert [r["code"] for r in data["tasks"][1]["refusals"]] == [
        "blocked",
        "later_epic",
    ]
    # Write nothing anywhere: only read verbs, and the vault stays empty.
    assert fake_bob.argvs() == [["agents", "requests", "-f", "json"]]
    assert list(vault.iterdir()) == []


def test_scan_text(
    scan_world: Callable[..., tuple[int, str, str]],
    capsys: pytest.CaptureFixture[str],
    use_config: Callable[[Any], None],
) -> None:
    use_config({"public_ok": ["nope"], "routez": {}})
    code, out, _ = scan_world(capsys, "--dry-run")
    assert code == 0
    lines = out.splitlines()
    assert lines[0].split() == ["ROUTE", "MODE", "SIZE", "TASK", "REFUSAL"]
    assert lines[1].startswith("🔒 bob-cli  agent")
    assert lines[1].endswith("✓ would launch")
    assert "derived Blocked (unknown) (+1 more)" in lines[2]
    assert lines[3].endswith("Gmail-derived task")
    assert "#agent_research is supported in a later epic" in lines[4]
    # Columns line up on screen even though the lock glyph is two cells wide.
    route_cell = lines[1][: lines[1].index("agent")]
    assert display_width(route_cell) == lines[0].index("MODE")
    assert (
        "⚠ bob_sase.routez: unknown key (did you mean `routes`?); it is ignored" in out
    )
    assert lines[-1] == (
        "4 tagged · 1 would launch · 3 refused · dry run: nothing was written "
        "or launched"
    )


def test_scan_with_nothing_tagged_skips_sase(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    empty = copy.deepcopy(fixture_json("agents_requests.json"))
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
