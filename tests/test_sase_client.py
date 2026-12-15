"""``SaseClient`` against a fake ``sase``, and the run-end harvester."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from bob_sase.launch import host_slug
from bob_sase.run_end import end_update, read_run_end
from bob_sase.sase_client import (
    SaseAgent,
    SaseClient,
    SaseError,
    SaseNotFoundError,
)
from fakes.fake_bob import FakeCli
from fakes.sase_data import PROJECTS, REPOS, agent_row, write_done

RETURN = (
    "All done.\n\n```bob-return\noutcome: done\nsummary: Pictures copy into img/\n"
    "verify: Run bob gkeep pull\nevidence:\n  - abc1234\n```\n"
)


@pytest.fixture(autouse=True)
def _utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


# --------------------------------------------------------------------------- #
# SaseClient
# --------------------------------------------------------------------------- #


def test_agents_parse_rows_and_phases(fake_sase: FakeCli, tmp_path: Path) -> None:
    rows = [
        agent_row("a", tmp_path / "20261214183300", status="RUNNING"),
        agent_row("b", tmp_path / "20261214170000", status="DONE"),
        agent_row("c", None, status="FAILED"),
        agent_row("d", None, status="STOPPED"),
        agent_row("e", None, status="WAITING +dev IDLE", bucket="Running"),
        agent_row("f", None, status="DONE", bucket="Mystery"),
        agent_row("g", None, status="FAILED", bucket="Mystery"),
        agent_row("h", None, status="QUESTION", bucket="Mystery"),
    ]
    fake_sase.respond(["agent", "list", "-j", "-a"], json_data=rows)
    agents = SaseClient().agents()
    assert [agent.phase for agent in agents] == [
        "live",
        "done",
        "failed",
        "stopped",
        "live",
        "done",
        "failed",
        "live",
    ]
    first = agents[0]
    assert first.run == "20261214183300"
    assert first.project_label == "bob-cli"
    assert first.model == "opus"
    assert agents[2].run is None
    assert fake_sase.argvs() == [["agent", "list", "-j", "-a"]]


def test_agent_rows_need_a_name() -> None:
    with pytest.raises(SaseError, match="no name"):
        SaseAgent.from_json({"status": "RUNNING"}, "agents[0]")


def test_projects_and_repos(fake_sase: FakeCli) -> None:
    fake_sase.respond(["project", "list", "--json"], json_data=PROJECTS)
    fake_sase.respond(["repo", "list", "--all", "--json"], json_data=REPOS)
    client = SaseClient()
    projects = client.projects()
    spotify = projects[2]
    assert spotify.name == "sase-spotify"
    assert spotify.answers_to("SPOTIFY")
    assert spotify.answers_to("gh_sase-org__sase-spotify")
    assert not spotify.answers_to("sase")
    repos = client.repos()
    assert repos[1].remote_url == "git@github.com:bobs-org/bob-cli--beads.git"
    assert repos[0].kind == "primary"


@pytest.mark.parametrize(
    ("args", "data", "message"),
    [
        (["agent", "list"], {"not": "a list"}, "did not print a JSON array"),
        (["project", "list"], {"not": "a list"}, "did not print a JSON array"),
        (["repo", "list"], {"repos": "nope"}, "has no `repos` list"),
    ],
)
def test_wrong_json_shapes_raise(
    fake_sase: FakeCli, args: list[str], data: object, message: str
) -> None:
    fake_sase.respond(args, json_data=data)
    client = SaseClient()
    call = {
        "agent": client.agents,
        "project": client.projects,
        "repo": client.repos,
    }[args[0]]
    with pytest.raises(SaseError, match=message):
        call()


def test_a_failing_sase_raises_with_its_last_stderr_line(fake_sase: FakeCli) -> None:
    fake_sase.respond(
        ["agent", "list"], stderr="warming up\nboom: config broken\n", exit=1
    )
    with pytest.raises(SaseError, match=r"failed \(exit 1\): boom: config broken"):
        SaseClient().agents()


def test_invalid_json_raises(fake_sase: FakeCli) -> None:
    fake_sase.respond(["agent", "list"], stdout="not json")
    with pytest.raises(SaseError, match="invalid JSON"):
        SaseClient().agents()


def test_timeout_raises(fake_sase: FakeCli) -> None:
    fake_sase.respond(["agent", "list"], stdout="[]", sleep=2)
    with pytest.raises(SaseError, match="timed out"):
        SaseClient(timeout=0.2).agents()


def test_missing_sase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.executable", str(tmp_path / "python"))
    with pytest.raises(SaseNotFoundError):
        SaseClient("no-such-sase", env={"PATH": str(tmp_path)}).agents()


def test_sase_next_to_this_python_is_the_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sibling = FakeCli(tmp_path / "venv", "sase")
    monkeypatch.setattr("sys.executable", str(sibling.bin_dir / "python"))
    client = SaseClient(env={"PATH": str(tmp_path / "empty")})
    assert client.executable() == str(sibling.path)


def test_host_slug_mirrors_bob() -> None:
    assert host_slug({"HOSTNAME": "Athena.local"}) == "athena-local"
    assert host_slug({"HOSTNAME": "--Mac Book--"}) == "mac-book"
    assert host_slug({"HOSTNAME": "***"}) == "unknown"
    assert host_slug({}) != ""


# --------------------------------------------------------------------------- #
# Run ends
# --------------------------------------------------------------------------- #


def test_no_done_json_means_no_recorded_end(tmp_path: Path) -> None:
    assert read_run_end(None) is None
    assert read_run_end(tmp_path) is None
    (tmp_path / "done.json").write_text("[1, 2]")
    assert read_run_end(tmp_path) is None


def test_a_completed_run_settles_its_return_block(tmp_path: Path) -> None:
    write_done(tmp_path, response=RETURN, commits=2)
    end = read_run_end(tmp_path)
    assert end is not None
    assert end.finished_at == "2026-12-14 18:40 UTC"
    assert end.commits == 2
    update = end_update(end, status="DONE")
    assert update.state == "review"
    assert update.event == "run ended 2026-12-14 18:40 UTC · sase DONE · 2 commits"
    kwargs = update.update_kwargs()
    assert kwargs["outcome"] == "done"
    assert kwargs["summary"] == "Pictures copy into img/"
    assert kwargs["evidence"] == ["abc1234"]


def test_a_run_without_a_return_block_is_review_thin(tmp_path: Path) -> None:
    write_done(tmp_path, response="I did it.", commits=1, finished_at=None)
    end = read_run_end(tmp_path)
    assert end is not None
    update = end_update(end)
    assert update.state == "review_thin"
    assert update.event == "no return block; run ended · 1 commit"
    assert update.update_kwargs()["evidence"] is None


def test_the_transcript_fallback_reads_only_the_response(tmp_path: Path) -> None:
    chat = tmp_path / "chat.md"
    chat.write_text(
        "# Chat History\n\n## Prompt\n\n```bob-return\noutcome: done\n"
        "summary: the example\nevidence:\n  - example\n```\n\n## Response\n\n"
        "Nothing to show.\n",
        encoding="utf-8",
    )
    write_done(tmp_path / "run", response_path=chat)
    end = read_run_end(tmp_path / "run")
    assert end is not None
    assert end.response == "Nothing to show."
    assert end_update(end).state == "review_thin"


def test_transcript_problems_mean_no_response(tmp_path: Path) -> None:
    write_done(tmp_path / "a", response_path=tmp_path / "missing.md")
    end = read_run_end(tmp_path / "a")
    assert end is not None and end.response is None
    headless = tmp_path / "headless.md"
    headless.write_text("## Prompt\nhi\n")
    write_done(tmp_path / "b", response_path=headless)
    end = read_run_end(tmp_path / "b")
    assert end is not None and end.response is None


def test_a_failed_run_is_failed(tmp_path: Path) -> None:
    write_done(tmp_path, outcome="failed", error="agent exited 1\n  details", commits=0)
    end = read_run_end(tmp_path)
    assert end is not None and end.failed
    update = end_update(end, status="FAILED")
    assert update.state == "failed"
    assert update.event == (
        "run ended without a return: agent exited 1 details "
        "(run ended 2026-12-14 18:40 UTC · sase FAILED)"
    )
    assert update.update_kwargs()["outcome"] is None


def test_long_errors_are_cut(tmp_path: Path) -> None:
    write_done(tmp_path, outcome="timeout", error="x" * 400)
    end = read_run_end(tmp_path)
    assert end is not None and end.error is not None
    assert len(end.error) == 160 and end.error.endswith("…")


def test_unusable_finished_at_is_ignored(tmp_path: Path) -> None:
    write_done(tmp_path, finished_at=None)
    done = tmp_path / "done.json"
    done.write_text(done.read_text().replace("{", '{"finished_at": 1e300, ', 1))
    end = read_run_end(tmp_path)
    assert end is not None and end.finished_at is None
