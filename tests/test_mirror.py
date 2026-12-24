"""Golden text plus an independent accounting of every reported row and target."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bob_sase.draft import bead_description, leaks_links
from bob_sase.mirror import (
    MirrorPolicy,
    MirrorRender,
    mirror_digest,
    render_instructions,
    render_task_mirror,
)
from bob_sase.models import AgentRequest
from bob_sase.prompt import snapshot_text
from bob_sase.scan import unreadable_instruction_refusals
from fakes.fake_bob import fixture_json
from fakes.fake_vault import told, untellable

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
        "**What to verify**\n"
        "  - [x] First draft image-2.jpg\n"
        "  - [ ] Redo image-1.png\n"
        "  ````sh\n    echo '```'\n    echo '$(inert)'\n  ````\n"
        "- Subtask [next]: Check links\n"
        "- See [private link] for details web <https://private.example>\n"
        "- [remote media withheld] [embedded note withheld]"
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


def test_surgical_rewrites_bound_beads_and_renders_relations() -> None:
    request = _capable(
        relations=[
            {
                "kind": "depends-on",
                "origin": "authored",
                "targets": [
                    {
                        "display": "Prepare",
                        **_link_target(
                            kind="task",
                            locator="projects/other.md#^prep",
                            title="Setup",
                            lane="next",
                            chain_stems=["other", "area"],
                            agent_stems=["k3"],
                        ),
                    },
                    {
                        "display": "Closed",
                        **_link_target(
                            kind="task",
                            locator="work.md#^local",
                            lane="done",
                            chain_stems=["work"],
                        ),
                    },
                ],
            },
            {
                "kind": "links",
                "origin": "authored",
                "targets": [
                    {
                        "display": "follow-up",
                        **_link_target(kind="ambiguous"),
                    },
                    {
                        "display": "thread",
                        **_link_target(kind="note", mail=True, chain_stems=["thread"]),
                    },
                ],
            },
        ]
    )
    mirror = render_task_mirror(
        request,
        MirrorPolicy.bead,
        bound_beads={"k3": "k3", "projects/other.md#^prep": "k3"},
    )
    assert "Related:" in mirror.text
    assert "Depends on:" in mirror.text
    assert "- Prepare (bead:k3) [next]" in mirror.text
    assert "- Closed [done]" in mirror.text
    assert "Links:" not in mirror.text
    assert "follow-up" not in mirror.text
    assert "[private link]" not in mirror.text
    assert mirror.related_beads == (("depends-on", "k3"),)
    quoted = bead_description(mirror)
    assert not leaks_links(quoted)
    assert "bead:k3" in quoted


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


@pytest.mark.parametrize(
    ("kind", "heading"),
    [
        ("depends-on", "Depends on"),
        ("blocks", "Blocks"),
        ("links", "Links"),
        ("linked-from", "Linked from"),
    ],
)
def test_surgical_relation_headings(kind: str, heading: str) -> None:
    request = _capable(
        relations=[
            {
                "kind": kind,
                "origin": "authored"
                if kind in {"depends-on", "links"}
                else "generated",
                "targets": [{"display": "Peer", **_link_target(kind="note")}],
            }
        ]
    )
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert f"{heading}:\n- Peer" in mirror.text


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


def test_private_link_omits_bound_bead_from_related() -> None:
    request = _capable(
        relations=[
            {
                "kind": "depends-on",
                "origin": "authored",
                "targets": [
                    {
                        "display": "Secret",
                        **_link_target(
                            kind="task",
                            locator="projects/secret.md#^prep",
                            chain_stems=["journal"],
                            agent_stems=["k9"],
                        ),
                    },
                ],
            },
        ]
    )
    mirror = render_task_mirror(
        request,
        MirrorPolicy.bead,
        private_sources={"journal"},
        bound_beads={"k9": "k9", "projects/secret.md#^prep": "k9"},
    )
    assert "Related:" not in mirror.text
    assert "[private link]" not in mirror.text
    assert mirror.related_beads == ()


BARE_TASK = {
    "kind": "task",
    "stem": "bob",
    "fragment_kind": "block",
    "locator": "bob.md#^synthetic-peer",
    "title": "Synthetic peer title",
    "lane": "next",
    "chain_stems": ["bob", "dev"],
}


def _relation(kind: str, *targets: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "kind": kind,
        "origin": "authored" if kind in {"depends-on", "links"} else "generated",
        "targets": [
            {"display": display, **_link_target(**fields)}
            for display, fields in targets
        ],
    }


def _related_mirror(
    *relations: dict[str, Any], bound_beads: dict[str, str] | None = None
) -> MirrorRender:
    request = _capable(
        metadata={"type": "FIX", "created": "2026-12-22", "tags": []},
        rows=[
            {
                "id": "r1",
                "parent": None,
                "depth": 1,
                "role": "note",
                "parts": [{"t": "text", "text": "Look here."}],
            }
        ],
        relations=list(relations),
    )
    mirror = render_task_mirror(request, MirrorPolicy.bead, bound_beads=bound_beads)
    assert mirror.holds == ()
    return mirror


def _related_text(*lines: str) -> str:
    """The whole mirror around a Related section holding exactly these lines."""
    related = ["Related:", *lines, ""] if lines else []
    return "\n".join(
        [
            "Create it!",
            HEADER,
            "Type: FIX · Created: 2026-12-22",
            "",
            *related,
            "Notes:",
            "- Look here.",
        ]
    )


def test_related_omits_a_task_named_only_by_its_note() -> None:
    mirror = _related_mirror(_relation("links", ("bob", BARE_TASK)))
    assert mirror.text == _related_text()
    assert "Synthetic peer title" not in mirror.text
    assert "synthetic-peer" not in mirror.text
    assert mirror.related_beads == ()


@pytest.mark.parametrize(
    ("fields", "bound"),
    [
        ({}, {"bob.md#^synthetic-peer": "k3"}),
        ({"locator": None, "agent_stems": ["worker"]}, {"worker": "k3"}),
    ],
    ids=["locator", "agent-stem"],
)
def test_related_keeps_a_bare_task_with_a_bound_bead(
    fields: dict[str, Any], bound: dict[str, str]
) -> None:
    mirror = _related_mirror(
        _relation("links", ("bob", {**BARE_TASK, **fields})), bound_beads=bound
    )
    assert mirror.text == _related_text("Links:", "- bob (bead:k3) [next]")
    assert mirror.related_beads == (("links", "k3"),)


@pytest.mark.parametrize(
    ("kind", "heading"),
    [
        ("depends-on", "Depends on"),
        ("blocks", "Blocks"),
        ("links", "Links"),
        ("linked-from", "Linked from"),
    ],
)
def test_related_keeps_only_the_named_task_in_a_mixed_group(
    kind: str, heading: str
) -> None:
    other = "blocks" if kind != "blocks" else "links"
    mirror = _related_mirror(
        _relation(
            kind,
            ("bob", BARE_TASK),
            ("Ship the installer", {**BARE_TASK, "lane": "done"}),
        ),
        _relation(other, ("bob", BARE_TASK)),
    )
    assert mirror.text == _related_text(f"{heading}:", "- Ship the installer [done]")
    assert mirror.related_beads == ()


@pytest.mark.parametrize(
    ("display", "fields"),
    [
        ("gone", {"kind": "missing"}),
        ("Named peer", {**BARE_TASK, "kind": "missing"}),
        ("Named peer", {**BARE_TASK, "kind": "ambiguous"}),
        ("", {"kind": "note"}),
        ("  ", {"kind": "note"}),
        ("", BARE_TASK),
        ("  ", BARE_TASK),
        (" bob ", BARE_TASK),
        ("bob", {"kind": "note", "stem": "bob", "fragment_kind": "block"}),
        ("bob", {"kind": "note", "stem": "bob", "fragment_kind": "heading"}),
        (" ", {"kind": "note", "stem": "bob", "fragment_kind": "heading"}),
    ],
)
def test_related_omits_targets_it_cannot_name(
    display: str, fields: dict[str, Any]
) -> None:
    mirror = _related_mirror(_relation("links", (display, fields)))
    assert mirror.text == _related_text()


@pytest.mark.parametrize(
    ("display", "fields", "line"),
    [
        ("bob", {"kind": "note", "stem": "bob"}, "- bob"),
        ("", {"kind": "note", "stem": "bob"}, "- bob"),
        (
            "Release steps",
            {"kind": "note", "stem": "bob", "fragment_kind": "block"},
            "- Release steps",
        ),
        (
            "Release steps",
            {"kind": "note", "stem": "bob", "fragment_kind": "heading"},
            "- Release steps",
        ),
    ],
)
def test_related_keeps_named_notes_and_fragments(
    display: str, fields: dict[str, Any], line: str
) -> None:
    mirror = _related_mirror(_relation("links", (display, fields)))
    assert mirror.text == _related_text("Links:", line)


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
