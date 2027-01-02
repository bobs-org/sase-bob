"""The read-only destination preview and private life-area sentinel check."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any

import pytest

import bob_sase.commands as commands
from bob_sase.cli import main
from bob_sase.enforcement import (
    EnforcementSupport,
    ModeCapabilities,
    PlanSupport,
    ResearchSupport,
)
from bob_sase.sase_api import SaseNotifier
from bob_sase.scan import Refusal
from fakes.fake_bob import FakeBob, FakeCli, fixture_json, v2_envelope, v3_envelope
from fakes.fake_vault import told, waits_on
from fakes.sase_data import project_row, repo_row

pytestmark = pytest.mark.usefixtures("use_config")


def _repos(
    project: str,
    project_key: str,
    *,
    public: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    rows = [
        repo_row(
            project,
            project_key,
            name="primary",
            kind="primary",
            visibility="public" if "primary" in public else "private",
        )
    ]
    rows.extend(
        repo_row(
            project,
            project_key,
            name=name,
            visibility="public" if name in public else "private",
        )
        for name in ("beads", "plans", "research", "agents", "attachments")
        if name in public or name != "attachments"
    )
    return rows


def _sase_world(
    fake_sase: FakeCli,
    *,
    projects: list[dict[str, Any]],
    repos: list[dict[str, Any]],
) -> None:
    fake_sase.respond(["project", "list", "--json"], json_data=projects)
    fake_sase.respond(["repo", "list", "--all", "--json"], json_data={"repos": repos})


def _request_reply() -> dict[str, Any]:
    item = v2_envelope(fixture_json("agents_requests.json"))["requests"][0]
    return {"schema_version": 2, "request": item}


def test_preview_shows_all_modes_without_task_text_or_project_keys(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    use_config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bob_sase import enforcement as enforcement_mod

    real_detect = enforcement_mod.detect_mode_capabilities

    def _with_swarm(*, plan_enabled: bool, research_enabled: bool):  # type: ignore[no-untyped-def]
        caps = real_detect(plan_enabled=plan_enabled, research_enabled=research_enabled)
        return caps.__class__(
            enforcement=caps.enforcement,
            plan=caps.plan,
            research=caps.research,
            research_swarm_macro=True,
        )

    monkeypatch.setattr(enforcement_mod, "detect_mode_capabilities", _with_swarm)
    fake_bob.modern()
    key = "gh_bobs-org__bob-cli"
    _sase_world(
        fake_sase,
        projects=[project_row(key, "bob-cli")],
        repos=_repos("bob-cli", key),
    )
    use_config(
        {
            "enforcement": {"enabled": True},
            "modes": {"plan": True, "research": True},
        }
    )

    code = main(
        ["preview", "--task", "bob.md#^gkeep-images", "-f", "json"],
        prog="sase bob",
    )
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert code == 0
    assert data["route"] == {
        "project": "bob-cli",
        "via": "sase_project",
        "note": "bob",
    }
    assert data["request"] is None
    assert data["destination_label"] == "→ bob-cli 🔒"
    assert data["visibility"] == "private"
    assert {mode: row["size"] for mode, row in data["modes"].items()} == {
        "direct": "medium",
        "plan": "large",
        "research": "medium",
    }
    assert all(row["allowed"] for row in data["modes"].values())
    assert "Fix images from Google Keep!" not in captured.out
    assert key not in captured.out and "project_key" not in captured.out
    assert fake_bob.argvs() == [
        ["agents", "requests", "--task", "bob.md#^gkeep-images", "-f", "json"]
    ]


def test_preview_reports_a_local_hold_without_changing_admission(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bob_sase.ledger import LedgerState as S
    from bob_sase.ledger import open_ledger
    from tests.test_ledger import _reserved

    fake_bob.modern()
    key = "gh_bobs-org__bob-cli"
    _sase_world(
        fake_sase, projects=[project_row(key, "bob-cli")], repos=_repos("bob-cli", key)
    )
    with open_ledger() as ledger:
        req = _reserved(ledger, "gkeep-images")
        ledger.transition(
            req.request_id, expect=S.RESERVED, to=S.HELD, reason="task changed"
        )
    argv = ["preview", "--task", req.anchor]
    assert main([*argv, "-f", "json"], prog="sase bob") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["request"] == {"state": "held", "reason": "task changed"}
    assert data["modes"]["direct"]["allowed"]
    assert main(argv, prog="sase bob") == 0
    assert "  held · task changed" in capsys.readouterr().out.splitlines()


def test_preview_names_the_notes_that_give_instructions_and_quotes_none(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    _sase_world(fake_sase, projects=[], repos=[])

    def preview(*notes: tuple[str, dict[str, Any] | None]) -> tuple[str, Any]:
        reply = v3_envelope(fixture_json("agents_requests_task_migrated.json"))
        reply["request"]["parent_chain"] = [
            {"stem": stem, "path": f"{stem}.md", "kind": "area"}
            | ({} if value is None else {"agent_instructions": value})
            for stem, value in notes
        ]
        fake_bob.respond(["agents", "requests", "--task"], json_data=reply)
        argv = ["preview", "--task", "bob.md#^gkeep-images"]
        assert main(argv, prog="sase bob") == 0
        text = capsys.readouterr().out
        assert main([*argv, "-f", "json"], prog="sase bob") == 0
        return text, json.loads(capsys.readouterr().out)

    plain_text, plain = preview(("sase_bob", None), ("dev", None))
    assert plain["instructions_from"] == [] and "instructions" not in plain_text
    text, data = preview(
        ("sase_bob", told("SECRET near")), ("walked", None), ("dev", told("SECRET far"))
    )
    assert data["instructions_from"] == ["dev", "sase_bob"]
    assert "\n  instructions from dev, sase_bob\n" in text
    assert "SECRET" not in text + json.dumps(data)
    # One additive key and one line; the Obsidian card reads the rest as before.
    assert data["schema_version"] == 1
    assert {**data, "instructions_from": []} == plain
    assert text.replace("  instructions from dev, sase_bob\n", "") == plain_text


def test_preview_says_what_the_task_waits_for(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = "gh_bobs-org__bob-cli"
    _sase_world(
        fake_sase,
        projects=[project_row(key, "bob-cli")],
        repos=_repos("bob-cli", key),
    )

    def preview(*waits: dict[str, Any]) -> tuple[dict[str, Any], str]:
        fake_bob.modern().requests_v4(waits, task=True)
        argv = ["preview", "--task", "bob.md#^gkeep-images"]
        assert main([*argv, "-f", "json"], prog="sase bob") == 0
        data = json.loads(capsys.readouterr().out)
        assert main(argv, prog="sase bob") == 0
        return data, capsys.readouterr().out

    done = waits_on("finished", "landed")
    data, plain = preview(done)
    assert data["waits_for"] == [done]
    assert data["modes"]["direct"]["allowed"] is True and "⧗" not in plain

    # A task that waits can still be tagged: its agent starts later.
    waiting = waits_on("waiting", "agent_active")
    data, text = preview(done, waiting)
    assert data["waits_for"] == [done, waiting]
    assert data["modes"]["direct"]["allowed"] is True
    assert data["modes"]["direct"]["arming"]["allowed"] is True
    line = "  ⧗ after “Fix the parser” (waiting: agent_active)\n"
    assert line in text and text.replace(line, "") == plain

    # A tag on a task that can never start would only get a warning row.
    data, text = preview(waits_on("refused", "loop"))
    refusal = {
        "code": "wait_loop",
        "message": "the tasks it starts after lead back to it · remove one of those "
        "links",
    }
    row = data["modes"]["direct"]
    assert (row["allowed"], row["refusal"]) == (False, refusal)
    assert row["arming"] == {"allowed": False, "refusal": refusal}
    assert not any(row["allowed"] for row in data["modes"].values())
    assert "✗ refused" in text and refusal["message"] in text


def test_preview_text_reports_a_missing_route_without_leaking_task_text(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    _sase_world(fake_sase, projects=[], repos=[])

    code = main(
        ["preview", "--task", "bob.md#^gkeep-images"],
        prog="sase bob",
    )

    output = capsys.readouterr().out
    assert code == 0
    assert "No route" in output
    assert "refused" in output
    assert "not an enabled SASE project" in output
    assert "Fix images from Google Keep!" not in output


def test_preview_uses_safe_mode_readiness_refusals(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    use_config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bob_sase.enforcement as enforcement

    fake_bob.modern()
    key = "gh_bobs-org__bob-cli"
    _sase_world(
        fake_sase,
        projects=[project_row(key, "bob-cli")],
        repos=_repos("bob-cli", key),
    )
    use_config(
        {
            "enforcement": {"enabled": True},
            "modes": {"plan": True, "research": True},
        }
    )
    monkeypatch.setattr(
        enforcement,
        "detect_mode_capabilities",
        lambda **_kwargs: ModeCapabilities(
            enforcement=EnforcementSupport(False, True),
            plan=PlanSupport(True),
            research=ResearchSupport(True, True),
            research_swarm_macro=True,
        ),
    )

    code = main(
        ["preview", "--task", "bob.md#^gkeep-images", "-f", "json"],
        prog="sase bob",
    )

    data = json.loads(capsys.readouterr().out)
    assert code == 0
    assert data["modes"]["direct"]["allowed"] is True
    assert data["modes"]["plan"]["refusal"]["code"] == (
        "enforcement_support_unavailable"
    )
    assert data["modes"]["research"]["refusal"]["code"] == (
        "enforcement_support_unavailable"
    )


def test_preview_subprocess_failure_never_echoes_task_text(
    fake_bob: FakeBob,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern().respond(
        ["agents", "requests", "--task"],
        stderr="private task body: SECRET_SENTINEL\n",
        exit=2,
    )
    code = main(
        ["preview", "--task", "bob.md#^secret", "-f", "json"],
        prog="sase bob",
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "SECRET_SENTINEL" not in captured.out + captured.err
    assert json.loads(captured.out)["error"]["code"] == "preview_unavailable"


def test_area_check_proves_private_stores_without_emitting_sentinel(
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = "gh_private__body"
    _sase_world(
        fake_sase,
        projects=[project_row(key, "body")],
        repos=_repos("body", key),
    )
    code = main(["area-check", "body", "-f", "json"], prog="sase bob")
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert code == 0 and data["ok"] is True
    (area,) = data["areas"].values()
    assert area["project"] == "body"
    assert area["sentinels_clean"] is True
    assert all(row["visibility"] == "private" for row in area["stores"].values())
    assert area["attachments"] == {"present": False, "ok": True}
    assert "SASE_PRIVATE_SENTINEL_SYNTHETIC" not in captured.out
    assert fake_sase.argvs() == [
        ["project", "list", "--json"],
        ["repo", "list", "--all", "--json"],
    ]


@pytest.mark.parametrize("failure", ["private_refusal", "public_refusal", "exception"])
def test_area_check_fails_closed_when_synthetic_route_fails(
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    key = "gh_private__body"
    _sase_world(
        fake_sase,
        projects=[project_row(key, "body")],
        repos=_repos("body", key),
    )
    original = commands.route_request
    sentinel = "SASE_PRIVATE_SENTINEL_SYNTHETIC"

    def failing_route(request: Any, *args: Any, **kwargs: Any) -> Any:
        if failure == "exception":
            raise RuntimeError(sentinel)
        if (
            failure == "private_refusal"
            and request.locator == "synthetic.md#^private-sentinel"
        ) or (
            failure == "public_refusal"
            and request.locator == "synthetic.md#^public-refusal"
        ):
            return Refusal("synthetic_refusal", sentinel)
        return original(request, *args, **kwargs)

    monkeypatch.setattr(commands, "route_request", failing_route)

    code = main(["area-check", "body", "-f", "json"], prog="sase bob")

    output = capsys.readouterr().out
    data = json.loads(output)
    (area,) = data["areas"].values()
    assert code == 1 and data["ok"] is False
    assert area["sentinels_clean"] is False
    assert sentinel not in output


@pytest.mark.parametrize("leak_surface", ["stream", "log", "notification", "decision"])
def test_area_check_fails_when_captured_synthetic_output_leaks(
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    leak_surface: str,
) -> None:
    key = "gh_private__body"
    _sase_world(
        fake_sase,
        projects=[project_row(key, "body")],
        repos=_repos("body", key),
    )
    sentinel = "SASE_PRIVATE_SENTINEL_SYNTHETIC"
    if leak_surface == "stream":
        original = commands.route_request

        def leaking_route(*args: Any, **kwargs: Any) -> Any:
            print(sentinel)
            return original(*args, **kwargs)

        monkeypatch.setattr(commands, "route_request", leaking_route)
    elif leak_surface == "log":
        original = commands.route_request

        def leaking_route(*args: Any, **kwargs: Any) -> Any:
            logging.warning(sentinel)
            return original(*args, **kwargs)

        monkeypatch.setattr(commands, "route_request", leaking_route)
    elif leak_surface == "notification":
        original = commands.route_request

        def leaking_route(*args: Any, **kwargs: Any) -> Any:
            SaseNotifier().notify(key="synthetic", title=sentinel, notes=())
            return original(*args, **kwargs)

        monkeypatch.setattr(commands, "route_request", leaking_route)
    else:
        original = commands.qualify_exposure

        def leaking_decision(*args: Any, **kwargs: Any) -> Any:
            return (*original(*args, **kwargs), Refusal("leak", sentinel))

        monkeypatch.setattr(commands, "qualify_exposure", leaking_decision)

    code = main(["area-check", "body", "-f", "json"], prog="sase bob")
    captured = capsys.readouterr()
    output = captured.out + captured.err
    data = json.loads(output)
    (area,) = data["areas"].values()
    assert code == 1 and data["ok"] is False
    assert area["sentinels_clean"] is False
    assert sentinel not in output


@pytest.mark.parametrize("public_store", ["research", "attachments"])
def test_area_check_fails_closed_for_public_private_output(
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    public_store: str,
) -> None:
    key = "gh_private__body"
    _sase_world(
        fake_sase,
        projects=[project_row(key, "body")],
        repos=_repos("body", key, public=(public_store,)),
    )
    code = main(["area-check", "body", "-f", "json"], prog="sase bob")
    data = json.loads(capsys.readouterr().out)
    assert code == 1 and data["ok"] is False
    (area,) = data["areas"].values()
    assert area["ok"] is False
    if public_store == "research":
        assert area["stores"]["research"]["visibility"] == "public"
    else:
        assert area["attachments"]["visibility"] == "public"


def test_unknown_area_does_not_echo_a_project_key(
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sase_world(fake_sase, projects=[], repos=[])
    code = main(
        ["area-check", "gh_private__secret-area", "-f", "json"],
        prog="sase bob",
    )
    output = capsys.readouterr().out
    assert code == 1
    assert "gh_private__secret-area" not in output
    assert "Area 1" in output


# --------------------------------------------------------------------------- #
# sase_block preview: derived routing, stores, and the $(...) indicator
# --------------------------------------------------------------------------- #


def _block_request(text: str) -> Any:
    import copy

    from bob_sase.models import AgentRequest
    from fakes.fake_vault import present_block

    data = copy.deepcopy(
        v2_envelope(fixture_json("agents_requests.json"))["requests"][0]
    )
    data["sase_block"] = present_block(text)
    return AgentRequest.from_json(data)


def test_preview_reports_an_absent_block_without_changing_the_route(
    use_config,
) -> None:
    from bob_sase.models import AgentRequest
    from bob_sase.sase_client import SaseProject, SaseRepo
    from bob_sase.visibility import VisibilityResolver

    key = "gh_bobs-org__bob-cli"
    projects = [SaseProject.from_json(project_row(key, "bob-cli"), "p[0]")]
    resolver = VisibilityResolver(
        [
            SaseRepo.from_json(row, f"r[{i}]")
            for i, row in enumerate(_repos("bob-cli", key))
        ]
    )
    use_config({})
    from bob_sase.config import load_config

    item = v2_envelope(fixture_json("agents_requests.json"))["requests"][0]
    request = AgentRequest.from_json(item)
    report = commands._preview_request(
        request, projects, resolver, load_config(), analyzer=None
    )
    assert report["route"] == {
        "project": "bob-cli",
        "via": "sase_project",
        "note": "bob",
    }
    assert report["sase_block"] == {
        "present": False,
        "digest": None,
        "mode": "direct",
        "size": "medium",
        "output_stores": ["beads", "agents", "primary"],
        "requires_cmdsub_gate": False,
    }


def test_preview_derived_plan_reports_block_and_gate(
    use_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    import bob_sase.enforcement as enforcement
    from bob_sase.sase_api import FakeSaseBlockAnalyzer, SaseBlockAnalysisFacts
    from bob_sase.sase_api import SaseBlockMacroFacts as MacroFacts
    from bob_sase.sase_client import SaseProject, SaseRepo
    from bob_sase.visibility import VisibilityResolver

    key = "gh_bobs-org__bob-cli"
    projects = [SaseProject.from_json(project_row(key, "bob-cli"), "p[0]")]
    resolver = VisibilityResolver(
        [
            SaseRepo.from_json(row, f"r[{i}]")
            for i, row in enumerate(_repos("bob-cli", key))
        ]
    )
    use_config(
        {
            "enforcement": {"enabled": True},
            "modes": {"plan": True},
        }
    )
    monkeypatch.setattr(
        enforcement,
        "detect_mode_capabilities",
        lambda **_kwargs: ModeCapabilities(
            enforcement=EnforcementSupport(True, True),
            plan=PlanSupport(True),
        ),
    )
    text = "#plan $(echo hi)\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                macros=(MacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                has_command_substitution=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )
    from bob_sase.config import load_config

    report = commands._preview_request(
        _block_request(text), projects, resolver, load_config(), analyzer=analyzer
    )
    assert report["sase_block"] == {
        "present": True,
        "digest": report["sase_block"]["digest"],
        "mode": "plan",
        "size": "large",
        "output_stores": ["beads", "plans", "agents", "primary"],
        "requires_cmdsub_gate": True,
    }
    assert report["sase_block"]["digest"] is not None
    assert report["visibility"] == "private"
    assert report["modes"]["plan"]["allowed"] is True
    out = io.StringIO()
    commands._print_preview(report, (), out)
    body = out.getvalue()
    assert "sase block · plan · large" in body
    assert "stores beads,plans,agents,primary" in body
    assert "$(...) gate" in body
    assert "$(echo hi)" not in body
    assert key not in body


# --------------------------------------------------------------------------- #
# sase_block preview: the authored recipe's own decision
# --------------------------------------------------------------------------- #

PREVIEW_KEY = "gh_bobs-org__bob-cli"
PLANNING_SWARM = "#research_swarm(plan=true) Check docs\n"
PLANNING_STORES = ["beads", "research", "agents", "plans", "primary"]
READY_ALL = ModeCapabilities(
    enforcement=EnforcementSupport(True, True),
    plan=PlanSupport(True),
    research=ResearchSupport(True, True),
    research_swarm_macro=True,
)


def _store_rows(
    *, public: tuple[str, ...] = (), unknown: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in ("primary", "beads", "plans", "research", "agents"):
        extra: dict[str, Any] = {}
        if name not in unknown:
            extra["visibility"] = "public" if name in public else "private"
        rows.append(
            repo_row(
                "bob-cli",
                PREVIEW_KEY,
                name=name,
                kind="primary" if name == "primary" else "sidecar",
                **extra,
            )
        )
    return rows


def _swarm_analyzer(text: str = PLANNING_SWARM, *, plan: bool = True) -> Any:
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisFacts,
        SaseBlockMacroFacts,
        SaseBlockTaskDispatchFacts,
    )

    stores = tuple(PLANNING_STORES) if plan else ("beads", "research", "agents")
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
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                macros=(macro,),
                plan_requested=plan,
                linker_requested=False,
                output_stores=stores,
            )
        },
    )


def _plan_analyzer(text: str) -> Any:
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisFacts,
        SaseBlockMacroFacts,
    )

    return FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                macros=(SaseBlockMacroFacts(name="#plan", is_planning_marker=True),),
                plan_requested=True,
                output_stores=("beads", "plans", "agents", "primary"),
            )
        },
    )


def _block_preview(
    use_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    analyzer: Any,
    *,
    block: dict[str, Any] | None = None,
    capabilities: ModeCapabilities = READY_ALL,
    public: tuple[str, ...] = (),
    unknown: tuple[str, ...] = (),
    changes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    import bob_sase.config as config_module
    import bob_sase.enforcement as enforcement
    from bob_sase.sase_client import SaseProject, SaseRepo
    from bob_sase.visibility import VisibilityResolver

    projects = [SaseProject.from_json(project_row(PREVIEW_KEY, "bob-cli"), "p[0]")]
    resolver = VisibilityResolver(
        [
            SaseRepo.from_json(row, f"r[{i}]")
            for i, row in enumerate(_store_rows(public=public, unknown=unknown))
        ],
        # Never ask a real `gh`: an undeclared store must stay unknown.
        gh_bin="bob-sase-test-no-gh",
    )
    use_config(
        block
        or {
            "enforcement": {"enabled": True},
            "modes": {"plan": True, "research": True},
        }
    )
    monkeypatch.setattr(
        enforcement, "detect_mode_capabilities", lambda **_kwargs: capabilities
    )
    report: dict[str, Any] = commands._preview_request(
        replace(_block_request(text), **(changes or {})),
        projects,
        resolver,
        config_module.load_config(),
        analyzer=analyzer,
    )
    return report


def _preview_text(report: dict[str, Any]) -> str:
    import io

    out = io.StringIO()
    commands._print_preview(report, (), out)
    return out.getvalue()


@pytest.mark.parametrize(
    ("recipe", "default_model", "model", "line"),
    [
        (
            "swarm",
            "@xlarge",
            {"source": "swarm", "value": None},
            "  models set by the swarm",
        ),
        (
            "own-model",
            "@xlarge",
            {"source": "recipe", "value": None},
            "  recipe controls model",
        ),
        (
            "plan",
            "@xlarge",
            {"source": "default", "value": "@xlarge"},
            "  default model @xlarge",
        ),
        (
            "plan",
            "",
            {"source": "size", "value": "@large"},
            "  model @large (by size)",
        ),
        (
            "modifier",
            "",
            {"source": "size", "value": "@medium"},
            "  model @medium (by size)",
        ),
    ],
)
def test_preview_names_what_picks_the_model(
    use_config,
    monkeypatch: pytest.MonkeyPatch,
    recipe: str,
    default_model: str,
    model: dict[str, Any],
    line: str,
) -> None:
    from bob_sase.sase_api import FakeSaseBlockAnalyzer, SaseBlockAnalysisFacts

    text = PLANNING_SWARM if recipe == "swarm" else "Recipe body\n"
    analyzer = {
        "swarm": _swarm_analyzer(),
        "own-model": FakeSaseBlockAnalyzer(
            default=SaseBlockAnalysisFacts(sets_model=True)
        ),
        "plan": _plan_analyzer(text),
        "modifier": FakeSaseBlockAnalyzer(),
    }[recipe]
    report = _block_preview(
        use_config,
        monkeypatch,
        text,
        analyzer,
        block={
            "dispatch": {"default_model": default_model},
            "enforcement": {"enabled": True},
            "modes": {"plan": True, "research": True},
        },
    )
    assert report["model"] == model
    assert line in _preview_text(report).splitlines()


def test_preview_names_the_default_model_of_a_plain_agent_task(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    use_config,
) -> None:
    fake_bob.modern()
    _sase_world(
        fake_sase,
        projects=[project_row(PREVIEW_KEY, "bob-cli")],
        repos=_repos("bob-cli", PREVIEW_KEY),
    )
    use_config({"dispatch": {"default_model": "@xlarge"}})
    code = main(["preview", "--task", "bob.md#^gkeep-images"], prog="sase bob")
    assert code == 0
    assert "  default model @xlarge" in capsys.readouterr().out.splitlines()


def test_preview_planning_swarm_uses_derived_size_and_stores(
    use_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _block_preview(use_config, monkeypatch, PLANNING_SWARM, _swarm_analyzer())
    block = report["sase_block"]
    assert block["mode"] == "research"
    assert block["size"] == "large"
    assert block["output_stores"] == PLANNING_STORES
    research = report["modes"]["research"]
    assert research["allowed"] is True
    assert research["size"] == "large"
    assert research["visibility"] == "private"
    # Rows other than the block's own decision keep their legacy sizes.
    assert report["modes"]["direct"]["size"] == "medium"
    assert report["modes"]["plan"]["size"] == "large"
    body = _preview_text(report)
    assert "sase block · research · large" in body
    assert "stores beads,research,agents,plans,primary" in body
    assert "· ✓ allowed" in body
    assert "Check docs" not in body
    assert PREVIEW_KEY not in body


def test_preview_planning_swarm_refuses_when_plan_mode_is_disabled(
    use_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _block_preview(
        use_config,
        monkeypatch,
        PLANNING_SWARM,
        _swarm_analyzer(),
        block={
            "enforcement": {"enabled": True},
            "modes": {"plan": False, "research": True},
        },
    )
    block = report["sase_block"]
    assert block["mode"] == "research"
    assert block["size"] == "large"
    assert block["output_stores"] == PLANNING_STORES
    research = report["modes"]["research"]
    assert research["allowed"] is False
    assert research["refusal"]["code"] == "mode_disabled"
    assert research["size"] == "large"
    body = _preview_text(report)
    block_line = next(line for line in body.splitlines() if "sase block" in line)
    assert block_line.startswith("  sase block · research · large")
    assert block_line.endswith(
        "· ✗ refused · plan recipes are disabled in bob_sase.modes.plan"
    )


def test_preview_non_planning_swarm_ignores_disabled_plan_mode(
    use_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _block_preview(
        use_config,
        monkeypatch,
        PLANNING_SWARM,
        _swarm_analyzer(plan=False),
        block={
            "enforcement": {"enabled": True},
            "modes": {"plan": False, "research": True},
        },
    )
    assert report["sase_block"]["size"] == "medium"
    assert report["sase_block"]["output_stores"] == ["beads", "research", "agents"]
    assert report["modes"]["research"]["allowed"] is True
    assert report["modes"]["research"]["size"] == "medium"


def test_preview_disabled_plan_block_never_reads_as_plain_agent(
    use_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "#plan Draft it\n"
    report = _block_preview(
        use_config,
        monkeypatch,
        text,
        _plan_analyzer(text),
        block={"modes": {"plan": False}},
    )
    block = report["sase_block"]
    assert block["present"] is True
    assert block["mode"] == "plan"
    assert block["size"] == "large"
    plan = report["modes"]["plan"]
    assert plan["allowed"] is False
    assert plan["refusal"]["code"] == "mode_disabled"
    body = _preview_text(report)
    block_line = next(line for line in body.splitlines() if "sase block" in line)
    assert "✗ refused" in block_line
    assert "Draft it" not in body


def test_preview_planning_swarm_without_delegated_close_refuses(
    use_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _block_preview(
        use_config,
        monkeypatch,
        PLANNING_SWARM,
        _swarm_analyzer(),
        capabilities=ModeCapabilities(
            enforcement=EnforcementSupport(True, True),
            plan=PlanSupport(False),
            research=ResearchSupport(True, True),
            research_swarm_macro=True,
        ),
    )
    research = report["modes"]["research"]
    assert research["allowed"] is False
    assert research["refusal"]["code"] == "delegated_close_unavailable"
    assert report["sase_block"]["mode"] == "research"


@pytest.mark.parametrize(
    ("public", "unknown", "code"),
    [
        (("plans",), (), "public_store"),
        (("primary",), (), "public_store"),
        ((), ("plans",), "store_unknown"),
        ((), ("primary",), "store_unknown"),
    ],
)
def test_preview_planning_swarm_checks_every_derived_store(
    use_config,
    monkeypatch: pytest.MonkeyPatch,
    public: tuple[str, ...],
    unknown: tuple[str, ...],
    code: str,
) -> None:
    planning = _block_preview(
        use_config,
        monkeypatch,
        PLANNING_SWARM,
        _swarm_analyzer(),
        public=public,
        unknown=unknown,
    )
    research = planning["modes"]["research"]
    assert research["allowed"] is False
    assert research["refusal"]["code"] == code
    assert planning["visibility"] == ("public" if public else "unknown")
    assert PREVIEW_KEY not in _preview_text(planning)
    # Without planning, the swarm never writes plans or primary.
    plain = _block_preview(
        use_config,
        monkeypatch,
        PLANNING_SWARM,
        _swarm_analyzer(plan=False),
        public=public,
        unknown=unknown,
    )
    assert plain["modes"]["research"]["allowed"] is True
    assert plain["visibility"] == "private"


def test_preview_block_refused_before_derivation_marks_every_row(
    use_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bob_sase.sase_api import (
        FakeSaseBlockAnalyzer,
        SaseBlockAnalysisDiagnostic,
        SaseBlockAnalysisFacts,
    )

    text = "#research_swarm\n#research_swarm\n"
    analyzer = FakeSaseBlockAnalyzer(
        discovery={text: SaseBlockAnalysisFacts()},
        results={
            text: SaseBlockAnalysisFacts(
                diagnostics=(
                    SaseBlockAnalysisDiagnostic(
                        code="unknown_macro", severity="error", line=0, message="x"
                    ),
                )
            )
        },
    )
    report = _block_preview(use_config, monkeypatch, text, analyzer)
    assert report["sase_block"]["mode"] is None
    assert "model" not in report  # nothing was derived, so nothing is predicted
    assert all(not row["allowed"] for row in report["modes"].values())
    body = _preview_text(report)
    block_line = next(line for line in body.splitlines() if "sase block" in line)
    assert block_line.startswith("  sase block · ✗ refused · unknown_macro")
    assert "None" not in block_line


# --------------------------------------------------------------------------- #
# arming: may a desktop that does not own dispatch add #agent?
# --------------------------------------------------------------------------- #

MACHINES = ("athena", "apollo")
MODES = ("direct", "plan", "research")


def _seen_from(
    host: str, *, name: str | None = "athena", known: bool = True
) -> dict[str, Any]:
    """The machine facts Bob reports on ``host`` for a task that names ``name``."""
    from bob_sase.models import MachineOwnership

    owner = name if known and name else "athena"
    return {
        "machine": MachineOwnership(
            name=name or "athena",
            source="block" if name else "default",
            known=known,
            owner=owner,
            owned=owner == host,
        ),
        "configured_machines": MACHINES,
    }


def _refusals(report: dict[str, Any], *path: str) -> dict[str, Any]:
    """Each mode's refusal code, under ``arming`` when asked."""
    codes = {}
    for mode, row in report["modes"].items():
        for key in path:
            row = row[key]
        assert row["allowed"] is (row["refusal"] is None)
        codes[mode] = row["refusal"] and row["refusal"]["code"]
    return codes


def test_arming_matches_the_mode_row_on_the_owner(
    use_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    for changes in ({}, {"lane": "blocked", "blocked_reason": "date"}):
        report = _block_preview(
            use_config,
            monkeypatch,
            PLANNING_SWARM,
            _swarm_analyzer(),
            changes=_seen_from("athena") | changes,
            public=("plans",),
        )
        for row in report["modes"].values():
            assert row["arming"] == {key: row[key] for key in ("allowed", "refusal")}
    assert _refusals(report) == dict.fromkeys(MODES, "blocked")


@pytest.mark.parametrize("name", ["athena", None])
def test_arming_is_open_on_a_desktop_that_does_not_own_the_task(
    use_config, monkeypatch: pytest.MonkeyPatch, name: str | None
) -> None:
    def preview(host: str) -> dict[str, Any]:
        return _block_preview(
            use_config,
            monkeypatch,
            PLANNING_SWARM,
            _swarm_analyzer(),
            changes=_seen_from(host, name=name),
        )

    desktop, owner = preview("apollo"), preview("athena")
    assert _refusals(desktop) == dict.fromkeys(MODES, "wrong_machine")
    assert _refusals(desktop, "arming") == dict.fromkeys(MODES, None)
    assert _refusals(owner) == _refusals(desktop, "arming")
    # The rest of the row, and the text, still speak for this host.
    assert desktop["machine"]["owned"] is False
    assert "✗ refused · belongs to athena" in _preview_text(desktop)
    assert "arming" not in _preview_text(desktop)


@pytest.mark.parametrize(
    ("changes", "options", "codes"),
    [
        (
            {"lane": "blocked", "blocked_reason": "date"},
            {},
            dict.fromkeys(MODES, "blocked"),
        ),
        (
            {},
            {"config": {"private_sources": ["bob"]}, "public": ("plans",)},
            # Only the stores this recipe or mode writes count.
            {"direct": None, "plan": "private_source", "research": "private_source"},
        ),
        (
            {},
            {"public": ("primary",)},
            dict.fromkeys(MODES, "public_store"),
        ),
        ({}, {"unknown": ("beads",)}, dict.fromkeys(MODES, "store_unknown")),
        (
            {},
            {"config": {"modes": {"plan": True, "research": False}}},
            {"direct": None, "plan": None, "research": "mode_disabled"},
        ),
    ],
    ids=["blocked", "private-source", "public-store", "unknown-store", "mode-off"],
)
def test_arming_names_the_refusal_that_wrong_machine_hid(
    use_config,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, Any],
    options: dict[str, Any],
    codes: dict[str, str | None],
) -> None:
    options = dict(options)
    block = {
        "enforcement": {"enabled": True},
        "modes": {"plan": True, "research": True},
    } | options.pop("config", {})
    report = _block_preview(
        use_config,
        monkeypatch,
        PLANNING_SWARM,
        _swarm_analyzer(),
        block=block,
        changes=_seen_from("apollo") | changes,
        **options,
    )
    assert _refusals(report) == dict.fromkeys(MODES, "wrong_machine")
    assert _refusals(report, "arming") == codes


@pytest.mark.parametrize(
    ("host", "changes", "code"),
    [
        # Bob gives an unknown name to the default machine, which refuses it.
        ("athena", {"name": "mars", "known": False}, "unknown_sase_machine"),
        ("apollo", {"name": "mars", "known": False}, "wrong_machine"),
    ],
)
def test_arming_never_opens_for_an_unknown_machine(
    use_config,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    changes: dict[str, Any],
    code: str,
) -> None:
    report = _block_preview(
        use_config,
        monkeypatch,
        PLANNING_SWARM,
        _swarm_analyzer(),
        changes=_seen_from(host, **changes),
    )
    assert report["machine"]["known"] is False
    assert _refusals(report) == dict.fromkeys(MODES, code)
    assert _refusals(report, "arming") == dict.fromkeys(MODES, code)


@pytest.mark.parametrize("host", ["athena", "apollo"])
def test_a_machine_to_pick_is_said_in_words_and_may_be_armed(
    use_config, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    from bob_sase.models import MachineOwnership

    auto = MachineOwnership("auto", "block", False, "athena", host == "athena", True)
    report = _block_preview(
        use_config,
        monkeypatch,
        PLANNING_SWARM,
        _swarm_analyzer(),
        changes={"machine": auto, "configured_machines": MACHINES},
    )
    assert _refusals(report, "arming") == dict.fromkeys(MODES, None)
    assert report["machine"]["auto"] is True
    text = _preview_text(report)
    assert "  Bob will pick a machine\n" in text and "machine auto" not in text


@pytest.mark.parametrize("configured", [(), ("athena",)])
def test_arming_needs_an_owner_bob_has_configured(
    use_config, monkeypatch: pytest.MonkeyPatch, configured: tuple[str, ...]
) -> None:
    report = _block_preview(
        use_config,
        monkeypatch,
        PLANNING_SWARM,
        _swarm_analyzer(),
        changes=_seen_from("athena", name="apollo")
        | {"configured_machines": configured},
    )
    assert _refusals(report, "arming") == dict.fromkeys(MODES, "wrong_machine")


def test_arming_json_hides_task_text_and_project_keys(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    _sase_world(
        fake_sase,
        projects=[
            project_row(PREVIEW_KEY, "bob-cli"),
            project_row("gh_bobs-org__other", "bob-cli"),
        ],
        repos=_repos("bob-cli", PREVIEW_KEY),
    )
    reply = v3_envelope(
        fixture_json("agents_requests_task_migrated.json"),
        {"current_host": "apollo", "default": "athena", "configured": list(MACHINES)},
    )
    reply["request"] |= {"lane": "blocked", "blocked_reason": "date"}
    reply["request"]["machine"] |= {"owner": "athena", "known": True, "owned": False}
    fake_bob.respond(["agents", "requests", "--task"], json_data=reply)
    argv = ["preview", "--task", "bob.md#^gkeep-images", "-f", "json"]
    assert main(argv, prog="sase bob") == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["schema_version"] == 1
    assert _refusals(report) == dict.fromkeys(MODES, "wrong_machine")
    assert _refusals(report, "arming") == dict.fromkeys(MODES, "blocked")
    assert reply["request"]["snapshot"]["title"] not in output
    assert "gh_bobs-org" not in output


@pytest.mark.parametrize(
    "stage,reason",
    [
        ("missing", None),
        ("unreadable", None),
        ("reserved", None),
        ("held", "destination changed"),
        ("unknown", "dispatch paused"),
        ("revoked", "handed to triage"),
        ("no_bead", "no bead was recorded"),
    ],
)
def test_preview_keeps_eligibility_separate_from_preclaim_holds(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    stage: str,
    reason: str | None,
) -> None:
    from bob_sase.ledger import LedgerState as S
    from bob_sase.ledger import ledger_path, open_ledger
    from fakes.reservation import reserve

    fake_bob.modern()
    key = "gh_bobs-org__bob-cli"
    _sase_world(
        fake_sase, projects=[project_row(key, "bob-cli")], repos=_repos("bob-cli", key)
    )
    anchor = "bob.md#^gkeep-images"
    path = ledger_path()
    if stage == "unreadable":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"unreadable")
    elif stage != "missing":
        with open_ledger() as ledger:
            req = reserve(ledger, anchor)
            if stage != "reserved":
                if stage != "no_bead":
                    req = ledger.transition(
                        req.request_id,
                        expect=S.RESERVED,
                        to=S.DRAFTED,
                        bead_id="bob-cli-9",
                    )
                ledger.transition(
                    req.request_id,
                    expect=req.state,
                    to=S.HELD,
                    reason="SECRET private text"
                    if stage == "unknown"
                    else "destination changed",
                )
                if stage in ("revoked", "no_bead"):
                    ledger.transition(
                        req.request_id,
                        expect=S.HELD,
                        to=S.REVOKED,
                        reason="handed to triage",
                    )
                    if stage == "revoked":
                        ledger.annotate(
                            req.request_id, expect=S.REVOKED, bead_settled="ready"
                        )
    argv = ["preview", "--task", anchor]
    assert main(argv, prog="sase bob") == 0
    text = capsys.readouterr().out
    assert main([*argv, "-f", "json"], prog="sase bob") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["modes"]["direct"]["allowed"]
    assert "SECRET" not in text + json.dumps(data)
    if reason:
        state = "revoked" if stage in ("revoked", "no_bead") else "held"
        assert data["request"] == {"state": state, "reason": reason}
        label = "held" if state == "held" else "request revoked"
        assert f"  {label} · {reason}\n" in text
    elif stage == "reserved":
        assert data["request"] == {"state": "reserved", "reason": None}
    else:
        assert data["request"] is None and "  request " not in text
    if stage == "missing":
        assert not path.exists()


@pytest.mark.parametrize("moved", [True, False])
def test_preview_shows_no_request_of_an_archived_task_with_this_id(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    moved: bool,
) -> None:
    from bob_sase.bob_client import BobClient
    from bob_sase.ledger import LedgerState as S
    from bob_sase.ledger import open_ledger
    from fakes.fake_vault import FakeVault, tagged
    from fakes.reservation import reserve

    fake_bob.modern()
    key = "gh_bobs-org__bob-cli"
    _sase_world(
        fake_sase, projects=[project_row(key, "bob-cli")], repos=_repos("bob-cli", key)
    )
    with open_ledger() as ledger:
        run = reserve(ledger, "bob.md#^gkeep-images")
        ledger.transition(
            run.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id="bob-cli-1"
        )
    vault = FakeVault()
    links = ["agents/2026/bob-cli-1"]
    vault.add("bob.md", tagged("New", block_id="gkeep-images"))
    vault.add("garden.md", tagged("Old", block_id="gkeep-images", links=links))
    if moved:
        vault.claimed_elsewhere("bob-cli-1", "private")
        vault.claims["bob-cli-1"] |= {
            "request": run.request_id,
            "task": "garden.md#^gkeep-images",
        }
    for verb in ("show_agent", "request_for_task"):
        monkeypatch.setattr(
            BobClient, verb, lambda self, at, verb=verb: getattr(vault, verb)(at)
        )
    argv = ["preview", "--task", "bob.md#^gkeep-images", "-f", "json"]
    assert main(argv, prog="sase bob") == 0
    request = json.loads(capsys.readouterr().out)["request"]
    assert request == (None if moved else {"state": "drafted", "reason": None})
