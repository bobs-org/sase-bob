"""`sase bob mirror` preview, the persisted mirror digest, and E2E edges."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase.cli import main
from bob_sase.commands import INSTRUCTIONS_WARN_CHARS
from bob_sase.draft import bead_description, leaks_links
from bob_sase.ledger import MIGRATIONS, SCHEMA_VERSION, Ledger, migrate, schema_version
from bob_sase.ledger.states import LedgerState
from bob_sase.mirror import (
    MirrorPolicy,
    canonical_mirror_payload,
    mirror_digest,
    render_instructions,
    render_task_mirror,
)
from bob_sase.models import AgentRequest, RequestAttachment
from bob_sase.scan import Destination
from fakes.fake_bob import fixture_json
from fakes.fake_vault import CUT_SHORT, told, untellable
from fakes.linked_world import LinkWorld

S = LedgerState
_NEW_KEYS = ("title_parts", "rows", "attachments", "metadata", "relations")


def _request(name: str = "task", **updates: Any) -> AgentRequest:
    data = fixture_json(f"mirror_{name}.json")
    data["snapshot"].update(updates)
    return AgentRequest.from_json(data, schema_version=2)


def _instructed(**notes: Any) -> AgentRequest:
    """The task beneath ``notes``, nearest first, each with an instructions value."""
    data = fixture_json("mirror_task.json")
    data["parent_chain"] = [
        {
            "stem": stem,
            "path": f"{stem}.md",
            "kind": "area",
            "agent_instructions": value,
        }
        for stem, value in notes.items()
    ]
    return AgentRequest.from_json(data, schema_version=2)


def _stale_request() -> AgentRequest:
    """A pre-mirror bob: the snapshot without any schema-2 mirror fields."""
    data = fixture_json("mirror_task.json")
    data["snapshot"] = {
        key: value for key, value in data["snapshot"].items() if key not in _NEW_KEYS
    }
    return AgentRequest.from_json(data, schema_version=2)


# --------------------------------------------------------------------------- #
# Mirror digest
# --------------------------------------------------------------------------- #


def test_mirror_digest_is_a_stable_hex_string() -> None:
    render = render_task_mirror(_request(), MirrorPolicy.bead)
    assert render.holds == ()
    first = mirror_digest(render)
    assert len(first) == 64
    assert all(char in "0123456789abcdef" for char in first)
    assert mirror_digest(render_task_mirror(_request(), MirrorPolicy.bead)) == first


def test_mirror_digest_moves_with_text_labels_content_and_holds() -> None:
    base = render_task_mirror(_request(), MirrorPolicy.bead)
    assert base.holds == ()
    flicker = render_task_mirror(_request("flicker"), MirrorPolicy.bead)
    assert mirror_digest(flicker) != mirror_digest(base)
    content = {item.label: "a" * 64 for item in base.attachments}
    assert content, "the task fixture must carry attachments for this test"
    assert mirror_digest(base, content) != mirror_digest(base)
    assert mirror_digest(base, content) == mirror_digest(base, dict(content))
    held = replace(base, holds=("media_capability",))
    assert mirror_digest(held) != mirror_digest(base)


def test_mirror_digest_payload_carries_no_vault_syntax_paths_or_names() -> None:
    render = render_task_mirror(_request(), MirrorPolicy.bead)
    payload = canonical_mirror_payload(
        render, {item.label: "b" * 64 for item in render.attachments}
    )
    text = json.dumps(payload)
    assert "[[" not in text
    assert "]]" not in text
    assert "/vault" not in text
    # Link display text ("secret") is kept by design; vault paths are not.
    assert "secret.md" not in text
    assert "private.md" not in text


# --------------------------------------------------------------------------- #
# Ledger schema v11 and digest persistence
# --------------------------------------------------------------------------- #


def test_v11_adds_mirror_digest_defaulting_to_null(tmp_path: Path) -> None:
    path = tmp_path / "dispatch.sqlite"
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn, MIGRATIONS[:10])
    assert schema_version(conn) == 10
    names = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    assert "mirror_digest" not in names
    conn.close()
    ledger = Ledger.connect(path, synchronous="OFF")
    try:
        assert ledger.schema_version == SCHEMA_VERSION
        columns = {
            row[1] for row in ledger._conn.execute("PRAGMA table_info(requests)")
        }
        assert "mirror_digest" in columns
    finally:
        ledger.close()


def _reserved(ledger: Ledger):
    from bob_sase.ledger import ObservedLine

    line = ObservedLine("bob.md@mirror", 0, "bob.md", "digest-mirror")
    obs = ledger.observe(line)
    ledger.transition_observation(obs.id, expect=S.OBSERVED, to=S.SETTLED)
    anchored = ledger.transition_observation(
        obs.id,
        expect=S.SETTLED,
        to=S.ANCHORED,
        locator="bob.md#^mirror",
        block_id="mirror",
    )
    return ledger.reserve(
        anchored.id,
        destination=Destination("k", "project"),
        visibility="private",
        fingerprint="f" * 16,
    ).request


def test_record_mirror_digest_round_trip(tmp_path: Path) -> None:
    ledger = Ledger.connect(tmp_path / "dispatch.sqlite", synchronous="OFF")
    try:
        req = _reserved(ledger)
        assert req.mirror_digest is None
        stored = ledger.record_mirror_digest(req.request_id, "d" * 64)
        assert stored is not None and stored.mirror_digest == "d" * 64
        found = ledger.request(req.request_id)
        assert found is not None and found.mirror_digest == "d" * 64
        assert ledger.record_mirror_digest("missing-request", "x") is None
    finally:
        ledger.close()


# --------------------------------------------------------------------------- #
# `sase bob mirror` (read-only)
# --------------------------------------------------------------------------- #


def _install_mirror_clients(
    monkeypatch: pytest.MonkeyPatch, request: AgentRequest
) -> None:
    from bob_sase import bob_client, sase_client
    from bob_sase.sase_client import SaseProject

    def export(
        _client: Any, locator: str, *, expect: str, index: int
    ) -> RequestAttachment:
        assert locator == request.locator and expect == request.digest
        assert request.snapshot.attachments
        source = request.snapshot.attachments[index - 1]
        data = f"fixture {index}".encode()
        return RequestAttachment(
            index=index,
            kind=source.kind,
            ext=source.ext,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            data=data,
            positions=(),
            note=request.residence,
        )

    monkeypatch.setattr(
        bob_client.BobClient, "attachment_export_available", lambda self: True
    )
    monkeypatch.setattr(bob_client.BobClient, "request_attachment", export)
    monkeypatch.setattr(
        bob_client.BobClient,
        "request_for_task",
        lambda self, locator: request,
    )
    project = SaseProject(key="k", name="project", aliases=(), raw={})
    monkeypatch.setattr(sase_client.SaseClient, "projects", lambda self: (project,))
    monkeypatch.setattr(sase_client.SaseClient, "repos", lambda self: ())


@pytest.mark.usefixtures("use_config")
def test_run_mirror_text_preview(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_mirror_clients(monkeypatch, _request())
    code = main(["mirror", "project.md#^item"], prog="sase bob")
    assert code == 0
    out = capsys.readouterr().out
    assert "mirror_digest" in out
    assert "stored_digest  none" in out
    assert "Attachments:" in out and "Parity:" in out
    assert "image-1.png" in out
    assert "Holds: none" in out
    assert "rows:" in out and "rendered" in out
    assert "[[" not in out
    assert "/vault" not in out
    assert "private.md" not in out


@pytest.mark.usefixtures("use_config")
def test_run_mirror_json_preview_has_no_vault_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_mirror_clients(monkeypatch, _request())
    code = main(["mirror", "project.md#^item", "-f", "json"], prog="sase bob")
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["command"] == "mirror" and data["ok"] is True
    assert data["stored_mirror_digest"] is None
    assert data["mirror_digest"] == mirror_digest(
        render_task_mirror(_request(), MirrorPolicy.bead),
        {
            "image-1.png": hashlib.sha256(b"fixture 1").hexdigest(),
            "image-2.jpg": hashlib.sha256(b"fixture 2").hexdigest(),
        },
    )
    # The same text in the shape that a bead's section has.
    first, *sections = data["parts"]
    assert set(first) == {"text"}
    assert [part["heading"] for part in sections] == [
        "Requirements",
        "Retired requirements",
        "Notes",
        "What to verify",
    ]
    shown = [f"{part['heading']}:\n{part['text']}" for part in sections]
    assert "\n\n".join([first["text"], *shown]) == data["render"]
    assert data["holds"] == []
    assert data["parity"]["rows"], "every row must be accounted for"
    assert data["attachments"], "planned attachments must be listed"
    for entry in data["attachments"]:
        assert set(entry) == {"label", "kind", "size_bytes", "audience"}
        assert entry["audience"] in ("public", "private", "unknown")
    blob = json.dumps(data)
    assert "[[" not in blob
    assert "/vault" not in blob
    assert "private.md" not in blob
    assert "secret.md" not in blob


def _mirror(
    capsys: pytest.CaptureFixture[str], locator: str = "project.md#^item"
) -> tuple[str, dict[str, Any]]:
    """What ``sase bob mirror`` prints as text, and as JSON."""
    assert main(["mirror", locator], prog="sase bob") == 0
    text = capsys.readouterr().out
    assert main(["mirror", locator, "-f", "json"], prog="sase bob") == 0
    return text, json.loads(capsys.readouterr().out)


@pytest.mark.usefixtures("use_config")
def test_run_mirror_prints_the_exact_instructions_section(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_mirror_clients(monkeypatch, _instructed(project=None, dev=None))
    text, data = _mirror(capsys)
    assert "\nInstructions: none\n" in text and "⚠" not in text
    assert data["agent_instructions"] == {"text": None, "warnings": []}

    request = _instructed(project=told("Keep it small."), dev=told("Run #plan first."))
    _install_mirror_clients(monkeypatch, request)
    text, instructed = _mirror(capsys)
    section = "From dev:\n- Run #plan first.\n\nFrom project:\n- Keep it small."
    assert section == render_instructions(request, MirrorPolicy.bead)
    assert f"\nInstructions:\n{section}\n\nLinked Tasks:\n" in text
    assert instructed["agent_instructions"] == {"text": section, "warnings": []}
    # Parent notes never move the digest, the render, or the schema version.
    for key in ("mirror_digest", "render", "schema_version"):
        assert instructed[key] == data[key]


@pytest.mark.usefixtures("use_config")
@pytest.mark.parametrize("extra", [0, 1])
def test_run_mirror_warns_only_past_the_length_limit(
    extra: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    size = INSTRUCTIONS_WARN_CHARS - len("From dev:\n- ") + extra
    _install_mirror_clients(monkeypatch, _instructed(dev=told("x" * size)))
    text, data = _mirror(capsys)
    assert len(data["agent_instructions"]["text"]) == INSTRUCTIONS_WARN_CHARS + extra
    warning = (
        "1,001 characters of instructions go to every agent on this task "
        "· aim for 1,000 or fewer"
    )
    assert data["agent_instructions"]["warnings"] == [warning] * extra
    assert text.count(f"⚠ {warning}\n") == extra


@pytest.mark.parametrize("private", [False, True])
def test_run_mirror_reports_an_unreadable_note_and_keeps_the_others(
    private: bool,
    use_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    use_config({"private_sources": ["Dev"] if private else []})
    request = _instructed(project=told("Keep it small."), dev=untellable())
    _install_mirror_clients(monkeypatch, request)
    text, data = _mirror(capsys)
    # A private chain names no note, in the headings or in the warning.
    named = "a note above this task" if private else "dev"
    warning = f"agent_instructions on {named} cannot be read: {CUT_SHORT}"
    kept = "- Keep it small." if private else "From project:\n- Keep it small."
    assert data["agent_instructions"] == {"text": kept, "warnings": [warning]}
    assert f"\nInstructions:\n{kept}\n⚠ {warning}\n" in text


@pytest.mark.usefixtures("use_config")
def test_run_mirror_does_not_report_a_partial_digest_on_export_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from bob_sase.bob_client import BobClient
    from bob_sase.errors import BobContractError

    _install_mirror_clients(monkeypatch, _request())

    def fail(*args: Any, **kwargs: Any) -> None:
        raise BobContractError("img/private.png changed")

    monkeypatch.setattr(BobClient, "request_attachment", fail)
    assert main(["mirror", "project.md#^item", "-f", "json"], prog="sase bob") != 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["error"]["code"] == "mirror_unavailable"
    assert (
        "mirror_digest" not in data and "private.png" not in captured.out + captured.err
    )


@pytest.mark.usefixtures("use_config")
def test_run_mirror_stale_bob_holds_media_capability(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_mirror_clients(monkeypatch, _stale_request())
    code = main(["mirror", "project.md#^item", "-f", "json"], prog="sase bob")
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["holds"] == [
        {
            "code": "media_capability",
            "message": ("update bob-cli and sase-bob to read the full task snapshot"),
        }
    ]
    assert data["render"] == ""
    assert data["attachments"] == []
    assert all(state == "held" for state in data["parity"]["rows"].values()), (
        "a stale snapshot holds every row instead of dropping it"
    )


# --------------------------------------------------------------------------- #
# Privacy sweep across the mirror surfaces
# --------------------------------------------------------------------------- #


def _preview_world(monkeypatch: pytest.MonkeyPatch, world: LinkWorld) -> None:
    """Preview the world's own task, whose bead store is private."""
    from bob_sase import commands
    from bob_sase.bob_client import BobClient
    from bob_sase.visibility import StoreVisibility

    _install_mirror_clients(monkeypatch, world.request())
    monkeypatch.setattr(
        BobClient, "request_for_task", lambda self, at: world.vault.request_for_task(at)
    )
    monkeypatch.setattr(
        BobClient, "list_agents", lambda self: world.vault.list_agents()
    )
    private = StoreVisibility("o/r", "private", "gh")
    for read in ("for_project_mode", "for_stores"):
        monkeypatch.setattr(
            commands.VisibilityResolver, read, lambda *_a, **_k: private
        )


@pytest.mark.usefixtures("use_config")
def test_run_mirror_lists_the_files_it_would_upload(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from bob_sase import store
    from bob_sase.linked_copies import COPY_INTRO

    def upload(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a preview uploads nothing")

    for name in ("host_uploader_for", "agent_uploader_for", "with_linked_copies"):
        monkeypatch.setattr(store, name, upload)
    world = LinkWorld(project="project")
    notes = [{"text": "Start with the roses.", "depth": 1}]
    peers = [world.peer("beds", notes=notes), world.peer("bare")]
    world.link(*(("links", world.vault.target(peer)) for peer in peers))
    _preview_world(monkeypatch, world)
    text, data = _mirror(capsys, "work.md#^ship")
    (file,) = data["linked_tasks"]["files"]
    size = file.pop("size_bytes")
    body = file.pop("text")
    assert body.startswith(COPY_INTRO) and "Start with the roses." in body
    assert size == len(body.encode())
    assert file == {"name": "linked-beds.md", "audience": "private"}
    assert (
        "  ready · snapshot: linked-beds.md\n\n"
        "this task — links to → “The bare task”\n  ready\n\n"
        "Linked Task Files:\n"
        f"  linked-beds.md · {size} bytes · private\n{body}\n"
        "Attachments: none\n"
    ) in text


@pytest.mark.usefixtures("use_config")
@pytest.mark.parametrize("listing", ["one bead", "failing"])
def test_run_mirror_names_a_linked_bead(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], listing: str
) -> None:
    """The preview needs no ledger row to name the bead another machine claimed."""
    from bob_sase.bob_client import BobClient
    from bob_sase.errors import BobCommandError
    from bob_sase.models import AgentList

    world = LinkWorld(project="project")
    peer = world.peer(bead="project-7")
    world.link(text=[world.vault.target(peer, "the peer")])
    _preview_world(monkeypatch, world)

    def agents(_client: Any) -> AgentList:
        raise BobCommandError(["agents", "list"], 1, "", "boom")

    if listing == "failing":
        monkeypatch.setattr(BobClient, "list_agents", agents)
    text, data = _mirror(capsys, "work.md#^ship")
    named = listing == "one bead"
    assert "the peer" in text
    assert ("the peer (bead:project-7)" in text) is named
    section = (
        "Other tasks, for context. They are not part of this one.\n\n"
        "this task — mentions → “The peer task”\n  ready"
        + (" · bead:project-7" if named else "")
    )
    assert f"\n\nLinked Tasks:\n{section}\n\nAttachments:" in text
    assert data["linked_tasks"] == {
        "text": section,
        "private": 0,
        "unreadable": 0,
        "over_limit": 0,
        "files": [],
    }

    world.link()
    _install_mirror_clients(monkeypatch, world.request())
    text, data = _mirror(capsys, "work.md#^ship")
    assert "\nLinked Tasks: none\n" in text and data["linked_tasks"]["text"] is None


def test_mirror_surfaces_carry_no_vault_syntax_paths_or_private_names() -> None:
    render = render_task_mirror(_request(), MirrorPolicy.bead)
    quoted = bead_description(render)
    assert not leaks_links(quoted)
    assert "/vault" not in quoted
    assert "private.md" not in quoted
    assert "secret.md" not in quoted
    # The locator header ("Task: … · in …") is intentional; a bare "·" row
    # (the old fail-open placeholder) must never appear.
    assert "\n- ·" not in quoted
    assert "\n·\n" not in quoted


@pytest.mark.usefixtures("use_config")
def test_further_links_change_the_file_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from fakes.fake_vault import link_mirror

    world = LinkWorld(project="project")
    root = world.peer("root")
    world.link(text=[world.vault.target(root)])
    _preview_world(monkeypatch, world)
    _, before = _mirror(capsys, "work.md#^ship")
    far = world.peer("dig", notes=[{"text": "Use a shovel.", "depth": 1}])
    link_mirror(root, ("depends-on", world.vault.target(far)))
    text, after = _mirror(capsys, "work.md#^ship")
    assert before["mirror_digest"] == after["mirror_digest"]
    assert before["render"] == after["render"]
    assert not before["linked_tasks"]["files"]
    (file,) = after["linked_tasks"]["files"]
    assert "§1 · The dig task" in file["text"] and file["text"] in text
    assert "shovel" in file["text"] and "dig" not in after["linked_tasks"]["text"]


@pytest.mark.usefixtures("use_config")
def test_mirror_confirms_only_another_agents_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fake_sase: Any
) -> None:
    from bob_sase.sase_client import SaseClient
    from fakes.reports import FACTS, PATH, linked, note, repo

    world = LinkWorld(project="project")
    world.holder.links.append("agents/2026/project-9")
    world.vault.claimed_elsewhere("project-9", "private")
    world.link(text=[note(), note("dale", agent="research.project-9.final")])
    _preview_world(monkeypatch, world)
    monkeypatch.setattr(SaseClient, "repos", lambda self: (repo(), repo("dale")))
    monkeypatch.setattr("bob_sase.enforcement.detect_project_read", lambda: True)
    item = f"atlas research:{PATH}"
    fake_sase.respond(["artifact", "resolve"], json_data=linked([item]))
    text, data = _mirror(capsys, "work.md#^ship")
    assert FACTS in text and FACTS in data["linked_tasks"]["text"]
    assert data["linked_tasks"]["text"].count("report in") == 1
    assert [args[8:] for args in fake_sase.argvs()] == [[item], [item]]


@pytest.mark.usefixtures("use_config")
@pytest.mark.parametrize("moved", [True, False])
def test_run_mirror_shows_no_digest_of_an_archived_task_with_this_id(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], moved: bool
) -> None:
    from bob_sase.bob_client import BobClient
    from bob_sase.ledger import open_ledger
    from fakes.reservation import reserve

    world = LinkWorld(project="project")
    _preview_world(monkeypatch, world)
    monkeypatch.setattr(
        BobClient, "show_agent", lambda self, stem: world.vault.show_agent(stem)
    )
    with open_ledger() as ledger:
        run = reserve(ledger, "work.md#^ship")
        ledger.transition(
            run.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id="project-1"
        )
        ledger.record_mirror_digest(run.request_id, "d" * 64)
    if moved:
        old = world.peer("old", bead="project-1", path="done/work_done.md")
        world.vault.claims["project-1"] |= {
            "request": run.request_id,
            "task": world.vault.locator("done/work_done.md", old),
        }
    _text, data = _mirror(capsys, "work.md#^ship")
    assert data["stored_mirror_digest"] == (None if moved else "d" * 64)
