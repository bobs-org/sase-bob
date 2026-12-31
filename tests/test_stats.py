"""``sase bob stats``: what counts, which day it counts on, and what stops a count."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable, Sequence
from datetime import date, datetime, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from bob_sase import commands, sase_api
from bob_sase.cli import main
from bob_sase.sase_client import SaseClient, SaseProject
from bob_sase.stats import (
    BeadClose,
    BeadStats,
    BobBead,
    StoreUnreadable,
    collect_stats,
    stats_text,
)

NEW_YORK = ZoneInfo("America/New_York")
DAY = date(2026, 12, 30)
NOON = "2026-12-30T17:00:00Z"
LONG_AGO = "2026-12-01T17:00:00Z"


def _stats(
    beads: Iterable[BobBead], start: date = DAY, end: date | None = None
) -> BeadStats:
    held = tuple(beads)
    return collect_stats(
        [("gh_o__p", "p")],
        start,
        end or start,
        zone=NEW_YORK,
        read=lambda _: held,
    )


def _closed(*closes: tuple[str, str | None], created: str = LONG_AGO) -> BobBead:
    return BobBead(created, tuple(BeadClose(at, how) for at, how in closes))


# --------------------------------------------------------------------------- #
# Which day
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("instant", "day"),
    [
        # Just before and just after local midnight, which UTC calls Dec 30.
        ("2026-12-30T04:59:59Z", date(2026, 12, 29)),
        ("2026-12-30T05:00:30Z", date(2026, 12, 30)),
        ("2026-12-31T04:59:59Z", date(2026, 12, 30)),
        # The 23-hour day on which New York springs forward.
        ("2026-03-08T04:59:59Z", date(2026, 3, 7)),
        ("2026-03-08T05:00:00Z", date(2026, 3, 8)),
        ("2026-03-09T03:59:59Z", date(2026, 3, 8)),
        ("2026-03-09T04:00:00Z", date(2026, 3, 9)),
        # The 25-hour day on which it falls back.
        ("2026-11-01T04:00:00Z", date(2026, 11, 1)),
        ("2026-11-02T04:59:59Z", date(2026, 11, 1)),
        ("2026-11-02T05:00:00Z", date(2026, 11, 2)),
        # An offset is honored, and a time without one is UTC.
        ("2026-12-31T06:00:00+02:00", date(2026, 12, 30)),
        ("2026-12-30T03:00:00", date(2026, 12, 29)),
    ],
)
def test_a_bead_counts_on_its_local_day(instant: str, day: date) -> None:
    bead = BobBead(instant, (BeadClose(instant, "done"),))
    stats = _stats([bead], day)
    assert (stats.opened, stats.closed) == (1, 1)
    for other in (date.fromordinal(day.toordinal() + n) for n in (-1, 1)):
        stats = _stats([bead], other)
        assert (stats.opened, stats.closed) == (0, 0)


# --------------------------------------------------------------------------- #
# What counts
# --------------------------------------------------------------------------- #


def test_every_resolution_counts_as_closed() -> None:
    stats = _stats(
        [
            _closed((NOON, "done")),
            _closed((NOON, "done")),
            _closed((NOON, "canceled")),
            _closed((NOON, "superseded")),
            _closed((NOON, None)),
            BobBead(NOON),
        ]
    )
    assert stats.opened == 1
    assert stats.closed == 5
    assert stats.closed_by_resolution == {
        "done": 2,
        "canceled": 1,
        "superseded": 1,
        "unknown": 1,
    }


def test_a_reopened_bead_still_counts_on_the_day_it_closed() -> None:
    bead = _closed((NOON, "done"), ("2026-12-31T17:00:00Z", "canceled"))
    assert _stats([bead]).closed_by_resolution["done"] == 1
    assert _stats([bead], date(2026, 12, 31)).closed_by_resolution["canceled"] == 1


def test_a_bead_counts_once_in_a_range_under_its_last_close_there() -> None:
    # Listed out of order: the instant decides, not the position.
    bead = _closed(
        ("2026-12-30T18:00:00Z", "canceled"),
        (NOON, "done"),
        ("2027-01-02T17:00:00Z", "superseded"),
    )
    stats = _stats([bead], date(2026, 12, 29), date(2026, 12, 31))
    assert stats.closed == 1
    assert stats.closed_by_resolution["canceled"] == 1


# --------------------------------------------------------------------------- #
# A project that cannot be read
# --------------------------------------------------------------------------- #


def test_one_bad_project_never_hides_the_rest() -> None:
    def read(key: str) -> tuple[BobBead, ...]:
        if key == "gone":
            raise StoreUnreadable("its bead store is not on this host")
        if key == "broken":
            raise ValueError("secret task title")
        if key == "garbled":
            return (BobBead(NOON), BobBead("yesterday"))
        return (BobBead(NOON, (BeadClose(NOON, "done"),)),)

    projects = [(key, key) for key in ("ok", "gone", "broken", "garbled", "fine")]
    stats = collect_stats(projects, DAY, DAY, zone=NEW_YORK, read=read)

    assert stats.status == "partial"
    assert (stats.opened, stats.closed, stats.projects_read) == (2, 2, 2)
    assert stats.to_json()["unreadable"] == [
        {"project": "broken", "reason": "its beads could not be read (ValueError)"},
        {"project": "garbled", "reason": "a bead has a time that cannot be read"},
        {"project": "gone", "reason": "its bead store is not on this host"},
    ]


def test_text_names_what_a_partial_count_leaves_out() -> None:
    def read(key: str) -> tuple[BobBead, ...]:
        if key == "gone":
            raise StoreUnreadable("its bead store is not on this host")
        return (_closed((NOON, "done")), _closed((NOON, "canceled")))

    stats = collect_stats(
        [("ok", "ok"), ("gone", "gone")], DAY, DAY, zone=NEW_YORK, read=read
    )

    assert stats_text(stats) == (
        "Bob beads on 2026-12-30\n"
        "opened: 0\n"
        "closed: 2 (1 done, 1 canceled)\n"
        "projects read: 1\n"
        "⚠ partial: gone is not counted: its bead store is not on this host\n"
    )


# --------------------------------------------------------------------------- #
# The command
# --------------------------------------------------------------------------- #


class _Clock(datetime):
    """Half past midnight in New York on Dec 31, which UTC already calls 05:30."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> _Clock:
        return cls(2026, 12, 31, 0, 30, tzinfo=NEW_YORK)


def _project(key: str, name: str) -> SaseProject:
    return SaseProject(key=key, name=name, aliases=())


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> list[SaseProject]:
    """A host with one project whose bead was opened and closed on Dec 30."""
    projects = [_project("gh_o__p", "p")]
    monkeypatch.setattr(SaseClient, "projects", lambda self: tuple(projects))
    monkeypatch.setattr(commands, "stats_timezone", lambda: NEW_YORK)
    monkeypatch.setattr(commands, "datetime", _Clock)
    monkeypatch.setattr(
        commands,
        "read_bob_beads",
        lambda key: (BobBead(NOON, (BeadClose(NOON, "done"),)),),
    )
    return projects


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(["stats", *argv], prog="sase bob")
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_stats_counts_yesterday_by_default(
    host: list[SaseProject], capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(capsys, "-f", "json")
    assert code == 0
    assert json.loads(out) == {
        "schema_version": 1,
        "start": "2026-12-30",
        "end": "2026-12-30",
        "status": "complete",
        "opened": 1,
        "closed": 1,
        "closed_by_resolution": {
            "done": 1,
            "canceled": 0,
            "superseded": 0,
            "unknown": 0,
        },
        "projects_read": 1,
        "unreadable": [],
    }


@pytest.mark.parametrize(
    ("text", "start", "end"),
    [
        ("2026-12-30", "2026-12-30", "2026-12-30"),
        ("2026-12-01..2026-12-30", "2026-12-01", "2026-12-30"),
    ],
)
def test_stats_takes_a_day_or_a_range(
    host: list[SaseProject],
    capsys: pytest.CaptureFixture[str],
    text: str,
    start: str,
    end: str,
) -> None:
    code, out, _ = _run(capsys, "--range", text, "--format", "json")
    data = json.loads(out)
    assert code == 0
    assert (data["start"], data["end"], data["closed"]) == (start, end, 1)


@pytest.mark.parametrize(
    "text",
    [
        "yesterday",
        "20261230",
        "2026-13-01",
        "2026-12-30..",
        "..2026-12-30",
        "2026-12-30..2026-12-01",
    ],
)
def test_stats_refuses_a_bad_range(
    capsys: pytest.CaptureFixture[str], text: str
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run(capsys, "-r", text)
    assert excinfo.value.code == 2
    assert repr(text) in capsys.readouterr().err


def test_a_partial_count_still_exits_zero(
    host: list[SaseProject],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def unreadable(key: str) -> tuple[BobBead, ...]:
        raise StoreUnreadable("its bead store is not on this host")

    monkeypatch.setattr(commands, "read_bob_beads", unreadable)
    code, out, _ = _run(capsys)
    assert code == 0
    assert "⚠ partial: p is not counted" in out


def test_no_projects_is_a_failure_not_a_zero(
    host: list[SaseProject], capsys: pytest.CaptureFixture[str]
) -> None:
    host.clear()
    code, out, err = _run(capsys)
    assert code == 1
    assert out == ""
    assert "no enabled project" in err

    code, out, _ = _run(capsys, "-f", "json")
    assert code == 1
    data = json.loads(out)
    assert data["ok"] is False
    assert "status" not in data and "opened" not in data


# --------------------------------------------------------------------------- #
# Reading a real bead store
# --------------------------------------------------------------------------- #


def _git(cwd: Path, *argv: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    proc = subprocess.run(
        ["git", *identity, *argv], cwd=cwd, capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _commit_all(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "beads")
    _git(repo, "push", "-q", "-u", "origin", "main")


def _bob_task(store: Any, title: str) -> str:
    from sase.bead.model import IssueType

    issue = store.create(
        title,
        IssueType.TASK,
        task_type="bob",
        task_type_fields={"bob_task": title},
        size="small",
    )
    return str(issue.id)


def _project_at(
    monkeypatch: pytest.MonkeyPatch, primary: Path, beads: Path | None = None
) -> None:
    """Point sase at ``primary``; with ``beads``, as a project with a beads sidecar."""
    import sase.bead.store_locator as store_locator
    import sase.bead.workspace as workspace
    import sase.sdd.store as sdd_store

    monkeypatch.setattr(
        workspace, "resolve_primary_workspace_for_project", lambda _: primary
    )
    if beads is None:
        return
    record = SimpleNamespace(
        is_sidecar_storage=True, is_in_tree=False, kind_root=lambda _: beads
    )
    monkeypatch.setattr(sdd_store, "resolve_sdd_store", lambda *_: record)
    monkeypatch.setattr(
        store_locator,
        "canonical_beads_dir_for_project",
        lambda _: beads if beads.is_dir() else None,
    )


@pytest.mark.contract
def test_days_are_the_ones_sase_stats_counts() -> None:
    from sase.core.time import get_timezone

    assert sase_api.stats_timezone() is get_timezone()


@pytest.mark.contract
def test_reading_refreshes_the_store_and_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sase.bead.model import Resolution
    from sase.bead.project import BeadProject

    # sase refuses a bead write outside the sandbox it is told about.
    monkeypatch.setenv("SASE_PYTEST_SANDBOX_DIR", str(tmp_path))
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "-q", "--bare", "-b", "main")
    # Another machine writes the beads; this host's primary only has a clone.
    with BeadProject.init(tmp_path / "other", beads_dirname="beads") as writer:
        other = writer.beads_dir
        _git(other, "init", "-q", "-b", "main")
        _git(other, "remote", "add", "origin", str(remote))
        _commit_all(other)
        primary = tmp_path / "primary"
        beads = primary / "beads-sidecar"
        primary.mkdir()
        _git(primary, "clone", "-q", str(remote), str(beads))
        _project_at(monkeypatch, primary, beads)
        assert sase_api.read_bob_beads("gh_o__p") == ()

        from sase.bead.model import IssueType

        writer.create("Not a Bob bead", IssueType.PLAN, tier="epic")
        reopened = _bob_task(writer, "Reopened")
        writer.close([reopened], resolution=Resolution.CANCELED)
        writer.open(reopened)
        closed = _bob_task(writer, "Closed")
        writer.close([closed], resolution=Resolution.SUPERSEDED)
        _commit_all(other)

    found = sase_api.read_bob_beads("gh_o__p")

    assert sorted(
        close.resolution or "" for bead in found for close in bead.closes
    ) == [
        "canceled",
        "superseded",
    ]
    assert all(bead.created_at for bead in found) and len(found) == 2
    assert _git(beads, "rev-parse", "HEAD") == _git(other, "rev-parse", "HEAD")
    assert _git(beads, "status", "--porcelain", "--untracked-files=no") == ""

    _git(beads, "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    with pytest.raises(StoreUnreadable, match="could not be refreshed"):
        sase_api.read_bob_beads("gh_o__p")


@pytest.mark.contract
def test_a_store_that_never_held_a_bead_reads_as_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    primary = tmp_path / "primary"
    beads = primary / "beads-sidecar"
    beads.mkdir(parents=True)
    # What a fresh beads sidecar holds: no config, events, or database.
    (beads / "README.md").write_text("beads\n", encoding="utf-8")
    _git(beads, "init", "-q", "-b", "main")
    _project_at(monkeypatch, primary, beads)

    assert sase_api.read_bob_beads("gh_o__p") == ()
    assert sorted(path.name for path in beads.iterdir()) == [".git", "README.md"]


@pytest.mark.contract
def test_a_project_without_a_bead_store_reads_as_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-q")
    _project_at(monkeypatch, primary)

    assert sase_api.read_bob_beads("gh_o__p") == ()
    assert [path.name for path in primary.iterdir()] == [".git"]


@pytest.mark.contract
@pytest.mark.parametrize(
    ("cloned", "reason"),
    [(False, "not cloned on this host"), (True, "not a clone of its own")],
)
def test_a_missing_sidecar_clone_is_not_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cloned: bool, reason: str
) -> None:
    primary = tmp_path / "primary"
    beads = primary / "beads-sidecar"
    primary.mkdir()
    _git(primary, "init", "-q")
    if cloned:
        # A bare directory would make git refresh the project's own checkout.
        beads.mkdir()
    _project_at(monkeypatch, primary, beads)

    with pytest.raises(StoreUnreadable, match=reason):
        sase_api.read_bob_beads("gh_o__p")


def test_reading_leases_nothing(
    monkeypatch: pytest.MonkeyPatch, host: Sequence[SaseProject]
) -> None:
    """The autouse guard refuses a lease, so reaching for one would show here."""
    import sase.bead.workspace as workspace

    monkeypatch.setattr(
        workspace, "resolve_primary_workspace_for_project", lambda _: None
    )
    with pytest.raises(StoreUnreadable, match="primary checkout was not found"):
        sase_api.read_bob_beads("gh_o__p")
