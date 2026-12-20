"""The read-only destination preview and private life-area sentinel check."""

from __future__ import annotations

import json
import logging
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
from fakes.fake_bob import FakeBob, FakeCli, fixture_json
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
    item = fixture_json("agents_requests.json")["requests"][0]
    return {"schema_version": 1, "request": item}


def test_preview_shows_all_modes_without_task_text_or_project_keys(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    use_config,
) -> None:
    fake_bob.modern()
    key = "gh_bobs-org__bob-cli"
    _sase_world(
        fake_sase,
        projects=[project_row(key, "bob-cli")],
        repos=_repos("bob-cli", key),
    )
    use_config(
        {
            "dispatch_ok": ["bob-cli"],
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
            "dispatch_ok": ["bob-cli"],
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

    data = copy.deepcopy(fixture_json("agents_requests.json")["requests"][0])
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
    use_config({"dispatch_ok": ["bob-cli"]})
    from bob_sase.config import load_config

    item = fixture_json("agents_requests.json")["requests"][0]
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
            "dispatch_ok": ["bob-cli"],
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
    commands._print_preview(report, out)
    body = out.getvalue()
    assert "sase block · plan · large" in body
    assert "stores beads,plans,agents,primary" in body
    assert "$(...) gate" in body
    assert "$(echo hi)" not in body
    assert key not in body
