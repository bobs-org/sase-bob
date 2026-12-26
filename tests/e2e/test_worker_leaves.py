"""What a proof may leave out of its privacy scan, with and without a section's parts.

These run without a real bob: they check the checkers.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from e2e.privacy import scan_strict_blobs
from e2e.real_sase_privacy import (
    without_part_header,
    without_section_header,
    worker_task_leaves,
)

TITLE, REQUIREMENT, NOTE = (
    "ZX9Q_PRIVATE_TITLE_DIRECT",
    "ZX9Q_PRIVATE_OPEN_REQ_DIRECT",
    "ZX9Q_PRIVATE_NOTE_DIRECT",
)
MARKERS: dict[str | None, tuple[str, ...]] = {
    None: (TITLE,),
    "Requirements": (REQUIREMENT,),
    "Notes": (NOTE,),
}
REQUEST = SimpleNamespace(anchor="areas/lab.md#^one", residence="areas/lab.md")
HEADER = "Task: areas/lab.md#^one · in lab"


def _parts() -> list[dict[str, str]]:
    return [
        {"text": f"{TITLE}\n{HEADER}"},
        {"heading": "Requirements", "text": f"1. [ ] {REQUIREMENT}"},
        {"heading": "Notes", "text": f"- {NOTE}"},
        {"heading": "The Goal", "text": "- public"},
    ]


def _issue(parts: list[dict[str, str]] | None) -> dict[str, Any]:
    text = (
        f"{TITLE}\n{HEADER}\n\nRequirements:\n1. [ ] {REQUIREMENT}\n\nNotes:\n- {NOTE}"
    )
    section: dict[str, Any] = {"field": "bob_task", "value": text}
    if parts is not None:
        section["parts"] = parts
    return {"task_type_fields": {"bob_task": text}, "task_type_sections": [section]}


def _hits(issue: dict[str, Any]) -> list[tuple[str, str]]:
    allowed = worker_task_leaves(issue, "bob_task", 0, MARKERS)
    found = scan_strict_blobs([("issue", issue)], allowed_fields=allowed)
    return [(hit.surface, hit.marker) for hit in found]


@pytest.mark.parametrize("parts", [None, _parts()])
def test_a_task_may_show_on_its_own_leaves(parts: list[dict[str, str]] | None) -> None:
    assert _hits(_issue(parts)) == []


def test_words_under_the_wrong_heading_are_a_leak() -> None:
    parts = _parts()
    parts[1]["text"] += NOTE
    parts[3]["text"] += TITLE
    parts[3]["heading"] += REQUIREMENT
    path = "issue.task_type_sections[0].parts"
    assert _hits(_issue(parts)) == [
        (f"{path}[1].text", NOTE),
        (f"{path}[3].heading", REQUIREMENT),
        (f"{path}[3].text", TITLE),
    ]


def test_a_leaf_belongs_to_the_field_that_was_asked_for() -> None:
    with pytest.raises(AssertionError, match="is not requested_changes"):
        worker_task_leaves(_issue(None), "requested_changes", 0, MARKERS)


@pytest.mark.parametrize("parts", [None, _parts()])
def test_only_the_expected_header_is_taken_out(
    parts: list[dict[str, str]] | None,
) -> None:
    section = _issue(parts)["task_type_sections"][0]
    cleaned = without_section_header(section, REQUEST)
    assert ("parts" in cleaned) is (parts is not None)
    assert "areas/" not in str(cleaned) and "areas/" in str(section)
    assert cleaned.get("parts", _parts())[1:] == _parts()[1:]


def test_a_header_anywhere_else_stays_for_the_scan_to_find() -> None:
    parts = _parts()
    parts[3]["text"] = HEADER
    assert "areas/" in str(without_part_header(parts, REQUEST))


@pytest.mark.parametrize(
    "first",
    [
        {"text": TITLE},
        {"text": f"{TITLE}\n{HEADER}\n{HEADER}"},
        {"text": f"{TITLE}\n{HEADER} and more"},
        {"heading": "Notes", "text": f"{TITLE}\n{HEADER}"},
    ],
)
def test_another_first_part_is_refused(first: dict[str, str]) -> None:
    with pytest.raises(AssertionError):
        without_part_header([first, *_parts()[1:]], REQUEST)
