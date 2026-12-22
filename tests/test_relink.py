"""``sase bob evidence relink``: backfill and repair stored evidence links.

Covers the relink phase: a dry run writes nothing, a changed status rewrites
only that suffix, an ``expect`` mismatch is skipped, a note with no project
key is skipped, ``-A`` covers dispatch and manual-bind notes, replaying is
idempotent, and a moved report keeps its pin (dry-run shows the diff).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from bob_sase.cli import main
from bob_sase.models import AgentNote, EvidenceLink
from bob_sase.relink import (
    NO_EVIDENCE,
    NO_PROJECT_KEY,
    RESOLVE_FAILED,
    changed_indexes,
    project_key_for_note,
    relink_notes,
    wanted_entries,
)
from bob_sase.sase_client import SaseAgent
from fakes.fake_bob import FakeBob, FakeCli
from fakes.fake_vault import FakeVault

PIN_OLD = "https://github.com/example/demo--research/blob/aaa111/202612/moved.md"
PIN_NEW = "https://github.com/example/demo--research/blob/bbb222/202612/moved.md"


class StubSase:
    """A ``sase artifact resolve`` double with one canned answer per key."""

    def __init__(
        self,
        answers: Mapping[str, Mapping[str, Any] | None] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.answers: dict[str, Mapping[str, Any] | None] = dict(answers or {})
        self.error = error
        self.calls: list[tuple[str, list[str], float]] = []
        self._agents: list[SaseAgent] = []

    def with_agents(self, agents: Sequence[SaseAgent]) -> StubSase:
        self._agents = list(agents)
        return self

    def agents(self) -> list[SaseAgent]:
        return list(self._agents)

    def resolve_evidence(
        self,
        project_key: str,
        items: Sequence[str],
        *,
        timeout: float,
    ) -> Mapping[str, Any] | None:
        self.calls.append((project_key, list(items), timeout))
        if self.error is not None:
            raise self.error
        return self.answers.get(project_key)


def _answer(
    key: str,
    *entries: tuple[str | None, str | None, str | None],
    label: str = "demo",
) -> dict[str, Any]:
    """A resolver answer: ``(status, url, target)`` per item, by index."""
    items = [
        {
            "index": index,
            "input": f"item-{index}",
            "status": status,
            "project": key if status in ("linked", "linked_other") else None,
            "project_label": label,
            "url": url,
            "target": target,
        }
        for index, (status, url, target) in enumerate(entries)
    ]
    return {"schema_version": 1, "project": key, "project_label": label, "items": items}


def _agent(
    name: str,
    artifacts_dir: Path | None,
    *,
    run: str | None = None,
) -> SaseAgent:
    if artifacts_dir is not None and run is not None:
        artifacts_dir = artifacts_dir / run
    return SaseAgent(
        name=name,
        status="DONE",
        status_bucket="Done",
        project="gh_example__demo",
        model="opus",
        started_at="2026-12-14T18:33:00+00:00",
        duration_seconds=420,
        artifacts_dir=artifacts_dir,
        clan=None,
    )


def _write_meta(artifacts_dir: Path, project_file: str) -> Path:
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    (artifacts_dir / "agent_meta.json").write_text(
        json.dumps({"project_file": project_file}), encoding="utf-8"
    )
    return artifacts_dir


def _ledger(*, keys: Mapping[str, str] | None = None):
    return lambda run: dict(keys or {}).get(run)


# --------------------------------------------------------------------------- #
# project keys
# --------------------------------------------------------------------------- #


def test_dispatch_note_uses_the_ledger_request_key() -> None:
    vault = FakeVault()
    row = vault.add_agent_note("note-k1", run="req-1")
    note = vault.show_agent("note-k1")
    assert row["run"] == "req-1"
    key, reason = project_key_for_note(
        note, ledger_lookup=_ledger(keys={"req-1": "gh_example__demo"}), agents=[]
    )
    assert (key, reason) == ("gh_example__demo", None)


def test_manual_bind_note_uses_agent_meta_project_file(tmp_path: Path) -> None:
    vault = FakeVault()
    meta_dir = _write_meta(tmp_path / "artifacts", "gh_example__demo.sase")
    vault.add_agent_note("note-k2", origin="bind", run=meta_dir.name)
    note = vault.show_agent("note-k2")
    key, reason = project_key_for_note(
        note,
        ledger_lookup=_ledger(),
        agents=[_agent("note-k2", tmp_path, run=meta_dir.name)],
    )
    assert (key, reason) == ("gh_example__demo", None)


def test_display_name_project_is_never_a_key(tmp_path: Path) -> None:
    vault = FakeVault()
    vault.add_agent_note("note-k3", origin="bind", project="demo", run="run-3")
    note = vault.show_agent("note-k3")
    assert note.project == "demo"
    key, reason = project_key_for_note(note, ledger_lookup=_ledger(), agents=[])
    assert (key, reason) == (None, NO_PROJECT_KEY)


# --------------------------------------------------------------------------- #
# core: relink_notes against FakeVault
# --------------------------------------------------------------------------- #


def test_dry_run_writes_nothing() -> None:
    vault = FakeVault()
    vault.add_agent_note(
        "dry-k1",
        run="req-1",
        evidence_items=["research:202612/moved.md"],
    )
    sase = StubSase(
        {
            "gh_example__demo": _answer(
                "gh_example__demo", ("linked", PIN_NEW, "document")
            )
        }
    )
    report = relink_notes(
        bob=vault,
        sase=sase,
        env=None,
        stems=["dry-k1"],
        dry_run=True,
        ledger_lookup=_ledger(keys={"req-1": "gh_example__demo"}),
    )
    assert [call[0] for call in vault.calls].count("relink") == 0
    (item,) = report.notes
    assert item.status == "changed"
    assert item.changed_indexes == (0,)
    assert vault.show_agent("dry-k1").evidence_links == ()


def test_changed_status_rewrites_only_that_suffix() -> None:
    vault = FakeVault()
    vault.add_agent_note(
        "two-k1",
        run="req-1",
        evidence_items=["research:202612/kept.md", "research:202612/moved.md"],
        evidence_links=[
            {
                "index": 0,
                "status": "linked",
                "url": PIN_NEW,
                "label": "open ↗",
                "project": None,
            },
            {
                "index": 1,
                "status": "linked",
                "url": PIN_OLD,
                "label": "open ↗",
                "project": None,
            },
        ],
    )
    sase = StubSase(
        {
            "gh_example__demo": _answer(
                "gh_example__demo",
                ("linked", PIN_NEW, "document"),
                ("linked", PIN_NEW, "document"),
            )
        }
    )
    report = relink_notes(
        bob=vault,
        sase=sase,
        env=None,
        stems=["two-k1"],
        ledger_lookup=_ledger(keys={"req-1": "gh_example__demo"}),
    )
    (item,) = report.notes
    assert item.status == "changed"
    assert item.changed_indexes == (1,)
    after = vault.show_agent("two-k1")
    assert [link.url for link in after.evidence_links] == [PIN_NEW, PIN_NEW]
    assert list(after.evidence_items) == [
        "research:202612/kept.md",
        "research:202612/moved.md",
    ]


def test_expect_mismatch_is_skipped() -> None:
    vault = FakeVault()
    vault.add_agent_note(
        "race-k1", run="req-1", evidence_items=["research:202612/moved.md"]
    )

    class RacyVault(FakeVault):
        def show_agent(self, stem: str) -> AgentNote:
            note = super().show_agent(stem)
            return AgentNote(
                **{
                    **note.__dict__,
                    "evidence_items": ("research:202612/renamed.md",),
                }
            )

    racy = RacyVault()
    racy.agent_notes = vault.agent_notes
    sase = StubSase(
        {
            "gh_example__demo": _answer(
                "gh_example__demo", ("linked", PIN_NEW, "document")
            )
        }
    )
    report = relink_notes(
        bob=racy,
        sase=sase,
        env=None,
        stems=["race-k1"],
        ledger_lookup=_ledger(keys={"req-1": "gh_example__demo"}),
    )
    (item,) = report.notes
    assert item.status == "unchanged"
    assert item.skipped == (0,)
    assert vault.show_agent("race-k1").evidence_links == ()


def test_note_without_project_key_is_skipped() -> None:
    vault = FakeVault()
    vault.add_agent_note(
        "keyless-k1",
        origin="bind",
        run="run-9",
        evidence_items=["research:202612/x.md"],
    )
    sase = StubSase(
        {
            "gh_example__demo": _answer(
                "gh_example__demo", ("linked", PIN_NEW, "document")
            )
        }
    )
    report = relink_notes(
        bob=vault, sase=sase, env=None, stems=["keyless-k1"], ledger_lookup=_ledger()
    )
    (item,) = report.notes
    assert (item.status, item.reason) == ("skipped", NO_PROJECT_KEY)
    assert sase.calls == []
    assert [call[0] for call in vault.calls].count("relink") == 0


def test_note_without_evidence_is_skipped() -> None:
    vault = FakeVault()
    vault.add_agent_note("empty-k1", run="req-1")
    sase = StubSase()
    report = relink_notes(
        bob=vault,
        sase=sase,
        env=None,
        stems=["empty-k1"],
        ledger_lookup=_ledger(keys={"req-1": "gh_example__demo"}),
    )
    (item,) = report.notes
    assert (item.status, item.reason) == ("skipped", NO_EVIDENCE)
    assert sase.calls == []


def test_resolver_failure_skips_without_clearing() -> None:
    vault = FakeVault()
    vault.add_agent_note(
        "fail-k1",
        run="req-1",
        evidence_items=["research:202612/moved.md"],
        evidence_links=[
            {
                "index": 0,
                "status": "linked",
                "url": PIN_OLD,
                "label": "open ↗",
                "project": None,
            },
        ],
    )
    sase = StubSase({"gh_example__demo": None})
    report = relink_notes(
        bob=vault,
        sase=sase,
        env=None,
        stems=["fail-k1"],
        ledger_lookup=_ledger(keys={"req-1": "gh_example__demo"}),
    )
    (item,) = report.notes
    assert (item.status, item.reason) == ("skipped", RESOLVE_FAILED)
    assert [link.url for link in vault.show_agent("fail-k1").evidence_links] == [
        PIN_OLD
    ]


def test_all_covers_dispatch_and_manual_bind_notes(tmp_path: Path) -> None:
    vault = FakeVault()
    vault.add_agent_note(
        "dispatch-k1",
        origin="dispatch",
        run="req-1",
        evidence_items=["research:202612/a.md"],
    )
    meta_dir = _write_meta(tmp_path / "artifacts", "gh_example__demo.sase")
    vault.add_agent_note(
        "manual-k1",
        origin="bind",
        run=meta_dir.name,
        evidence_items=["research:202612/b.md"],
    )
    sase = StubSase(
        {
            "gh_example__demo": _answer(
                "gh_example__demo", ("linked", PIN_NEW, "document")
            )
        }
    ).with_agents([_agent("manual-k1", tmp_path, run=meta_dir.name)])
    report = relink_notes(
        bob=vault,
        sase=sase,
        env=None,
        stems=None,
        ledger_lookup=_ledger(keys={"req-1": "gh_example__demo"}),
    )
    assert {note.stem for note in report.notes} == {"dispatch-k1", "manual-k1"}
    assert {note.status for note in report.notes} == {"changed"}


def test_relink_is_idempotent() -> None:
    vault = FakeVault()
    vault.add_agent_note(
        "idem-k1", run="req-1", evidence_items=["research:202612/moved.md"]
    )
    sase = StubSase(
        {
            "gh_example__demo": _answer(
                "gh_example__demo", ("linked", PIN_NEW, "document")
            )
        }
    )
    lookup = _ledger(keys={"req-1": "gh_example__demo"})
    first = relink_notes(
        bob=vault, sase=sase, env=None, stems=["idem-k1"], ledger_lookup=lookup
    )
    second = relink_notes(
        bob=vault, sase=sase, env=None, stems=["idem-k1"], ledger_lookup=lookup
    )
    assert first.notes[0].status == "changed"
    assert second.notes[0].status == "unchanged"
    assert [call[0] for call in vault.calls].count("relink") == 1


def test_moved_report_keeps_its_pin() -> None:
    items = ["research:202612/moved.md"]
    stored = {
        0: EvidenceLink(
            index=0, status="linked", url=PIN_OLD, label="open ↗", project=None
        )
    }
    answer = _answer("gh_example__demo", ("linked", PIN_NEW, "document"))
    assert changed_indexes(items, stored, answer) == [0]
    entries = wanted_entries(items, answer)
    assert entries == [
        {
            "index": 0,
            "expect": "research:202612/moved.md",
            "link": {"status": "linked", "url": PIN_NEW, "target": "document"},
        }
    ]


def test_outage_leaves_pinned_link_alone_dry_run() -> None:
    vault = FakeVault()
    vault.add_agent_note(
        "outage-k1",
        run="req-1",
        evidence_items=["research:202612/moved.md"],
        evidence_links=[
            {
                "index": 0,
                "status": "linked",
                "url": PIN_OLD,
                "label": "open ↗",
                "project": None,
            },
        ],
    )
    sase = StubSase(
        {
            "gh_example__demo": _answer(
                "gh_example__demo", ("unverified", PIN_OLD, "document")
            )
        }
    )
    report = relink_notes(
        bob=vault,
        sase=sase,
        env=None,
        stems=["outage-k1"],
        dry_run=True,
        ledger_lookup=_ledger(keys={"req-1": "gh_example__demo"}),
    )
    (item,) = report.notes
    assert item.status == "unchanged"
    assert [call[0] for call in vault.calls].count("relink") == 0
    assert [link.url for link in vault.show_agent("outage-k1").evidence_links] == [
        PIN_OLD
    ]


def test_outage_leaves_pinned_link_alone_write() -> None:
    vault = FakeVault()
    vault.add_agent_note(
        "outage-k2",
        run="req-1",
        evidence_items=["research:202612/moved.md"],
        evidence_links=[
            {
                "index": 0,
                "status": "linked_other",
                "url": PIN_OLD,
                "label": "open in demo ↗",
                "project": "demo",
            },
        ],
    )
    sase = StubSase(
        {
            "gh_example__demo": _answer(
                "gh_example__demo", ("unverified", None, "commit")
            )
        }
    )
    report = relink_notes(
        bob=vault,
        sase=sase,
        env=None,
        stems=["outage-k2"],
        ledger_lookup=_ledger(keys={"req-1": "gh_example__demo"}),
    )
    (item,) = report.notes
    assert item.status == "unchanged"
    assert [call[0] for call in vault.calls].count("relink") == 0


def test_checked_missing_replaces_pinned_link() -> None:
    items = ["research:202612/moved.md"]
    stored = {
        0: EvidenceLink(
            index=0, status="linked", url=PIN_OLD, label="open ↗", project=None
        )
    }
    answer = _answer("gh_example__demo", ("missing", None, "document"))
    assert changed_indexes(items, stored, answer) == [0]


# --------------------------------------------------------------------------- #
# CLI: flags, output, and guards through script fakes
# --------------------------------------------------------------------------- #


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv), prog="sase bob")
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _resolve_json(key: str, *entries: tuple[str | None, str | None, str | None]) -> Any:
    return _answer(key, *entries)


def _wire_relink_cli(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    *,
    stem: str = "bob-cli-k3",
    items: Sequence[str] | None = None,
    links: Sequence[dict[str, Any]] | None = None,
    answer: Mapping[str, Any] | None = None,
    origin: str = "bind",
    run: str = "20261214183300",
) -> None:
    items = ["research:202612/moved.md"] if items is None else list(items)
    answer = (
        _resolve_json("gh_bobs-org__bob-cli", ("linked", PIN_NEW, "document"))
        if answer is None
        else answer
    )
    fake_bob.with_relink()
    fake_bob.respond(
        ["agents", "list"],
        json_data={
            "ok": True,
            "schema_version": 1,
            "agents": [
                {
                    "stem": stem,
                    "state": "done",
                    "origin": origin,
                    "run": run,
                    "agent": stem,
                    "task": "[[bob#^gkeep-images]]",
                    "project": "bob-cli",
                }
            ],
        },
    )
    fake_bob.respond(
        ["agents", "show", "--agent", stem],
        json_data={
            "ok": True,
            "schema_version": 1,
            "agent_note": {
                "stem": stem,
                "state": "done",
                "origin": origin,
                "run": run,
                "agent": stem,
                "task": "[[bob#^gkeep-images]]",
                "project": "bob-cli",
                "evidence_items": items,
                "evidence_links": list(links or []),
            },
        },
    )
    fake_sase.respond(["artifact", "resolve"], json_data=answer)
    fake_bob.respond(
        ["agents", "relink", "--agent", stem],
        json_data={
            "ok": True,
            "schema_version": 1,
            "path": f"agents/2026/{stem}.md",
            "changed": True,
            "skipped": [],
            "warnings": [],
        },
    )


def _relink_calls(fake_bob: FakeBob) -> list[list[str]]:
    return [
        argv
        for argv in fake_bob.argvs()
        if argv[:2] == ["agents", "relink"] and "--help" not in argv
    ]


def test_cli_dry_run_writes_nothing(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    use_config: Any,
) -> None:
    use_config(None)
    meta_dir = _write_meta(tmp_path / "artifacts", "gh_example__demo.sase")
    run = meta_dir.name
    _wire_relink_cli(fake_bob, fake_sase, run=run)
    from fakes.sase_data import agent_row

    fake_sase.respond(
        ["agent", "list"],
        json_data=[agent_row("bob-cli-k3", tmp_path / "artifacts")],
    )
    code, out, _ = _run(capsys, "evidence", "relink", "-a", "bob-cli-k3", "-n")
    assert code == 0
    assert "writing nothing" in out
    assert "would relink" in out
    assert _relink_calls(fake_bob) == []


def test_cli_live_run_sends_expect_guards(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    use_config: Any,
) -> None:
    use_config(None)
    meta_dir = _write_meta(tmp_path / "artifacts", "gh_example__demo.sase")
    _wire_relink_cli(fake_bob, fake_sase, run=meta_dir.name)
    from fakes.sase_data import agent_row

    fake_sase.respond(
        ["agent", "list"],
        json_data=[agent_row("bob-cli-k3", tmp_path / "artifacts")],
    )
    code, out, _ = _run(capsys, "evidence", "relink", "-a", "bob-cli-k3", "-f", "json")
    assert code == 0
    payload = json.loads(out)
    assert payload["command"] == "evidence relink"
    assert payload["notes"][0]["status"] == "changed"
    (relink_argv,) = _relink_calls(fake_bob)
    assert "-L" in relink_argv and "-" in relink_argv
    entries = next(
        call["links_stdin"]
        for call in fake_bob.calls()
        if call["argv"][:2] == ["agents", "relink"] and "--help" not in call["argv"]
    )
    assert entries[0]["expect"] == "research:202612/moved.md"
    assert entries[0]["link"]["url"] == PIN_NEW


def test_cli_old_bob_explains_the_train(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    use_config: Any,
) -> None:
    use_config(None)
    fake_bob.modern()
    code, _, err = _run(capsys, "evidence", "relink", "-A", "-n")
    assert code == 1
    assert "no `bob agents relink` verb" in err
    assert "daily" in err


def test_cli_unknown_stem_errors(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    use_config: Any,
) -> None:
    use_config(None)
    _wire_relink_cli(fake_bob, fake_sase)
    code, out, _ = _run(capsys, "evidence", "relink", "-a", "nope-k9", "-f", "json")
    assert code == 1
    assert "nope-k9" in out


def test_cli_disabled_config_refuses(
    fake_bob: FakeBob,
    fake_sase: FakeCli,
    capsys: pytest.CaptureFixture[str],
    use_config: Any,
) -> None:
    use_config({"evidence_links": {"enabled": False}})
    code, _, err = _run(capsys, "evidence", "relink", "-A", "-n")
    assert code == 1
    assert "disabled" in err
