"""``sase bob bind`` and ``sase bob refresh`` against fake ``bob`` and ``sase``."""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bob_sase.bridge import GONE_HINT, find_agent, match_note
from bob_sase.cli import main
from bob_sase.models import AgentNote
from bob_sase.sase_client import SaseAgent
from fakes.fake_bob import FakeBob, FakeCli, fixture_json
from fakes.sase_data import agent_row, write_done

pytestmark = pytest.mark.usefixtures("use_config")

RUN = "20261214183300"
RETURN = (
    "Fixed it.\n\n```bob-return\noutcome: done\nsummary: Pictures copy into img/\n"
    "verify: Run bob gkeep pull\nevidence:\n  - abc1234\n```\n"
)
WRITE_VERBS = (["agents", "bind"], ["agents", "update"])


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("HOSTNAME", "athena")
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv), prog="sase bob")
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    code, out, _ = _run(capsys, *argv, "-f", "json")
    return code, json.loads(out)


def _option(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def _updates(fake: FakeBob) -> list[list[str]]:
    return [argv for argv in fake.argvs() if argv[:2] == ["agents", "update"]]


def _update_answer(state: str, *, stem: str = "bob-cli-k3", run: str = RUN) -> Any:
    data = copy.deepcopy(fixture_json("agents_update.json"))
    data["state"] = state
    data["agent_note"].update({"state": state, "stem": stem, "agent": stem, "run": run})
    return data


# --------------------------------------------------------------------------- #
# bind
# --------------------------------------------------------------------------- #


def test_bind_a_running_agent(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    fake_sase.respond(
        ["agent", "list"], json_data=[agent_row("bob-cli-k3", tmp_path / RUN)]
    )
    code, out, _ = _run(capsys, "bind", "bob:gkeep-images", "bob-cli-k3")
    assert code == 0
    assert fake_bob.argvs() == [
        [
            "agents",
            "bind",
            "--task",
            "bob:gkeep-images",
            "--agent",
            "bob-cli-k3",
            "--run",
            RUN,
            "--model",
            "opus",
            "--project",
            "bob-cli",
            "-f",
            "json",
        ]
    ]
    assert fake_sase.argvs() == [["agent", "list", "-j", "-a"]]
    assert out.splitlines()[0] == (
        f"Bound bob-cli-k3 (run {RUN}) to bob.md#^gkeep-images"
    )
    assert "note   agents/2026/bob-cli-k3.md" in out
    assert "lane   ready -> in_progress" in out
    assert "run `sase bob refresh` after it finishes" in out


def test_bind_a_finished_agent_records_its_return(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    write_done(tmp_path / RUN, response=RETURN, commits=3)
    fake_sase.respond(
        ["agent", "list"],
        json_data=[agent_row("bob-cli-k3", tmp_path / RUN, status="DONE")],
    )
    code, data = _json(capsys, "bind", "`[[bob#^gkeep-images]]`", "bob-cli-k3")
    assert code == 0
    assert data["ok"] is True
    assert data["agent"]["phase"] == "done"
    assert data["bind"]["link"] == "[[agents/2026/bob-cli-k3|🤖 bob-cli-k3]]"
    assert data["record"]["state"] == "review"
    assert data["record"]["event"] == (
        "run ended 2026-12-14 18:40 UTC · sase DONE · 3 commits"
    )
    bind, update = fake_bob.argvs()
    assert _option(bind, "--task") == "[[bob#^gkeep-images]]"
    assert update[:6] == ["agents", "update", "--agent", "bob-cli-k3", "--run", RUN]
    assert _option(update, "--state") == "review"
    assert _option(update, "--outcome") == "done"
    assert _option(update, "--summary") == "Pictures copy into img/"
    assert _option(update, "--verify") == "Run bob gkeep pull"
    assert fake_bob.calls()[1]["evidence"] == ["abc1234"]


def test_bind_a_failed_agent_records_failed(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    fake_bob.respond(["agents", "update"], json_data=_update_answer("failed"))
    write_done(tmp_path / RUN, outcome="failed", error="agent exited 1")
    fake_sase.respond(
        ["agent", "list"],
        json_data=[agent_row("bob-cli-k3", tmp_path / RUN, status="FAILED")],
    )
    code, out, _ = _run(capsys, "bind", "bob:gkeep-images", "bob-cli-k3")
    assert code == 0
    (update,) = _updates(fake_bob)
    assert _option(update, "--state") == "failed"
    assert _option(update, "--event") == (
        "run ended without a return: agent exited 1 "
        "(run ended 2026-12-14 18:40 UTC · sase FAILED)"
    )
    assert "state  failed · run ended without a return" in out


def test_bind_a_stopped_agent_without_an_end_is_unknown(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    fake_bob.respond(["agents", "update"], json_data=_update_answer("unknown"))
    fake_sase.respond(
        ["agent", "list"],
        json_data=[agent_row("bob-cli-k3", tmp_path / RUN, status="STOPPED")],
    )
    code, data = _json(capsys, "bind", "bob:gkeep-images", "bob-cli-k3")
    assert code == 0
    (update,) = _updates(fake_bob)
    assert _option(update, "--state") == "unknown"
    assert _option(update, "--event") == (
        "no longer running and no end was recorded (sase STOPPED)"
    )
    assert data["record"]["state"] == "unknown"


def test_bind_replay_says_already_bound(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    fake_bob.respond(["agents", "bind"], fixture="agents_bind_replay.json")
    fake_sase.respond(
        ["agent", "list"], json_data=[agent_row("bob-cli-k3", tmp_path / RUN)]
    )
    code, out, _ = _run(capsys, "bind", "bob:gkeep-images", "bob-cli-k3")
    assert code == 0
    assert out.startswith("Already bound: bob-cli-k3")


def test_bind_picks_the_newest_run_or_the_asked_one(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    fake_sase.respond(
        ["agent", "list"],
        json_data=[
            agent_row("lead", tmp_path / "20261214100000"),
            agent_row("lead", tmp_path / "20261214120000"),
            agent_row("other", tmp_path / "20261214130000"),
        ],
    )
    assert _run(capsys, "bind", "bob:gkeep-images", "lead")[0] == 0
    assert _run(capsys, "bind", "bob:x", "lead", "--run", "20261214100000")[0] == 0
    runs = [_option(argv, "--run") for argv in fake_bob.argvs()]
    assert runs == ["20261214120000", "20261214100000"]


def test_bind_an_unknown_agent_refuses(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    fake_sase.respond(["agent", "list"], json_data=[agent_row("a", tmp_path / RUN)])
    code, out, err = _run(capsys, "bind", "bob:gkeep-images", "ghost")
    assert code == 2
    assert out == ""
    assert "error: no agent `ghost` in `sase agent list -a` on athena" in err
    assert "hint: bind from the host the agent ran on" in err
    assert fake_bob.argvs() == []

    code, data = _json(capsys, "bind", "bob:gkeep-images", "a", "--run", "nope")
    assert code == 2
    assert data["ok"] is False
    assert data["error"]["code"] == "agent_not_found"
    assert "run `nope`" in data["error"]["message"]


def test_bind_a_closed_task_passes_bobs_refusal_through(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    fake_bob.respond(["agents", "bind"], fixture="error_task_closed.json", exit=2)
    fake_sase.respond(
        ["agent", "list"], json_data=[agent_row("bob-cli-k3", tmp_path / RUN)]
    )
    code, data = _json(capsys, "bind", "bob:finished", "bob-cli-k3")
    assert code == 2
    assert data["error"]["code"] == "task_closed"
    assert _updates(fake_bob) == []


def test_bind_an_empty_locator_refuses(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(capsys, "bind", "  ", "bob-cli-k3")
    assert code == 1
    assert "not a task locator" in err
    assert fake_sase.argvs() == []


def test_bind_without_sase_fails_cleanly(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_sase.respond(["agent", "list"], stderr="sase exploded\n", exit=1)
    code, _, err = _run(capsys, "bind", "bob:gkeep-images", "bob-cli-k3")
    assert code == 1
    assert "sase exploded" in err


# --------------------------------------------------------------------------- #
# refresh
# --------------------------------------------------------------------------- #


def _note(
    stem: str,
    *,
    run: str,
    state: str = "running",
    host: str | None = "athena",
    agent: str | None = None,
) -> dict[str, Any]:
    note = copy.deepcopy(fixture_json("agents_list.json")["agents"][0])
    note.update(
        {
            "stem": stem,
            "agent": agent or stem,
            "run": run,
            "state": state,
            "host": host,
            "path": f"agents/2026/{stem}.md",
            "terminal": state not in ("running", "claimed", "queued", "held"),
        }
    )
    return note


def _agents_list(*notes: dict[str, Any]) -> Any:
    data = copy.deepcopy(fixture_json("agents_list.json"))
    data["agents"] = list(notes)
    data["count"] = len(notes)
    return data


@pytest.fixture
def refresh_world(
    fake_bob: FakeBob, fake_sase: FakeCli, tmp_path: Path
) -> tuple[FakeBob, FakeCli]:
    """Seven agent notes, one per refresh path."""
    fake_bob.modern()
    fake_bob.respond(
        ["agents", "list"],
        json_data=_agents_list(
            _note("live", run="r1"),
            _note("done", run="r2"),
            _note("failed", run="r3"),
            _note("stopped", run="r4"),
            _note("gone", run="r5"),
            _note("remote", run="r6", host="apollo"),
            _note("settled", run="r7", state="review"),
            _note("renamed", run="r8", agent="research.6t.final"),
        ),
    )
    fake_bob.respond(["agents", "update"], json_data=_update_answer("review"))
    write_done(tmp_path / "r2", response=RETURN)
    write_done(tmp_path / "r3", outcome="failed", error="exit 1")
    write_done(tmp_path / "r8", response="no block here")
    fake_sase.respond(
        ["agent", "list"],
        json_data=[
            agent_row("live", tmp_path / "r1", status="RUNNING"),
            agent_row("done", tmp_path / "r2", status="DONE"),
            agent_row("failed", tmp_path / "r3", status="FAILED"),
            agent_row("stopped", tmp_path / "r4", status="STOPPED"),
            agent_row("gone", tmp_path / "r0-older-run", status="DONE"),
            agent_row("research.6t.final", tmp_path / "r8", status="DONE"),
            # Same name and run as apollo's note, but this host never bound it.
            agent_row("remote", tmp_path / "r6", status="DONE"),
        ],
    )
    return fake_bob, fake_sase


def test_refresh_reconciles_every_waiting_note(
    refresh_world: tuple[FakeBob, FakeCli], capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob, fake_sase = refresh_world
    code, data = _json(capsys, "refresh")
    assert code == 0
    assert data["host"] == "athena"
    by_stem = {item["stem"]: item for item in data["agents"]}
    assert {stem: item["action"] for stem, item in by_stem.items()} == {
        "settled": "skipped",
        "live": "running",
        "done": "updated",
        "failed": "updated",
        "stopped": "updated",
        "gone": "updated",
        "remote": "skipped",
        "renamed": "updated",
    }
    assert data["counts"] == {"updated": 5, "running": 1, "skipped": 2, "error": 0}
    assert by_stem["settled"]["reason"] == "already review"
    assert by_stem["live"]["reason"] == "still RUNNING on athena"
    assert by_stem["remote"]["reason"] == "bound on apollo; not visible from athena"
    assert by_stem["remote"]["hint"] == "run `sase bob refresh` on apollo"
    assert by_stem["gone"]["hint"] == GONE_HINT

    updates = {_option(argv, "--agent"): argv for argv in _updates(fake_bob)}
    assert set(updates) == {"done", "failed", "stopped", "gone", "renamed"}
    assert _option(updates["done"], "--state") == "review"
    assert _option(updates["done"], "--run") == "r2"
    assert _option(updates["failed"], "--state") == "failed"
    assert _option(updates["stopped"], "--state") == "unknown"
    assert _option(updates["gone"], "--state") == "unknown"
    assert _option(updates["gone"], "--event") == (
        "no longer running on athena; no end was recorded"
    )
    assert _option(updates["renamed"], "--state") == "review_thin"
    # One sase list read for the whole refresh, plus one resolve per note
    # whose end carries a return: the agent's project key, failing open.
    assert [argv[:2] for argv in fake_sase.argvs()] == [
        ["agent", "list"],
        ["artifact", "resolve"],
    ]
    (resolve,) = [
        argv for argv in fake_sase.argvs() if argv[:2] == ["artifact", "resolve"]
    ]
    assert resolve[resolve.index("-p") + 1] == "gh_bobs-org__bob-cli"
    evidenced = [
        call
        for call in fake_bob.calls()
        if call["argv"][:2] == ["agents", "update"] and "evidence" in call
    ]
    (done_call,) = [
        call
        for call in evidenced
        if call["argv"][call["argv"].index("--run") + 1] == "r2"
    ]
    assert done_call["evidence"] == ["abc1234"]


def test_refresh_text_output(
    refresh_world: tuple[FakeBob, FakeCli], capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(capsys, "refresh")
    assert code == 0
    lines = out.splitlines()
    assert lines[0] == (
        "Refreshing agent notes on athena (only agents this host can see)."
    )
    assert any(
        line.startswith("● live") and "running · still RUNNING" in line
        for line in lines
    )
    assert any(
        line.startswith("✓ done") and "running -> review" in line for line in lines
    )
    assert any(line.startswith("· remote") for line in lines)
    assert "hint: run `sase bob refresh` on apollo" in out
    assert lines[-1] == "5 updated · 1 still running · 2 skipped"


def test_refresh_only_the_named_agents(
    refresh_world: tuple[FakeBob, FakeCli], capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob, _ = refresh_world
    code, data = _json(capsys, "refresh", "done", "research.6t.final", "nobody")
    assert code == 0
    assert [item["stem"] for item in data["agents"]] == ["done", "renamed"]
    assert data["unmatched"] == ["nobody"]
    assert len(_updates(fake_bob)) == 2
    code, out, _ = _run(capsys, "refresh", "nobody")
    assert "✗ nobody: no agent note for this agent" in out
    assert "No agent notes are waiting on a return." in out


def test_refresh_with_nothing_waiting_skips_sase(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    fake_bob.respond(
        ["agents", "list"], json_data=_agents_list(_note("x", run="r", state="review"))
    )
    code, data = _json(capsys, "refresh")
    assert code == 0
    assert data["counts"]["skipped"] == 1
    assert fake_sase.argvs() == []


def test_refresh_reports_bob_update_errors_and_exits_1(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bob.modern()
    fake_bob.respond(
        ["agents", "list"],
        json_data=_agents_list(_note("done", run="r2"), _note("gone", run="r5")),
    )
    fake_bob.respond(
        ["agents", "update"], fixture="error_state_regression.json", exit=2
    )
    write_done(tmp_path / "r2", response=RETURN)
    fake_sase.respond(
        ["agent", "list"],
        json_data=[agent_row("done", tmp_path / "r2", status="DONE")],
    )
    code, out, _ = _run(capsys, "refresh")
    assert code == 1
    assert out.count("✗ ") == 2
    assert "2 failed" in out.splitlines()[-1]


def test_refresh_without_bob_fails_cleanly(
    fake_bob: FakeBob, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.legacy()
    code, data = _json(capsys, "refresh")
    assert code == 1
    assert data["ok"] is False
    assert "no `bob agents` noun" in data["error"]["message"]


def test_refresh_skips_dispatch_notes(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    note = _note("x", run="r", host="athena")
    note["origin"] = "dispatch"
    fake_bob.respond(["agents", "list"], json_data=_agents_list(note))
    code, data = _json(capsys, "refresh")
    assert code == 0
    (item,) = data["agents"]
    assert item["action"] == "skipped"
    assert item["reason"] == "dispatch harvest owns this note"
    assert fake_sase.argvs() == []
    assert _updates(fake_bob) == []


def test_refresh_notes_without_a_host_are_skipped(
    fake_bob: FakeBob, fake_sase: FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_bob.modern()
    fake_bob.respond(
        ["agents", "list"], json_data=_agents_list(_note("x", run="r", host=None))
    )
    fake_sase.respond(["agent", "list"], json_data=[])
    code, data = _json(capsys, "refresh")
    assert code == 0
    (item,) = data["agents"]
    assert item["reason"] == "bound on an unknown host; not visible from athena"
    assert item["hint"] is None
    assert _updates(fake_bob) == []


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #


def _agent(name: str, run: str | None) -> SaseAgent:
    return SaseAgent.from_json(
        agent_row(name, Path("/a") / run if run else None), "agent"
    )


def _agent_note(agent: str, run: str | None) -> AgentNote:
    return AgentNote.from_json({"stem": agent, "state": "running", "run": run})


def test_match_note_by_name_and_run() -> None:
    rows = [_agent("a", "r1"), _agent("a", "r2"), _agent("b", None)]
    assert match_note(_agent_note("a", "r1"), rows) is rows[0]
    assert match_note(_agent_note("a", "r3"), rows) is None
    # No run on the note: the newest run of that name.
    assert match_note(_agent_note("a", None), rows) is rows[1]
    # bob defaults the run key to the agent name.
    assert match_note(_agent_note("b", "b"), rows) is rows[2]
    assert match_note(_agent_note("c", None), rows) is None


def test_find_agent_names_the_host() -> None:
    with pytest.raises(Exception, match="on apollo"):
        find_agent([], "x", host="apollo")
