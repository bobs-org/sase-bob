"""sase splits the text of a Bob task into the parts that the renderer made it from.

A bead stores only the text. The renderer has its sections as ``MirrorRender.parts``.
sase-core finds them again for every surface that shows the bead, and ``bob_sase.asks``
does for live updates. The core is the one installed here, and it reads the ``bob`` type
that sase discovers here.
"""

from __future__ import annotations

import os
import random
from collections.abc import Callable, Mapping
from importlib.metadata import entry_points
from types import SimpleNamespace
from typing import Any

import pytest

from bob_sase.asks import parse_task
from bob_sase.mirror import BUILT_IN_SECTIONS, MirrorRender
from bob_sase.sase_api import _SECTION_PROBE_SPEC
from bob_sase.task_types import BOB_TASK_FIELD, BOB_TASK_TYPE
from test_asks import (
    _TITLES,
    DECOY,
    DRAWERS,
    LANGUAGES,
    _random_rows,
    code,
    drawer,
    note,
    peer,
    rendered,
    row,
)

pytestmark = pytest.mark.contract

Split = Callable[[str], Any]


def _require_parts(known: Mapping[str, Any]) -> None:
    if "parts" in known:
        return
    reason = "the installed sase does not split headed sections"
    if os.environ.get("SASE_CORE_WHEEL"):
        pytest.fail(f"{reason}, and it was installed from SASE_CORE_WHEEL")
    if os.environ.get("SASE_RUST_CORE_PATH"):
        pytest.fail(f"{reason}, and it was built from SASE_RUST_CORE_PATH")
    pytest.skip(reason)


@pytest.fixture
def split() -> Split:
    """What a bead's Bob Task section has as ``parts``.

    A released sase from before the split skips these tests, once it has shown that it
    leaves a plain heading alone. One installed from source or ``SASE_CORE_WHEEL`` has
    to split.
    """
    from sase.core.rust import require_rust_binding
    from sase.task_types import assemble_task_type_registry, render_task_type_sections

    (text_field,) = _SECTION_PROBE_SPEC["fields"]
    headed = {**_SECTION_PROBE_SPEC, "fields": [{**text_field, "headed": True}]}
    (known,) = require_rust_binding("render_task_type_sections")(
        headed, {"text": "Title\n\nNotes:\n- a"}
    )
    _require_parts(known)
    assert known["parts"] == [{"text": "Title"}, {"heading": "Notes", "text": "- a"}]
    registry = assemble_task_type_registry(entry_points_fn=entry_points)

    def split(text: str) -> Any:
        bead = SimpleNamespace(
            task_type=BOB_TASK_TYPE, task_type_fields={BOB_TASK_FIELD: text}
        )
        (section,) = render_task_type_sections(bead, registry=registry)
        assert (section["field"], section["value"]) == (BOB_TASK_FIELD, text)
        return section.get("parts")

    return split


def test_missing_parts_fails_when_source_core_or_wheel_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SASE_CORE_WHEEL", raising=False)
    monkeypatch.delenv("SASE_RUST_CORE_PATH", raising=False)
    with pytest.raises(pytest.skip.Exception):
        _require_parts({})

    monkeypatch.setenv("SASE_RUST_CORE_PATH", "/tmp/sase-core")
    with pytest.raises(pytest.fail.Exception, match="SASE_RUST_CORE_PATH"):
        _require_parts({})

    monkeypatch.delenv("SASE_RUST_CORE_PATH", raising=False)
    monkeypatch.setenv("SASE_CORE_WHEEL", "/tmp/sase_core_rs.whl")
    with pytest.raises(pytest.fail.Exception, match="SASE_CORE_WHEEL"):
        _require_parts({})

    monkeypatch.setenv("SASE_RUST_CORE_PATH", "/tmp/sase-core")
    with pytest.raises(pytest.fail.Exception, match="SASE_CORE_WHEEL"):
        _require_parts({})


def assert_same_split(split: Split, mirror: MirrorRender) -> None:
    text = mirror.text
    assert split(text) == [part.to_json() for part in mirror.parts], text
    task = parse_task(text)
    assert task is not None, text
    headings = [part.heading or "" for part in mirror.parts[1:]]
    assert [part.text for part in task.of("drawer")] == [
        " ".join(heading.split())
        for heading in headings
        if heading not in BUILT_IN_SECTIONS
    ], text


@pytest.mark.parametrize("case", DRAWERS)
def test_each_way_to_file_a_drawer_splits_as_it_was_rendered(
    split: Split, case: str
) -> None:
    rows, sections, _ = DRAWERS[case]
    files = ("a.png",) if "image-1" in sections else ()
    assert_same_split(split, rendered(*rows, files=files))


def test_a_task_without_sections_is_one_part(split: Split) -> None:
    mirror = rendered(title="Ship it:", metadata={"created": "2026-12-26"})
    assert_same_split(split, mirror)
    assert split(mirror.text) == [{"text": mirror.text}]


#: Code that holds what looks like a heading, a fence, or the end of the block.
_CODE = (
    "",
    "\n",
    "```",
    "a\n\nNotes:\n- x",
    "```\n\nNotes:\n```",
    "````md\n```\na\n```\n\nThe Goal:\n````",
    "  ```\n\nNotes:\n  ```",
)
#: Languages. Some start with backticks, which makes the fence look longer.
_INFO = (
    "",
    "sh",
    "sh:",
    "x`y",
    "`x",
    "`",
    "```",
    "~~~",
    "foo```bar",
    "foo```bar```",
    "`x````y",
    "a````b`````c",
)
#: Prose that starts with backticks and opens no block, as Bob tells it from code.
_TICKED = (
    "```make``` runs it",
    "````a``` b",
    "```js `x",
    "``````a`````: b:",
    "````a```` and ```b```",
)


@pytest.mark.parametrize("info", _INFO)
@pytest.mark.parametrize("body", _CODE)
def test_no_heading_is_found_in_code_and_none_is_lost_after_it(
    split: Split, body: str, info: str
) -> None:
    for above in (None, *_TICKED):
        said = [row("continuation", above)] if above else []
        for depth in (1, 2):
            rows = [
                *said,
                note("Look"),
                code(body, info=info, depth=depth),
                code(body, info=info, depth=depth),
            ]
            assert_same_split(
                split, rendered(*drawer("The Goal", *rows), *drawer("Later", *rows))
            )
            assert_same_split(split, rendered(*rows, *drawer("```js", *rows)))


@pytest.mark.parametrize("info", LANGUAGES)
@pytest.mark.parametrize("depth", [1, 2])
def test_code_stays_in_its_drawer_whatever_its_language(
    split: Split, info: str, depth: int
) -> None:
    rows = [
        *drawer("Notes", note("Look"), code(DECOY, info=info, depth=depth)),
        *drawer("The Goal", note("One line")),
    ]
    mirror = rendered(*rows)
    assert [part.heading for part in mirror.parts] == [None, "Notes", "The Goal"]
    assert_same_split(split, mirror)


#: Lines of prose, titles of tasks, and names of drawers that look like something else.
_SAID = (*_TICKED, "go", "ends in a colon:", "Notes:", "``` `a` b:", "- x", "1. [ ] y")
_TASKS = (*_TICKED, "Plan the launch", "Ship it:", "```sh", "Notes:")
_NAMES = (
    *_TITLES,
    *_TICKED[:3],
    "One two three four five six",
    "🎯 aim",
    "Straße",
    "STRASSE",
    "Requirements (drawer)",
    "Q1: Goals",
)


def _hard_rows(rng: random.Random) -> list[Any]:
    """Mostly code and prose with backticks, in and around drawers."""
    made: list[Any] = []
    for _ in range(rng.randrange(1, 9)):
        deepest = 1
        if made:
            owns = made[-1]["role"] not in ("code", "continuation")
            deepest = made[-1]["depth"] + owns
        depth = rng.randint(1, deepest)
        kind = rng.choice(["code", "code", "prose", "prose", "note", "drawer", "link"])
        if kind == "code":
            made.append(code(rng.choice(_CODE), info=rng.choice(_INFO), depth=depth))
        elif kind == "prose":
            made.append(row("continuation", rng.choice(_SAID), depth=depth))
        elif kind == "note":
            made.append(note(rng.choice(_SAID), depth=depth))
        elif kind == "drawer":
            made += drawer(rng.choice(_NAMES))
        else:
            made += drawer("a:", title=[peer("a:", mail=rng.random() < 0.5)])
    return made


def test_random_tasks_split_as_they_were_rendered(split: Split) -> None:
    rng = random.Random(29)
    for _ in range(2000):
        assert_same_split(split, rendered(*_random_rows(rng)))
    for _ in range(4000):
        mirror = rendered(*_hard_rows(rng), title=rng.choice(_TASKS))
        assert_same_split(split, mirror)
