"""Golden text plus an independent accounting of every reported row and target."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase.draft import bead_description, leaks_links
from bob_sase.mirror import (
    RENDERER_VERSION,
    MirrorPolicy,
    MirrorRender,
    mirror_digest,
    render_instructions,
    render_task_mirror,
    short_title,
)
from bob_sase.models import AgentRequest, Report
from bob_sase.prompt import snapshot_text
from bob_sase.scan import unreadable_instruction_refusals
from fakes.fake_bob import fixture_json
from fakes.fake_vault import told, untellable
from fakes.reports import FACTS, TITLE, report

HEADER = "Task: project.md#^item · in project"


def _request(name: str = "task", **updates: Any) -> AgentRequest:
    data = fixture_json(f"mirror_{name}.json")
    data["snapshot"].update(updates)
    return AgentRequest.from_json(data, schema_version=2)


def test_flicker_is_a_video_hold_not_an_empty_note() -> None:
    request = _request("flicker")
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.holds == ()
    assert mirror.text == (f"Fix main deck flicker!\n{HEADER}\n\nNotes:\n- video-1.mp4")
    assert mirror.parity.rows == {"r1": "rendered"}
    assert mirror.parity.attachments == {1: "rendered"}
    quoted = bead_description(mirror)
    assert HEADER in quoted
    assert "video-1.mp4" in quoted
    assert "private.mp4" not in quoted
    assert not leaks_links(quoted)
    prompt = snapshot_text(request, Path("/vault"))
    assert "Notes:\n- video-1.mp4" in prompt
    assert "video-1.mp4: /vault/vid/private.mp4" in prompt


def test_task_mirror_golden_and_local_context() -> None:
    request = _request()
    mirror = render_task_mirror(request, MirrorPolicy.bead, private_sources={"private"})
    assert mirror.holds == ()
    assert mirror.text == (
        "Fix sase-bob integration so bob beads are full mirrors of the Obsidian task!"
        " image-1.png\n"
        f"{HEADER}\n"
        "Type: dev · Priority: high · Created: 2026-12-20 · Scheduled: 2026-12-21"
        " · Start: 2026-12-22 · Due: 2026-12-23 · Tags: #work #release\n\n"
        "Requirements:\n"
        "1. [ ] Keep attachments image-1.png +2026-12-20 10:18\n"
        "  - 2026-12-20 10:19 · Bryan — Publish automatically, without a gate."
        " Include claims too.\n"
        "  1.1. [ ] Check retry behavior\n\n"
        "Retired requirements:\n"
        "2. [dropped] Private only\n\n"
        "Notes:\n"
        "- Subtask [next]: Check links\n"
        "- See [private link] for details web <https://private.example>\n"
        "- [remote media withheld] [embedded note withheld]\n\n"
        "What to verify:\n"
        "- [x] First draft image-2.jpg\n"
        "- [ ] Redo image-1.png\n"
        "````sh\n  echo '```'\n  echo '$(inert)'\n````"
    )
    quoted = bead_description(mirror)
    assert f"`````text\n{mirror.text}\n`````" in quoted
    assert not leaks_links(quoted)
    assert "secret" not in quoted
    assert "private.md" not in quoted
    assert "private" not in repr(mirror)
    local = snapshot_text(request, Path("/vault"))
    assert "secret (private.md#^other)" in local
    assert "project.md#^private" in local
    assert "image-1.png: /vault/img/private.png" in local
    assert "vault/secret.md" not in local
    assert HEADER not in local
    # The local prompt has the same sections.
    assert "\n\nWhat to verify:\n- [x] First draft image-2.jpg\n" in local


def test_a_drawer_is_a_section_beside_requirements() -> None:
    request = _capable(
        title_parts=[_text("Line up the badges")],
        metadata={"created": "2026-12-26", "tags": []},
        rows=_placed(
            _row("req", _text("Move the chip"), state="pending", path="1", req_n=1),
            _row("drawer", _text("Notes"), name="Notes"),
            _row("note", _text("Think hard about the layout"), depth=2),
            _row("drawer", _text("The Goal"), name="The Goal"),
            _row("note", _text("All of the badges have one color"), depth=2),
            _row("note", _text("They fit on one line"), depth=2),
        ),
    )
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.text == (
        f"Line up the badges\n{HEADER}\nCreated: 2026-12-26\n\n"
        "Requirements:\n"
        "1. [ ] Move the chip\n\n"
        "Notes:\n"
        "- Think hard about the layout\n\n"
        "The Goal:\n"
        "- All of the badges have one color\n"
        "- They fit on one line"
    )
    assert [part.to_json() for part in mirror.parts] == [
        {"text": f"Line up the badges\n{HEADER}\nCreated: 2026-12-26"},
        {"heading": "Requirements", "text": "1. [ ] Move the chip"},
        {"heading": "Notes", "text": "- Think hard about the layout"},
        {
            "heading": "The Goal",
            "text": "- All of the badges have one color\n- They fit on one line",
        },
    ]
    assert mirror.parity.rows == {f"r{n}": "rendered" for n in range(1, 7)}
    # The parts say nothing that the text does not, and no words reach a log.
    assert mirror_digest(mirror) == mirror_digest(replace(mirror, parts=()))
    assert "Goal" not in repr(mirror) and "badges" not in repr(mirror)


def test_a_drawers_title_gets_the_protection_of_any_row() -> None:
    """Its key is made of the raw title, so that one never shows."""
    secret = _to("Diary", chain_stems=["journal"], stem="diary", path="diary.md")
    request = _capable(
        rows=_placed(
            _row("drawer", _text("See "), secret, name="See [[diary|Diary]]"),
            {"role": "drawer", "depth": 1, "name": "Ask [[diary]]"},
            _row("drawer", _text("Read diary.md"), name="Read diary.md"),
            _row("drawer", _text("[[Notes]]"), name="[[Notes]]"),
        )
    )
    mirror = render_task_mirror(request, MirrorPolicy.bead, private_sources=["journal"])
    assert [part.heading for part in mirror.parts] == [
        None,
        "See [private link]",
        "Ask [link withheld]",
        "Read [path withheld]",
        "[link withheld]",
    ]
    assert mirror.parity.rows == {
        "r1": "rendered",
        "r2": "placeholdered",
        "r3": "placeholdered",
        "r4": "placeholdered",
    }
    assert "diary" not in (mirror.text + repr(mirror)).casefold()
    assert not leaks_links(mirror.text)


def test_a_drawer_without_a_title_holds_the_mirror() -> None:
    request = _capable(rows=_placed({"role": "drawer", "depth": 1}))
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.holds == ("media_capability",)
    assert mirror.parity.rows == {"r1": "held"}


def test_parity_oracle_for_every_role_part_and_kind() -> None:
    data = fixture_json("mirror_task.json")
    snapshot = data["snapshot"]
    rows, attachments = snapshot["rows"], snapshot["attachments"]
    for kind, ext in (
        ("video", "mov"),
        ("audio", "mp3"),
        ("pdf", "pdf"),
        ("text", "md"),
        ("file", "zip"),
    ):
        n = len(attachments) + 1
        row_id = f"r{len(rows) + 1}"
        rows.append(
            {
                "id": row_id,
                "role": "note",
                "parent": None,
                "depth": 1,
                "parts": [{"t": "embed", "attachment": n}],
            }
        )
        attachments.append(
            {
                "n": n,
                "kind": kind,
                "ext": ext,
                "status": "unsupported" if kind == "file" else "resolved",
                "path": f"file/private.{ext}",
                "owners": [row_id],
            }
        )
    request = AgentRequest.from_json(data, schema_version=2)
    assert request.mirror_capable
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.holds == ("attachment_unsupported",)
    assert mirror.parity.rows == {
        row["id"]: ("placeholdered" if i == 12 else "held" if i == 17 else "rendered")
        for i, row in enumerate(rows, 1)
    }
    assert mirror.parity.attachments == {
        a["n"]: (
            "placeholdered"
            if a["n"] in {3, 4}
            else "held"
            if a["kind"] == "file"
            else "rendered"
        )
        for a in attachments
    }
    assert [a.label for a in mirror.attachments] == [
        "image-1.png",
        "image-2.jpg",
        "video-1.mov",
        "audio-1.mp3",
        "pdf-1.pdf",
        "text-1.md",
    ]
    for label in ("video-1.mov", "audio-1.mp3", "pdf-1.pdf", "text-1.md", "file-1.zip"):
        assert f"- {label}" in mirror.text
    assert "- ·" not in mirror.text


@pytest.mark.parametrize("field", ["title_parts", "rows", "attachments", "metadata"])
def test_legacy_or_incomplete_snapshot_holds(field: str) -> None:
    data = fixture_json("mirror_task.json")
    del data["snapshot"][field]
    request = AgentRequest.from_json(data)
    assert not request.mirror_capable
    assert render_task_mirror(request, MirrorPolicy.bead).holds == ("media_capability",)
    assert (
        snapshot_text(request, Path("/vault")) == "(task mirror held: media_capability)"
    )


@pytest.mark.parametrize(
    "path",
    [
        ("title_parts", 0, "t"),
        ("rows", 0, "role"),
        ("rows", 0, "state"),
        ("rows", 0, "parts", 0, "t"),
        ("rows", 10, "parts", 1, "target", "kind"),
        ("attachments", 0, "kind"),
        ("attachments", 0, "status"),
    ],
)
def test_unknown_discriminator_is_a_request_local_hold(path: tuple[Any, ...]) -> None:
    data = fixture_json("mirror_task.json")
    obj = data["snapshot"]
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = "future"
    request = AgentRequest.from_json(data)
    assert not request.mirror_capable
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.holds == ("media_capability",)
    assert set(mirror.parity.rows.values()) == {"held"}
    assert set(mirror.parity.attachments.values()) == {"held"}


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("missing", "attachment_not_found"),
        ("ambiguous", "attachment_not_found"),
        ("too_large", "attachment_too_large"),
        ("unsupported", "attachment_unsupported"),
    ],
)
def test_attachment_status_never_exposes_a_path(status: str, reason: str) -> None:
    data = fixture_json("mirror_task.json")
    data["snapshot"]["attachments"][0]["status"] = status
    mirror = render_task_mirror(AgentRequest.from_json(data), MirrorPolicy.bead)
    assert mirror.holds == (reason,)
    assert mirror.parity.attachments[1] == "held"
    assert mirror.parity.rows["r1"] == "held"
    assert "private.png" not in mirror.text


@pytest.mark.parametrize("state", ["met", "moot", "dropped", "carried", "excluded"])
def test_retired_branch_includes_owned_notes_only_in_history(state: str) -> None:
    data = fixture_json("mirror_task.json")
    data["snapshot"]["rows"][0]["state"] = state
    mirror = render_task_mirror(AgentRequest.from_json(data), MirrorPolicy.bead)
    active, history = mirror.text.split("Retired requirements:")
    assert "Keep attachments" not in active and "Publish automatically" not in active
    assert f"1. [{state}] Keep attachments" in history
    assert "Publish automatically" in history


def test_empty_note_and_inconsistent_references_never_pass() -> None:
    for change in (
        {"parts": []},
        {"parts": [{"t": "embed", "attachment": 2}]},
        {"parent": "r9"},
        {"id": "r99"},
    ):
        data = fixture_json("mirror_flicker.json")
        data["snapshot"]["rows"][0].update(change)
        mirror = render_task_mirror(AgentRequest.from_json(data), MirrorPolicy.bead)
        assert "media_capability" in mirror.holds
        assert "- ·" not in mirror.text


def test_literal_paths_are_withheld_without_swallowing_generated_labels() -> None:
    data = fixture_json("mirror_task.json")
    snapshot = data["snapshot"]
    snapshot["images"][0] = snapshot["attachments"][0]["path"] = "image-1.png"
    snapshot["rows"][8]["text"] = "cat image-1.png\n[[private.md]]"
    snapshot["rows"][10]["parts"][0]["text"] = "Open private.md"
    request = AgentRequest.from_json(data)
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert not mirror.holds
    assert "Keep attachments image-1.png" in mirror.text
    assert "cat [path withheld]" in mirror.text
    assert "Open [path withheld]" in mirror.text
    assert "[link withheld]" in mirror.text
    assert mirror.parity.rows["r9"] == "placeholdered"
    assert "private.md" not in mirror.text
    assert "[[private.md]]" in snapshot_text(request, Path("/vault"))


def test_no_legacy_index_guess_from_an_image_basename() -> None:
    request = _request(images=["elsewhere/private.png", "img/other.jpg"])
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert not mirror.holds
    by_n = {item.source.n: item for item in mirror.attachments}
    assert by_n[1].label == "image-1.png"
    assert by_n[1].image_index is None
    assert by_n[2].image_index == 2


def test_malformed_new_fields_do_not_raise_or_leak_into_a_scan() -> None:
    request = _request(metadata={"tags": ["secret", 99]})
    assert not request.mirror_capable
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.holds == ("media_capability",)
    assert not mirror.text


def _capable(**snapshot: Any) -> AgentRequest:
    data = fixture_json("mirror_flicker.json")
    data["snapshot"] = {
        "title": snapshot.get("title", "Create it!"),
        "title_parts": snapshot.get(
            "title_parts", [{"t": "text", "text": "Create it!"}]
        ),
        "rows": snapshot.get("rows", []),
        "attachments": snapshot.get("attachments", []),
        "images": snapshot.get("images", []),
        "metadata": snapshot.get("metadata", {"tags": []}),
        "reqs": [],
        "notes": [],
        "relations": snapshot.get("relations", []),
    }
    if "parent_chain" in snapshot:
        data["parent_chain"] = snapshot["parent_chain"]
    return AgentRequest.from_json(data, schema_version=2)


def _row(role: str, *parts: Any, depth: int = 1, **fields: Any) -> dict[str, Any]:
    return {"role": role, "depth": depth, "parts": list(parts), **fields}


def _placed(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    """``rows`` with IDs, each under the nearest one above it that is less deep."""
    placed: list[dict[str, Any]] = []
    above: list[tuple[int, str]] = []
    for n, item in enumerate(rows, 1):
        above = [entry for entry in above if entry[0] < item["depth"]]
        placed.append(item | {"id": f"r{n}", "parent": above[-1][1] if above else None})
        above.append((item["depth"], f"r{n}"))
    return placed


def _link_target(**fields: Any) -> dict[str, Any]:
    target = {
        "kind": "note",
        "chain_stems": [],
        "agent_stems": [],
        "mail": False,
    }
    target.update(fields)
    return target


def test_surgical_keeps_wikilink_display() -> None:
    request = _capable(
        title="Create sase_podcasts project!",
        title_parts=[
            {"t": "text", "text": "Create "},
            {
                "t": "link",
                "display": "sase_podcasts",
                "target": _link_target(kind="note", stem="sase_podcasts"),
            },
            {"t": "text", "text": " project!"},
        ],
    )
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.text.split("\n", 1)[0] == "Create sase_podcasts project!"
    assert HEADER in mirror.text
    assert "[[" not in mirror.text
    assert not leaks_links(bead_description(mirror))


def _peer(display: str, **fields: Any) -> dict[str, Any]:
    """An inline link to one task inside the note ``bob``."""
    target = {
        "kind": "task",
        "stem": "bob",
        "fragment_kind": "block",
        "locator": "bob.md#^synthetic-peer",
        "title": "Raw peer title",
        "lane": "next",
        "chain_stems": ["bob", "dev"],
    }
    return {
        "t": "link",
        "display": display,
        "target": _link_target(**(target | fields)),
    }


PEER = "bob.md#^synthetic-peer"


@pytest.mark.parametrize(
    ("link", "beads", "titles", "shown"),
    [
        # Bob labels a link without an alias with its note's name.
        (_peer("bob"), {}, {}, "bob"),
        (_peer("bob"), {PEER: "k3"}, {}, "bob (bead:k3)"),
        (_peer("bob"), {}, {PEER: "Ship it"}, "“Ship it”"),
        (_peer(" bob "), {PEER: "k3"}, {PEER: "Ship it"}, "“Ship it” (bead:k3)"),
        (_peer(""), {}, {PEER: "Ship it"}, "“Ship it”"),
        (_peer(""), {}, {}, "bob"),
        # Words Bryan wrote win over the title.
        (_peer("the peer"), {PEER: "k3"}, {PEER: "Ship it"}, "the peer (bead:k3)"),
        # Only a locator the finder cleared names a bead or a title.
        (_peer("bob", agent_stems=["k3"]), {"k3": "k3"}, {"bob": "No"}, "bob"),
        (_peer("bob", kind="note"), {PEER: "k3"}, {PEER: "No"}, "bob"),
        (_peer("bob", kind="missing"), {PEER: "k3"}, {PEER: "No"}, "bob"),
        (_peer("bob", mail=True), {PEER: "k3"}, {PEER: "No"}, "[private link]"),
        (
            _peer("bob", chain_stems=["Journal"]),
            {PEER: "k3"},
            {PEER: "No"},
            "[private link]",
        ),
    ],
)
def test_a_link_to_a_task_shows_its_title_only_in_place_of_a_note_name(
    link: dict[str, Any], beads: dict[str, str], titles: dict[str, str], shown: str
) -> None:
    request = _capable(title_parts=[_text("After "), link, _text(", rest")])
    plain = render_task_mirror(request, MirrorPolicy.bead, private_sources={"journal"})
    mirror = render_task_mirror(
        request,
        MirrorPolicy.bead,
        private_sources={"journal"},
        bound_beads=beads,
        linked_titles=titles,
    )
    assert mirror.text.split("\n", 1)[0] == f"After {shown}, rest"
    assert "Raw peer title" not in mirror.text
    assert not leaks_links(bead_description(mirror))
    # Another task never moves this one's digest.
    assert mirror_digest(mirror) == mirror_digest(plain)


def test_a_title_that_would_make_a_raw_link_is_not_used() -> None:
    """Neither half is a link. Together they would stop all intake."""
    request = _capable(title_parts=[_peer("bob"), _text("](notes.md)")])
    titles = {PEER: "Tidy [x"}
    mirror = render_task_mirror(request, MirrorPolicy.bead, linked_titles=titles)
    assert mirror.text.startswith("bob](notes.md)\n")
    assert not leaks_links(mirror.text)


def test_managed_lines_stay_out_of_the_mirror() -> None:
    peer = _peer("Peer")
    relations = [
        {
            "kind": kind,
            "origin": "authored" if kind in {"depends-on", "links"} else "generated",
            "targets": [{"display": "Peer", **peer["target"]}],
        }
        for kind in ("depends-on", "blocks", "links", "linked-from")
    ]
    mirror = render_task_mirror(
        _capable(relations=relations),
        MirrorPolicy.bead,
        bound_beads={PEER: "k3"},
        linked_titles={PEER: "Ship it"},
    )
    assert mirror.holds == ()
    assert mirror == replace(
        render_task_mirror(_capable(), MirrorPolicy.bead), plain_text=mirror.text
    )


def test_surgical_private_source_link_and_omitted_locator_header() -> None:
    request = _capable(
        title_parts=[
            {"t": "text", "text": "See "},
            {
                "t": "link",
                "display": "journal",
                "target": _link_target(
                    kind="note", stem="journal", chain_stems=["journal"]
                ),
            },
        ],
        parent_chain=[
            {
                "stem": "journal",
                "kind": "area",
                "project_name_aliases": [],
                "sase_project": None,
            }
        ],
    )
    mirror = render_task_mirror(request, MirrorPolicy.bead, private_sources={"Journal"})
    assert mirror.text.split("\n", 1)[0] == "See [private link]"
    assert "Task:" not in mirror.text
    assert "journal" not in mirror.text


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("https://example.com/x", True),
        ("https://example.com/x?q=1", True),
        ("https://user:pass@example.com/x", False),
        ("https://127.0.0.1/x", False),
        ("https://[::1]/x", False),
        ("https://localhost/x", False),
        ("https://box.local/x", False),
        ("https://host.ts.net/x", False),
        ("https://example.com/x?token=1", False),
        ("http://example.com/x", False),
        ("mailto:a@example.com", False),
        ("file:///etc/passwd", False),
        ("obsidian://open?file=x", False),
    ],
)
def test_surgical_url_classes(url: str, kept: bool) -> None:
    request = _capable(
        rows=[
            {
                "id": "r1",
                "parent": None,
                "depth": 1,
                "role": "note",
                "parts": [{"t": "url", "display": "web", "url": url}],
            }
        ]
    )
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    if kept:
        assert f"web <{url}>" in mirror.text
        assert "[link withheld]" not in mirror.text
    else:
        assert "web [link withheld]" in mirror.text
        assert url not in mirror.text


def test_surgical_empty_https_display_is_an_autolink() -> None:
    request = _capable(
        rows=[
            {
                "id": "r1",
                "parent": None,
                "depth": 1,
                "role": "note",
                "parts": [{"t": "url", "display": "", "url": "https://example.com"}],
            }
        ]
    )
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert "- <https://example.com>" in mirror.text
    assert not leaks_links(bead_description(mirror))


@pytest.mark.parametrize(
    ("kind", "display", "extra", "expected"),
    [
        ("task", "Prep", {}, "Prep"),
        ("note", "Area", {}, "Area"),
        ("missing", "absent", {}, "absent"),
        ("ambiguous", "dup", {}, "dup"),
        ("task", "Mail", {"mail": True}, "[private link]"),
    ],
)
def test_surgical_target_classes(
    kind: str, display: str, extra: dict[str, Any], expected: str
) -> None:
    request = _capable(
        rows=[
            {
                "id": "r1",
                "parent": None,
                "depth": 1,
                "role": "note",
                "parts": [
                    {
                        "t": "link",
                        "display": display,
                        "target": _link_target(kind=kind, **extra),
                    }
                ],
            }
        ]
    )
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert f"- {expected}" in mirror.text


@pytest.mark.parametrize("kind", ["note", "task", "missing", "ambiguous"])
def test_a_mail_link_is_hidden_from_beads_and_local_prompts(kind: str) -> None:
    def link(display: str, **target: Any) -> dict[str, Any]:
        return {
            "t": "link",
            "display": display,
            "target": _link_target(kind=kind, **target),
        }

    request = _capable(
        title_parts=[
            {"t": "text", "text": "Answer "},
            link("SUBJECT", mail=True, path="mail/SUBJECT.md", locator="mail/S.md#^x"),
            {"t": "text", "text": " and "},
            link("Garden", path="garden.md"),
        ]
    )
    bead = render_task_mirror(request, MirrorPolicy.bead).text
    local = snapshot_text(request, Path("/vault"))
    assert bead.startswith("Answer [private link] and Garden\n")
    assert local.startswith("Answer [private link] and Garden (garden.md)")
    assert "SUBJECT" not in bead + local and "mail/" not in bead + local


def test_unknown_relation_kind_holds_the_mirror() -> None:
    request = _request(
        relations=[
            {
                "kind": "mentions",
                "origin": "authored",
                "targets": [{"display": "x", **_link_target()}],
            }
        ]
    )
    assert not request.mirror_capable
    assert render_task_mirror(request, MirrorPolicy.bead).holds == ("media_capability",)


def test_older_snapshots_without_relations_stay_capable() -> None:
    data = fixture_json("mirror_task.json")
    assert "relations" not in data["snapshot"]
    request = AgentRequest.from_json(data, schema_version=2)
    assert request.mirror_capable
    assert request.snapshot.relations is None


@pytest.mark.parametrize(
    ("text", "leaks"),
    [
        ("see [[secret-note]]", True),
        ("see ![[img/a.png]]", True),
        ("see [docs](obsidian://open)", True),
        ("see [docs](http://example.com)", True),
        ("mailto:a@example.com", True),
        ("file:///tmp/x", True),
        ("obsidian://open", True),
        ("see [docs](https://example.com/x)", False),
        ("see [bead](bead:k3)", False),
        ("see docs <https://example.com/x>", False),
        ("Prepare (bead:k3)", False),
        (HEADER, False),
        ("see tmp/not-an-image.png", False),
        ("[private link]", False),
        ("web [link withheld]", False),
    ],
)
def test_harvest_leak_trips_on_forbidden_forms_only(text: str, leaks: bool) -> None:
    assert leaks_links(text) is leaks


# --------------------------------------------------------------------------- #
# Inherited instructions
# --------------------------------------------------------------------------- #


def _under(*notes: tuple[str, Any], **snapshot: Any) -> AgentRequest:
    """A task whose chain is ``notes``, residence first, as bob sends it."""
    chain = [
        {"stem": stem, "path": f"areas/{stem}.md", "kind": "area"}
        | ({} if value is None else {"agent_instructions": value})
        for stem, value in notes
    ]
    return _capable(parent_chain=chain, **snapshot)


def _text(text: str) -> dict[str, Any]:
    return {"t": "text", "text": text}


def _to(display: str, **target: Any) -> dict[str, Any]:
    return {"t": "link", "display": display, "target": _link_target(**target)}


@pytest.mark.parametrize("policy", list(MirrorPolicy))
def test_instructions_name_each_note_broadest_first(policy: MirrorPolicy) -> None:
    request = _under(
        ("notebook", None),
        ("sase_bob", told("Explore the repos first.", "Keep it small.")),
        ("sase", untellable()),
        ("dev", told("Check the relevant tests first.")),
        ("root", None),
    )
    assert render_instructions(request, policy) == (
        "From dev:\n"
        "- Check the relevant tests first.\n"
        "\n"
        "From sase_bob:\n"
        "- Explore the repos first.\n"
        "- Keep it small."
    )


@pytest.mark.parametrize("notes", [(), (("dev", None),), (("dev", untellable()),)])
def test_nothing_to_follow_renders_nothing(notes: Any) -> None:
    assert render_instructions(_under(*notes), MirrorPolicy.bead) is None


@pytest.mark.parametrize("private", ["sase_bob", "DEV", "root"])
def test_a_private_note_anywhere_in_the_chain_drops_every_heading(
    private: str,
) -> None:
    request = _under(
        ("sase_bob", told("Nearest.")), ("dev", told("Broadest.")), ("root", None)
    )
    text = render_instructions(request, MirrorPolicy.bead, private_sources=[private])
    assert text == "- Broadest.\n- Nearest."


def test_instruction_links_follow_the_rules_of_the_tasks_own_links() -> None:
    parts = [
        _text("Read "),
        _to("notes", path="ref/release_notes.md", stem="release_notes"),
        _text(", "),
        _to("the lease", mail=True),
        _text(", "),
        _to("diary", chain_stems=["Journal"]),
        _text(", "),
        _to("the epic", kind="task", locator="sase.md#^epic"),
        _text(", "),
        {"t": "url", "display": "docs", "url": "https://example.com/x"},
        _text(" and "),
        {"t": "url", "display": "wiki", "url": "http://box.local/x"},
    ]
    request = _under(("dev", told(parts)), title_parts=parts)
    text = render_instructions(
        request,
        MirrorPolicy.bead,
        private_sources=["journal"],
        bound_beads={"sase.md#^epic": "sase-1"},
    )
    line = (
        "Read notes, [private link], [private link], the epic (bead:sase-1), "
        "docs <https://example.com/x> and wiki [link withheld]"
    )
    assert text == f"From dev:\n- {line}"
    assert not leaks_links(text)
    mirror = render_task_mirror(
        request,
        MirrorPolicy.bead,
        private_sources=["journal"],
        bound_beads={"sase.md#^epic": "sase-1"},
    )
    assert mirror.text.split("\n", 1)[0] == line
    # The local prompt keeps what the agent needs to open a note, except email.
    local = render_instructions(request, MirrorPolicy.local_prompt)
    assert local is not None
    assert "notes (ref/release_notes.md), [private link], diary" in local


def test_instruction_text_withholds_what_task_text_would() -> None:
    linked = _to("notes", path="ref/release_notes.md", stem="release_notes")
    request = _under(
        ("dev", told([linked, _text(" at ref/release_notes.md or `[[a|b]]`")]))
    )
    text = render_instructions(request, MirrorPolicy.bead)
    assert text == "From dev:\n- notes at [path withheld] or `[link withheld]`"


@pytest.mark.parametrize(
    ("item", "shown"),
    [
        ("Never add http:// or file:// links", "Never add http or file links"),
        ("Do not send mailto: links", "Do not send mailto links"),
        ("Never open with [[ or [[[", "Never open with [ [ or [ [ ["),
        ("Read http://box.local/x", "Read [link withheld]"),
        ("Read https://example.com/x", "Read [link withheld]"),
    ],
)
def test_an_instruction_about_links_never_trips_the_leak_check(
    item: str, shown: str
) -> None:
    """A trip stops all intake, and one note's words reach every bead beneath it."""
    request = _under(("dev", told(item)))
    text = render_instructions(request, MirrorPolicy.bead)
    assert text == f"From dev:\n- {shown}"
    assert not leaks_links(text)
    local = render_instructions(request, MirrorPolicy.local_prompt)
    assert local == f"From dev:\n- {item}"


def test_macro_like_instruction_text_is_left_alone() -> None:
    item = "Run #plan, %m:opus, `$(date)`, {{ x }} and ```#bob(a:b)``` #tag [due:: 1]"
    for policy in MirrorPolicy:
        assert render_instructions(_under(("dev", told(item))), policy) == (
            f"From dev:\n- {item}"
        )


def test_instructions_never_change_the_mirror_or_its_digest() -> None:
    """Even when an instruction links the very path the task spells out."""
    linked = _to("notes", path="ref/release_notes.md", stem="release_notes")
    title = [_text("Read ref/release_notes.md")]
    plain, told_once, unreadable = (
        render_task_mirror(_under(("dev", value), title_parts=title), MirrorPolicy.bead)
        for value in (None, told([linked]), untellable())
    )
    assert plain.text.startswith("Read ref/release_notes.md\n")
    assert told_once == plain == unreadable
    assert mirror_digest(told_once) == mirror_digest(plain)


def test_an_instruction_part_from_a_newer_bob_holds_the_mirror() -> None:
    mirror = render_task_mirror(
        _under(("dev", told([{"t": "hologram"}]))), MirrorPolicy.bead
    )
    assert mirror.holds == ("media_capability",)


def test_a_real_bobs_answer_renders_as_the_beads_section() -> None:
    """Recorded from bob: a project under an area, each with instructions."""
    data = fixture_json("instructions_request.json")["request"]
    request = AgentRequest.from_json(data, schema_version=3)
    assert render_instructions(request, MirrorPolicy.bead) == (
        "From dev:\n"
        "- Check the relevant tests first.\n"
        "\n"
        "From bob:\n"
        "- Read the notes and the docs <https://example.com/x> first.\n"
        "- Never run #plan or `$(date)`."
    )


def test_a_real_bobs_unreadable_value_refuses_the_task() -> None:
    whole, cut_short = (
        AgentRequest.from_json(
            fixture_json(f"{name}.json")["request"], schema_version=3
        )
        for name in ("instructions_request", "instructions_request_unreadable")
    )
    assert unreadable_instruction_refusals(whole) == ()
    assert [item.message for item in unreadable_instruction_refusals(cut_short)] == [
        "agent_instructions on dev cannot be read: item 1 is cut short at an unquoted "
        "# · put quotes around each item in dev.md"
    ]
    # A parent note's edit is not a change to the task.
    assert cut_short.intent_digest == whole.intent_digest
    assert cut_short.digest == whole.digest
    # What an agent that is already running still gets: the notes bob can read.
    text = render_instructions(cut_short, MirrorPolicy.bead)
    assert text is not None and text.startswith("From bob:\n")


# --------------------------------------------------------------------------- #
# The renderer's version
# --------------------------------------------------------------------------- #

#: What each version makes of :func:`_fixed_tasks`. Never edit an entry: add one.
RENDERED = {1: "d259360ae90f40c0", 2: "371d518a17fb0129", 3: "ca65f62df2e041c1"}
#: What version 1 made of the same tasks without their drawers: their texts, and the
#: digests that the ledger keeps. Every later version has to make the same.
WITHOUT_DRAWERS = ("a3e59e7689d66c5f", "aa371362fb18531e")


def _fixed_tasks(*, drawers: bool = True) -> list[MirrorRender]:
    """Tasks that hold every row, state, part and file kind. Changing one of these
    changes the digest too, so leave them alone unless the renderer learns more."""
    kinds = ("image", "video", "audio", "pdf", "text", "transclusion", "remote")
    states = ("pending", "met", "moot", "dropped", "carried", "excluded")
    row = _row
    in_a_drawer = [
        row("drawer", _text("What to check"), name="What to check"),
        row("checklist", _text("open"), depth=2, checked=False),
        row("checklist", _text("closed"), depth=2, checked=True),
        {"role": "code", "depth": 2, "info": "sh", "text": "echo '```'\n\nmake"},
        row("continuation", _text("after code"), depth=2),
    ]
    rows: list[dict[str, Any]] = [
        row("req", _text(state), state=state, path=str(n), req_n=n)
        for n, state in enumerate(states, 1)
    ]
    rows[0]["created_at"] = "2026-12-20T10:18"
    rows += [
        row("continuation", _text("after a closed one"), depth=2),
        row("req", _text("nested"), depth=2, state="pending", path="6.1", req_n=7),
        row("note", _text("beneath it"), depth=3, stamp="2026-12-20 10:19"),
        row("continuation", _text("that goes on"), depth=4),
        row("note", _text("signed"), stamp="2026-12-20 10:20", signer="athena.x"),
        *(in_a_drawer if drawers else []),
        {"role": "code", "depth": 1, "text": ""},
        row("subtask", _text("Buy seeds"), title="Buy seeds", lane="next"),
        row("subtask", title="Dig", lane="done", locator="bob.md#^dig"),
        row(
            "note",
            _peer("bob"),
            _text(", "),
            _peer("the peer"),
            _text(", "),
            _peer("x", mail=True),
            _text(", "),
            _to("Garden", stem="garden"),
            _text(", "),
            _to("", kind="missing"),
            _text(" [[raw]] and bob.md"),
        ),
        row(
            "note",
            {"t": "url", "display": "docs", "url": "https://example.com/x"},
            _text(" "),
            {"t": "url", "display": "wiki", "url": "http://box.local/x"},
        ),
        row("note", *({"t": "embed", "attachment": n + 1} for n in range(len(kinds)))),
    ]
    rows = _placed(*rows)
    metadata = {
        "type": "dev",
        "priority": "high",
        "created": "2026-12-20",
        "scheduled": "2026-12-21",
        "start": "2026-12-22",
        "due": "2026-12-23",
        "tags": ["#work", "#release"],
    }
    chain = [{"stem": stem, "kind": "area"} for stem in ("bob", "dev", "root")]
    files = [
        {
            "n": n,
            "kind": kind,
            "ext": "bin",
            "status": "remote" if kind == "remote" else "resolved",
            "path": f"files/{kind}.bin",
            "owners": [f"r{len(rows)}"],
        }
        for n, kind in enumerate(kinds, 1)
    ]
    full = _capable(rows=rows, attachments=files, metadata=metadata, parent_chain=chain)
    names = {"bound_beads": {PEER: "k3"}, "linked_titles": {PEER: "Ship it"}}
    made = [
        render_task_mirror(full, MirrorPolicy.bead),
        render_task_mirror(full, MirrorPolicy.bead, **names),
        render_task_mirror(full, MirrorPolicy.bead, private_sources=["dev"]),
        render_task_mirror(_capable(), MirrorPolicy.bead),
    ]
    if drawers:
        titled = [
            [_text("The Goal")],
            [_text("NOTES")],
            [_text("Requirements")],
            [_text("requirements (drawer)")],
            [_text("the  goal")],
            [_peer("x", mail=True)],
            [_peer("y", mail=True)],
            [_text("Empty")],
        ]
        many = [
            item
            for n, title in enumerate(titled)
            for item in (
                row("drawer", *title, name=title[0].get("text", f"[[mail-{n}]]")),
                row("continuation", _text("its own line"), depth=2),
                row("continuation", _text("that goes on"), depth=2),
                row("note", _text(f"note {n}"), depth=2, signer="athena.x"),
                row("note", _text("below it"), depth=3),
                row("note", _text(f"loose {n}")),
            )
        ]
        made.append(
            render_task_mirror(_capable(rows=_placed(*many[:-5])), MirrorPolicy.bead)
        )
    assert not any(render.holds for render in made)
    return made


def _short_digest(texts: list[str]) -> str:
    return hashlib.sha256("\0".join(texts).encode()).hexdigest()[:16]


def _fixed_reports() -> list[MirrorRender]:
    """A report's note and its reading task, each with and without an alias."""
    found = Report.from_json(report())
    assert found is not None
    facts = {
        "bound_beads": {PEER: "k3"},
        "linked_titles": {PEER: "Read it"},
        "report_facts": {found: FACTS},
    }
    links = [
        _peer(display, kind=kind, report=report())
        for kind in ("note", "task")
        for display in ("bob", "the study")
    ]
    full = _capable(rows=_placed(*(_row("note", link) for link in links)))
    return [
        render_task_mirror(full, MirrorPolicy.bead),
        render_task_mirror(full, MirrorPolicy.bead, **facts),
        render_task_mirror(full, MirrorPolicy.bead, public_reports=frozenset()),
    ]


def test_a_report_link_says_how_to_open_it() -> None:
    plain, named, withheld = _fixed_reports()
    shown = [mirror.text.split("Notes:\n")[1] for mirror in (plain, named, withheld)]
    assert shown == [
        "- bob\n- the study\n- bob\n- the study",
        f"- “{TITLE}” ({FACTS})\n- the study ({FACTS})\n"
        f"- “Read it” ({FACTS}) (bead:k3)\n- the study ({FACTS}) (bead:k3)",
        "\n".join(["- [private link]"] * 4),
    ]
    assert [len(item.reports) for item in (plain, named, withheld)] == [0, 1, 0]
    assert mirror_digest(named) == mirror_digest(plain)
    assert not leaks_links(named.text) and TITLE not in repr(named)


def test_a_bead_title_leaves_out_where_the_report_is() -> None:
    found = Report.from_json(report())
    assert found is not None
    task = _capable(title_parts=[_text("Compare "), _peer("bob", report=report())])
    mirror = render_task_mirror(
        task,
        MirrorPolicy.bead,
        bound_beads={PEER: "k3"},
        linked_titles={PEER: "Read it"},
        report_facts={found: FACTS},
    )
    assert mirror.text.startswith(f"Compare “Read it” ({FACTS}) (bead:k3)\n")
    assert short_title(task, mirror, None) == "Compare “Read it” (bead:k3)"


def test_new_output_needs_a_new_renderer_version() -> None:
    """Beads keep rendered text. A silent change would look like Bryan's edit."""
    made = [*_fixed_tasks(), *_fixed_reports()]
    digest = _short_digest([render.text for render in made])
    assert RENDERED.get(RENDERER_VERSION) == digest, (
        "The same tasks render as other text. If that is intended, raise "
        f"mirror.RENDERER_VERSION and add its entry to RENDERED: {digest!r}"
    )
    assert max(RENDERED) == RENDERER_VERSION


def test_a_task_without_drawers_reads_as_it_always_did() -> None:
    """Its bead and its ledger row need nothing when only drawers render differently."""
    made = _fixed_tasks(drawers=False)
    texts = _short_digest([render.text for render in made])
    digests = _short_digest([mirror_digest(render) for render in made])
    assert (texts, digests) == WITHOUT_DRAWERS
