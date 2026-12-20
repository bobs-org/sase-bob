"""Golden text plus an independent accounting of every reported row and target."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bob_sase.draft import bead_description, leaks_links
from bob_sase.mirror import MirrorPolicy, render_task_mirror
from bob_sase.models import AgentRequest
from bob_sase.prompt import snapshot_text
from bob_sase.store import StoreError
from fakes.fake_bob import fixture_json


def _request(name: str = "task", **updates: Any) -> AgentRequest:
    data = fixture_json(f"mirror_{name}.json")
    data["snapshot"].update(updates)
    return AgentRequest.from_json(data, schema_version=2)


def test_flicker_is_a_video_hold_not_an_empty_note() -> None:
    request = _request("flicker")
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.text == "Fix main deck flicker!\n\nNotes:\n- video-1.mp4"
    assert mirror.holds == ("attachment_unsupported",)
    assert mirror.parity.rows == {"r1": "held"}
    assert mirror.parity.attachments == {1: "held"}
    with pytest.raises(StoreError, match="attachment type"):
        bead_description(mirror)
    prompt = snapshot_text(request, Path("/vault"))
    assert "Notes:\n- video-1.mp4" in prompt
    assert "video-1.mp4: /vault/vid/private.mp4" in prompt


def test_task_mirror_golden_and_local_context() -> None:
    request = _request()
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.holds == ()
    assert mirror.text == (
        "Fix sase-bob integration so bob beads are full mirrors of the Obsidian task!"
        " image-1.png\n"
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
        "- See for details\n"
        "- [remote media withheld] [embedded note withheld]"
    )
    quoted = bead_description(mirror)
    assert f"`````text\n{mirror.text}\n`````" in quoted
    assert not leaks_links(quoted)
    assert "private" not in quoted and "secret" not in quoted
    assert "private" not in repr(mirror)
    local = snapshot_text(request, Path("/vault"))
    assert "secret (private.md#^other)" in local
    assert "project.md#^private" in local
    assert "image-1.png: /vault/img/private.png" in local
    assert "vault/secret.md" not in local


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
        row["id"]: "rendered" if i < 12 else "placeholdered" if i == 12 else "held"
        for i, row in enumerate(rows, 1)
    }
    assert mirror.parity.attachments == {
        a["n"]: "rendered"
        if a["n"] <= 2
        else "placeholdered"
        if a["n"] <= 4
        else "held"
        for a in attachments
    }
    assert [a.label for a in mirror.attachments] == ["image-1.png", "image-2.jpg"]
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
    assert mirror.holds == ("media_capability",)
    assert mirror.parity.attachments[1] == "held"


def test_malformed_new_fields_do_not_raise_or_leak_into_a_scan() -> None:
    request = _request(metadata={"tags": ["secret", 99]})
    assert not request.mirror_capable
    mirror = render_task_mirror(request, MirrorPolicy.bead)
    assert mirror.holds == ("media_capability",)
    assert not mirror.text
