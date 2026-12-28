"""A Bob task from a bead, through the CLI and recorded Bob subprocess replies."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from bob_sase import add, enforcement, sase_api
from bob_sase.cli import main
from bob_sase.sase_api import BeadRecord, NamedBead, WorksOn
from fakes.fake_bob import FakeBob, FakeCli, fixture_json, v3_envelope
from fakes.fake_vault import present_block
from fakes.sase_data import PROJECTS, repo_row
from tests.test_for_bead import MODES, READY, SASE

TITLE = "Fix the monitor flakes"
BEAD = BeadRecord("sase-lk", "open", "flake", "", title=TITLE, size="medium")
RUN = BeadRecord(
    "sase-26a", "in_progress", "bob", "", works_on=WorksOn(BEAD.id, "when_done")
)
BLOCK = "sase-102030405060"
LOCATOR = f"lab.md#^{BLOCK}"
LIST = ["agents", "requests", "--sase-blocks"]
PREVIEW = ["capture", "--no-clip", "--dry-run"]
WRITE = ["capture", "--no-clip", "-f", "json"]


def _target(name: str = "lab", **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "kind": "project",
        "route": name,
        "relative_path": f"{name}.md",
        "is_inbox": False,
        "project_name_aliases": [],
        **extra,
    }


def _targets(bob: FakeBob, *targets: dict[str, Any]) -> None:
    bob.respond(["capture-targets"], json_data={"ok": True, "targets": targets})


def _parsed(title: str, **extra: Any) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ok": True,
        "mode": "task",
        "body": title,
        "input": title,
        "spans": [],
        "diagnostics": [],
        "needs": [],
        **extra,
    }


def _capture(agent: bool = False, title: str = TITLE, **extra: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "dry_run": True,
        "kind": "task",
        "relative_target": "lab.md",
        "route": "lab",
        "block_id": BLOCK,
        "text": title + (" #agent" if agent else ""),
        "agent_handoff": {"needs": [], "day_links": [{}] if agent else []},
        **extra,
    }


def _prepare(bob: FakeBob, *, title: str = TITLE, agent: bool = False) -> None:
    bob.respond(["capture-parse"], json_data=_parsed(title))
    bob.respond(PREVIEW, json_data=_capture(agent, title))
    bob.respond(WRITE, json_data=_capture(agent, title, dry_run=False))


def _request(block: str, mode: str | None = None) -> dict[str, Any]:
    row = fixture_json("agents_requests_task_v2.json")["request"]
    return dict(row, mode=mode, locator=LOCATOR, sase_block=present_block(block))


def _store(
    monkeypatch: pytest.MonkeyPatch,
    record: BeadRecord = BEAD,
    *blockers: BeadRecord,
) -> None:
    def named(self: object, project: str, bead: str) -> NamedBead:
        assert (project, bead) == (SASE, BEAD.id)
        return NamedBead(record, blockers)

    monkeypatch.setattr(sase_api.LocalBeads, "named_bead", named)


def _repos(sase: FakeCli, visibility: str = "private") -> None:
    rows = [
        repo_row(
            "sase",
            SASE,
            name=name,
            kind="primary" if name == "primary" else "sidecar",
            visibility=visibility,
        )
        for name in ("beads", "agents", "primary", "plans", "research")
    ]
    sase.respond(["repo", "list"], json_data={"repos": rows})


@pytest.fixture
def bob(
    fake_bob: FakeBob, fake_sase: FakeCli, monkeypatch: pytest.MonkeyPatch, use_config
) -> FakeBob:
    """Real block analysis, fake task and project stores, no live vault."""
    monkeypatch.delenv("SASE_AGENT_NAME", raising=False)
    monkeypatch.delenv("SASE_ARTIFACTS_DIR", raising=False)
    monkeypatch.setattr(add.secrets, "token_hex", lambda n: "102030405060")
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda _: frozenset([SASE]))
    monkeypatch.setattr(sase_api, "bead_attach_available", lambda: True)
    monkeypatch.setattr(enforcement, "detect_mode_capabilities", lambda **kw: READY)
    _store(monkeypatch)
    use_config(MODES)
    fake_sase.respond(["project", "list"], json_data=PROJECTS)
    _repos(fake_sase)
    fake_bob.respond(LIST, json_data=v3_envelope({"requests": []}))
    _targets(fake_bob, _target(sase_project="sase"))
    _prepare(fake_bob)
    return fake_bob


def _json(capsys, *args: str, code: int = 0) -> dict[str, Any]:
    status = main(["add", BEAD.id, *args, "-f", "json"])
    result = capsys.readouterr()
    assert status == code, result
    assert not result.err
    data = json.loads(result.out)
    assert data["ok"] is (status == 0)
    assert data["command"] == "add" and data["schema_version"] == 1
    return data


def test_add_twice_leaves_one_open_task(bob: FakeBob, capsys) -> None:
    result = _json(capsys)
    assert (result["action"], result["locator"]) == ("created", LOCATOR)
    draft = f"{TITLE} @lab^{BLOCK}\n```sase\n#for:sase-lk\n```"
    assert [call["draft"] for call in bob.calls() if "draft" in call] == [
        TITLE,
        draft,
        draft,
    ]
    assert bob.argvs()[-2:] == [[*PREVIEW, "-f", "json"], WRITE]
    bob.respond(LIST, json_data=v3_envelope({"requests": [_request("#for:sase-lk")]}))
    # Options are creation options only. In particular, no second call arms a draft.
    again = _json(capsys, "Ignore %s", "--agent", "--note", "elsewhere")
    assert (again["action"], again["locator"]) == ("existing", LOCATOR)
    assert bob.argvs()[-1] == [*LIST, "-f", "json"]
    assert bob.argvs().count(WRITE) == 1


@pytest.mark.parametrize("mode", [None, "agent"])
def test_existing_in_review_wins_even_after_delivery(
    bob: FakeBob, monkeypatch: pytest.MonkeyPatch, mode: str | None, capsys
) -> None:
    _store(monkeypatch, replace(BEAD, status="closed"))
    row = _request("#for(sase-lk, keep=true)\n#plan", mode)
    row["agent_links"] = ["agents/2026/sase-26a.md"]
    bob.respond(LIST, json_data=v3_envelope({"requests": [row]}))
    assert main(["add", BEAD.id]) == 0
    assert LOCATOR in capsys.readouterr().out
    assert bob.argvs() == [[*LIST, "-f", "json"]]


def test_run_on_bead_names_the_moved_task_before_scan(
    bob: FakeBob, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _store(monkeypatch, BEAD, RUN)
    shown = fixture_json("agents_show.json")
    shown["agent_note"].update(bead=RUN.id, task="[[moved#^task]]")
    bob.respond(["agents", "show"], json_data=shown)
    assert _json(capsys)["locator"] == "[[moved#^task]]"
    assert len(bob.argvs()) == 1 and RUN.id in bob.argvs()[0]


def test_attached_before_binding_finds_the_still_tagged_task(
    bob: FakeBob, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _store(monkeypatch, BEAD, RUN)
    bob.respond(["agents", "show"], fixture="error_note_missing.json", exit=1)
    bob.respond(
        LIST, json_data=v3_envelope({"requests": [_request("#for:sase-lk", "agent")]})
    )
    assert _json(capsys)["locator"] == LOCATOR
    assert len(bob.argvs()) == 2


@pytest.mark.parametrize("size", ["large", "xlarge"])
def test_sized_plan_tag_and_keep(
    bob: FakeBob, monkeypatch: pytest.MonkeyPatch, size: str, capsys
) -> None:
    title = "Split foo.py"
    _store(monkeypatch, replace(BEAD, size=size, status="snoozed"))
    _prepare(bob, title=title, agent=True)
    result = _json(capsys, title, "-a", "--keep", "-d")
    assert result["action"] == "would_create"
    assert result["preview"] == f"{title} #agent\n#for(sase-lk, keep=true)\n#plan"
    assert bob.calls()[-1]["draft"] == (
        f"{title} @lab^{BLOCK} %o:agent\n```sase\n#for(sase-lk, keep=true)\n#plan\n```"
    )
    assert WRITE not in bob.argvs()


def test_recipe_replaces_the_size_default_and_preserves_multiline_text(
    bob: FakeBob, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _store(monkeypatch, replace(BEAD, size="large"))
    recipe = "Use the example.\n```text\n%o:agent\n```"
    assert main(["add", BEAD.id, "--recipe", recipe, "--dry-run"]) == 0
    assert recipe in capsys.readouterr().out
    draft = bob.calls()[-1]["draft"]
    assert draft.endswith(f"````sase\n#for:sase-lk\n{recipe}\n````")
    assert "#plan" not in draft
    assert WRITE not in bob.argvs()


@pytest.mark.parametrize("flag", [[], ["--agent"], ["--dry-run"]])
def test_agent_is_refused_before_any_lookup(
    bob: FakeBob, fake_sase: FakeCli, monkeypatch: pytest.MonkeyPatch, flag, capsys
) -> None:
    monkeypatch.setenv("SASE_AGENT_NAME", "worker")
    assert main(["add", BEAD.id, *flag]) == 2
    err = capsys.readouterr().err
    assert "Agents cannot" in err and len(err.splitlines()) == 1
    assert not bob.calls() and not fake_sase.calls()


def test_refuses_bad_id_before_any_lookup(bob: FakeBob, fake_sase: FakeCli) -> None:
    assert main(["add", "lk"]) == 2
    assert not bob.calls() and not fake_sase.calls()


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (replace(BEAD, issue_type="phase"), "for_not_a_task"),
        (replace(BEAD, task_type="flag"), "for_not_a_task"),
        (replace(BEAD, task_type="bob"), "for_bob_bead"),
        (replace(BEAD, status="in_progress"), "for_in_progress"),
        (replace(BEAD, status="closed"), "for_closed"),
    ],
)
def test_live_bead_refusals(
    bob: FakeBob, monkeypatch: pytest.MonkeyPatch, record, reason, capsys
) -> None:
    _store(monkeypatch, record)
    assert _json(capsys, code=2)["error"]["code"] == reason
    assert bob.argvs() == [[*LIST, "-f", "json"]]


def test_uses_the_block_analyzer_for_duplicates_and_new_recipes(
    bob: FakeBob, capsys
) -> None:
    rows = [_request(text) for text in ("#for:sase-lkk", "`#for:sase-lk`")]
    bob.respond(LIST, json_data=v3_envelope({"requests": rows}))
    assert (
        _json(capsys, "-r", "#for:sase-other", code=2)["error"]["code"]
        == "for_unreadable"
    )
    assert not any(argv[0] == "capture" for argv in bob.argvs())


def test_incomplete_task_search_never_captures(bob: FakeBob, capsys) -> None:
    bob.respond(
        LIST, json_data=v3_envelope({"requests": [], "warnings": ["missing note"]})
    )
    assert "every open task" in _json(capsys, code=1)["error"]["message"]
    assert len(bob.calls()) == 1


def test_attachment_probe_and_private_ancestor_prevent_capture(
    bob: FakeBob,
    fake_sase: FakeCli,
    monkeypatch: pytest.MonkeyPatch,
    use_config,
    capsys,
) -> None:
    monkeypatch.setattr(sase_api, "bead_attach_available", lambda: False)
    assert _json(capsys, code=2)["error"]["code"] == "for_cannot_attach"
    monkeypatch.setattr(sase_api, "bead_attach_available", lambda: True)
    _repos(fake_sase, "public")
    use_config({"private_sources": ["private"], "allow_public": True})
    _targets(bob, _target(parent="dev"), _target("dev", parent="private"))
    assert _json(capsys, "-n", "lab.md", code=2)["error"]["code"] == "private_source"
    assert not any(argv[0] == "capture" for argv in bob.argvs())


def test_note_must_be_unique_or_explicit(bob: FakeBob, capsys) -> None:
    _targets(
        bob,
        _target(project_name_aliases=["SASE"]),
        _target("sase"),
        _target("inbox", is_inbox=True, sase_project="sase"),
    )
    error = _json(capsys, code=2)["error"]
    assert "lab, sase" in error["message"] and "--note" in error["hint"]
    assert not any(argv[0] == "capture" for argv in bob.argvs())
    assert _json(capsys, "--note", "lab")["locator"] == LOCATOR


@pytest.mark.parametrize(
    "extra", [{"project_name_aliases": ["SASE"]}, {"sase_project": SASE}]
)
def test_one_matching_area_is_enough(bob: FakeBob, extra, capsys) -> None:
    _targets(bob, _target(kind="area", **extra))
    assert _json(capsys)["action"] == "created"


@pytest.mark.parametrize("args", [[], ["-n", "inbox"], ["-n", "absent"]])
def test_no_match_or_inbox_never_guesses(bob: FakeBob, args, capsys) -> None:
    _targets(
        bob,
        _target("inbox", kind="area", is_inbox=True, sase_project="sase"),
        _target("sase", kind="notebook"),
        _target(),
    )
    error = _json(capsys, *args, code=2)["error"]
    assert "no note matches" in error["message"] and "--note" in error["hint"]
    assert not any(argv[0] == "capture" for argv in bob.argvs())


@pytest.mark.parametrize(
    ("title", "fields", "part"),
    [
        ("Fix 💥 %s2", {"body": "Fix 💥", "spans": [{"start": 9, "end": 12}]}, "%s2"),
        (
            "Fix %o:agent",
            {"spans": [{"start": 4, "end": 7}, {"start": 7, "end": 12}]},
            "%o:agent",
        ),
        ("Fix #agent now", {}, "#agent"),
        ("Fix @home", {"diagnostics": [{"range": [4, 9]}]}, "@home"),
        ("x", {"mode": "pomodoro_close"}, "x"),
        ("", {}, "single-line"),
        ("A\n\nB", {}, "single-line"),
    ],
)
def test_capture_syntax_never_changes_the_title(
    bob: FakeBob, title: str, fields, part: str, capsys
) -> None:
    bob.respond(["capture-parse"], json_data=_parsed(title, **fields))
    error = _json(capsys, title, code=2)["error"]
    assert error["code"] == "invalid_title" and part in error["message"]
    assert not any(argv[0] == "capture" for argv in bob.argvs())


@pytest.mark.parametrize(
    "change",
    [
        {"captures": [{}]},
        {"kind": "task_tag"},
        {"relative_target": "elsewhere.md"},
        {"block_id": None},
        {"text": "different"},
        {"agent_handoff": {"needs": ["block_id"]}},
        {"agent_handoff": {"needs": [], "day_links": [{}]}},
    ],
)
def test_a_dirty_preview_stops_before_the_real_write(
    bob: FakeBob, change, capsys
) -> None:
    bob.respond(PREVIEW, json_data=_capture(**change))
    assert "preview" in _json(capsys, code=1)["error"]["message"]
    assert WRITE not in bob.argvs()


def test_no_commit_when_bob_needs_confirmation(bob: FakeBob, capsys) -> None:
    bob.respond(
        PREVIEW, json_data=_capture(True, agent_todo={"digest": "0123456789ab"})
    )
    assert _json(capsys, "-a", code=2)["error"]["code"] == "agent_todo"
    assert WRITE not in bob.argvs()


def test_capture_error_is_reported_without_retry(bob: FakeBob, capsys) -> None:
    bob.respond(WRITE, json_data={"ok": False, "error": "note changed"}, exit=1)
    assert "note changed" in _json(capsys, code=1)["error"]["message"]
    assert bob.argvs().count(WRITE) == 1


def test_overlapping_jobs_share_lookup_and_capture(
    bob: FakeBob, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both jobs reach the lock. The next scan must see the first job's write."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from bob_sase.config import load_config

    barrier = Barrier(2, timeout=10)
    lock = add.fcntl.flock
    capture = add.BobClient.capture

    def together(stream, operation):
        barrier.wait()
        lock(stream, operation)

    def publish(client, draft, *, dry_run):
        result = capture(client, draft, dry_run=dry_run)
        if not dry_run:
            bob.respond(
                LIST, json_data=v3_envelope({"requests": [_request("#for:sase-lk")]})
            )
        return result

    def run():
        return add.add_task(
            BEAD.id,
            None,
            agent=False,
            dry_run=False,
            keep=False,
            note=None,
            recipe=None,
            config=load_config(),
        )

    monkeypatch.setattr(add.fcntl, "flock", together)
    monkeypatch.setattr(add.BobClient, "capture", publish)
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(run) for _ in range(2)]
        results = [future.result() for future in calls]
    assert {result.action for result in results} == {"created", "existing"}
    assert {result.locator for result in results} == {LOCATOR}
    assert bob.argvs().count(WRITE) == 1
