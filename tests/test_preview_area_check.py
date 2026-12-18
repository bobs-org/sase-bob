"""The read-only destination preview and private life-area sentinel check."""

from __future__ import annotations

import json
from typing import Any

import pytest

from bob_sase.cli import main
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
