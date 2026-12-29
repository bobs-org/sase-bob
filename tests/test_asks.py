"""Which edits to a Bob task its agent hears about, and what the note says."""

from __future__ import annotations

import random
from typing import Any

import pytest

from bob_sase.asks import (
    CODE_LINES,
    DONE_NOTE,
    NOTE_LINES,
    AskChanges,
    ParsedTask,
    TaskPart,
    compare_asks,
    note_for_epic,
    parse_task,
    update_note,
)
from bob_sase.draft import leaks_links
from bob_sase.mirror import (
    BUILT_IN_SECTIONS,
    MirrorPolicy,
    MirrorRender,
    TaskLinkText,
    render_task_mirror,
)
from bob_sase.models import AgentRequest, Report
from fakes.fake_bob import fixture_json
from fakes.reports import FACTS, PATH, TITLE, report

MINE = "bob-cli-7"
PEER = "garden.md#^beds"


# --------------------------------------------------------------------------- #
# Invented tasks, rendered by the real renderer
# --------------------------------------------------------------------------- #


def words(text: str) -> list[dict[str, Any]]:
    return [{"t": "text", "text": text}]


def row(role: str, content: Any = None, *, depth: int = 1, **fields: Any) -> Any:
    parts = words(content) if isinstance(content, str) else content
    return {"role": role, "depth": depth, **({"parts": parts} if parts else {})} | (
        fields
    )


def req(path: str, text: Any, *, state: str = "pending", **fields: Any) -> Any:
    depth = path.count(".") + 1
    return row("req", text, depth=depth, req_n=1, path=path, state=state, **fields)


def note(text: Any, *, depth: int = 1, **fields: Any) -> Any:
    return row("note", text, depth=depth, **fields)


def code(text: str, *, info: str = "sh", depth: int = 1) -> Any:
    return row("code", depth=depth, info=info, text=text)


def check(text: str, done: bool = False) -> Any:
    return row("checklist", text, checked=done)


def drawer(name: str, *rows: Any, title: Any = None) -> list[Any]:
    """A drawer and its rows, which stand one level below it."""
    return [
        row("drawer", title or name, name=name),
        *(item | {"depth": item["depth"] + 1} for item in rows),
    ]


def subtask(text: str, lane: str = "ready") -> Any:
    return row("subtask", text, title=text, lane=lane, locator="bob.md#^sub")


def embed(n: int) -> dict[str, Any]:
    return {"t": "embed", "attachment": n}


def peer(
    display: str = "garden", locator: str = PEER, *, mail: bool = False
) -> dict[str, Any]:
    return {
        "t": "link",
        "display": display,
        "target": {
            "kind": "task",
            "stem": "garden",
            "locator": locator,
            "chain_stems": ["garden"],
            "agent_stems": [],
            "mail": mail,
        },
    }


def request(
    *rows: Any,
    title: Any = "Plan the launch",
    files: tuple[str, ...] = (),
    chain: tuple[str, ...] = ("bob", "dev"),
    metadata: dict[str, Any] | None = None,
    **facts: Any,
) -> AgentRequest:
    """One task. Each row's parent is the nearest one above it that is less deep."""
    title_parts = words(title) if isinstance(title, str) else title
    placed: list[dict[str, Any]] = []
    above: list[tuple[int, str]] = []
    owners: dict[int, list[str]] = {}

    def own(owner: str, parts: list[dict[str, Any]]) -> None:
        for part in parts:
            if part["t"] == "embed":
                owners.setdefault(part["attachment"], []).append(owner)

    own("title", title_parts)
    for n, item in enumerate(rows, 1):
        above = [entry for entry in above if entry[0] < item["depth"]]
        parent = above[-1][1] if above else None
        placed.append({"id": f"r{n}", "parent": parent, **item})
        own(f"r{n}", item.get("parts", []))
        if item["role"] not in ("continuation", "code", "subtask"):
            above.append((item["depth"], f"r{n}"))
    data = fixture_json("mirror_flicker.json") | {"locator": "bob.md#^launch"} | facts
    data["parent_chain"] = [
        {"stem": stem, "path": f"areas/{stem}.md", "kind": "area"} for stem in chain
    ]
    data["snapshot"] = {
        "title": "Plan the launch",
        "title_parts": title_parts,
        "rows": placed,
        "attachments": [
            {
                "n": n,
                "kind": "image",
                "ext": name.rpartition(".")[2],
                "status": "resolved",
                "path": f"img/{name}",
                "owners": owners.get(n, []),
            }
            for n, name in enumerate(files, 1)
        ],
        "images": [f"img/{name}" for name in files],
        "metadata": {"tags": []} | (metadata or {}),
        "reqs": [],
        "notes": [],
        "relations": [],
    }
    return AgentRequest.from_json(data, schema_version=2)


def rendered(*rows: Any, **task: Any) -> MirrorRender:
    names = {
        key: task.pop(key)
        for key in (
            "bound_beads",
            "linked_titles",
            "attachment_labels",
            "public_reports",
            "report_facts",
        )
        if key in task
    }
    mirror = render_task_mirror(request(*rows, **task), MirrorPolicy.bead, **names)
    assert mirror.holds == ()
    return mirror


def text(*rows: Any, **task: Any) -> str:
    return rendered(*rows, **task).text


def told(changes: AskChanges) -> list[str]:
    """The note's lines of changes."""
    body = update_note(changes)
    assert body is not None
    lines = body.split("\n")
    assert lines[:2] == ["Bob task updated", ""]
    assert lines[-2:] == ["", "The Bob Task section is the current version."]
    fence = lines[2].removesuffix("text")
    assert set(fence) == {"`"} and lines[-3] == fence
    return lines[3:-3]


# --------------------------------------------------------------------------- #
# Reading a rendered task
# --------------------------------------------------------------------------- #

#: Languages Bob reads behind a tilde fence. With the three backticks of the renderer in
#: front of it, the last one looks like prose that starts with a code span.
LANGUAGES = ("sh", "`x", "x`y", "foo```bar")
#: Code with what looks like a heading, behind a line that is really blank.
DECOY = "bar a\n\nNotes: b\n\nNotes:\n- c\n"


def test_every_part_of_a_rendered_task_is_read_back() -> None:
    task = parse_task(
        render_task_mirror(
            AgentRequest.from_json(fixture_json("mirror_task.json"), schema_version=2),
            MirrorPolicy.bead,
            private_sources={"private"},
        ).text
    )
    assert task is not None
    assert task.title.endswith("the Obsidian task! image-1.png")
    assert task.header == "Task: project.md#^item · in project"
    assert task.metadata == {
        "Type": "dev",
        "Priority": "high",
        "Created": "2026-12-20",
        "Scheduled": "2026-12-21",
        "Start": "2026-12-22",
        "Due": "2026-12-23",
        "Tags": "#work #release",
    }
    assert task.parts == (
        TaskPart(
            "requirement",
            "Keep attachments image-1.png",
            number="1",
            state="pending",
            born="2026-12-20 10:18",
            section="Requirements",
        ),
        TaskPart(
            "note",
            "Publish automatically, without a gate. Include claims too.",
            depth=2,
            parent=0,
            born="2026-12-20 10:19",
            signer="Bryan",
            section="Requirements",
        ),
        TaskPart(
            "requirement",
            "Check retry behavior",
            depth=2,
            parent=0,
            number="1.1",
            state="pending",
            section="Requirements",
        ),
        TaskPart(
            "requirement",
            "Private only",
            number="2",
            state="dropped",
            section="Retired requirements",
        ),
        TaskPart("subtask", "Check links", state="next", section="Notes"),
        TaskPart(
            "note",
            "See [private link] for details web <https://private.example>",
            section="Notes",
        ),
        TaskPart(
            "note", "[remote media withheld] [embedded note withheld]", section="Notes"
        ),
        TaskPart("drawer", "What to verify", section="What to verify"),
        TaskPart(
            "checklist", "First draft image-2.jpg", state="x", section="What to verify"
        ),
        TaskPart("checklist", "Redo image-1.png", section="What to verify"),
        TaskPart(
            "code",
            "  echo '```'\n  echo '$(inert)'",
            info="sh",
            section="What to verify",
        ),
    )
    assert task.files == ("image-1.png", "image-2.jpg")
    assert [part.number for part in task.of("requirement")] == ["1", "1.1", "2"]


def test_files_are_told_apart_from_words_and_each_other() -> None:
    names = ("a.png", "b.jpg", "c.gif")
    task = parse_task(
        text(
            note([embed(1), embed(2), *words(", profile-1.txt")]),
            note([*words("then ("), embed(3), *words(") and "), embed(1)]),
            code("open image-9.png"),
            files=names,
        )
    )
    assert task is not None
    assert task.files == ("image-1.png", "image-2.jpg", "image-3.gif")
    assert [part.files for part in task.parts] == [
        ("image-1.png", "image-2.jpg"),
        ("image-3.gif", "image-1.png"),
        (),
    ]


def test_a_birth_minute_is_found_before_a_continued_line() -> None:
    task = parse_task(
        text(
            req("1", "Start fast", created_at="2026-12-20T10:18"),
            row("continuation", "within 90 seconds", depth=2),
        )
    )
    assert task is not None
    (part,) = task.parts
    assert (part.text, part.born) == (
        "Start fast within 90 seconds",
        "2026-12-20 10:18",
    )


def test_code_never_ends_a_section() -> None:
    """Blank lines, headings and rows inside a fence are its text."""
    body = "\nNotes:\n1. [ ] Not a requirement\n```\n\n- not a note"
    task = parse_task(
        text(req("1", "Ship"), code(body, depth=2), note("After"), code("", info=""))
    )
    assert task is not None
    assert [(part.kind, part.text) for part in task.parts] == [
        ("requirement", "Ship"),
        ("code", body),
        ("note", "After"),
        ("code", ""),
    ]


@pytest.mark.parametrize(
    "line",
    [
        "```make``` runs it",
        "````a``` b",
        "**Bold** words",
        "Notes:",
        "1) not numbered by Bob",
    ],
)
def test_prose_after_a_code_block_stays_prose(line: str) -> None:
    task = parse_task(text(code("make"), row("continuation", line), note("Last")))
    assert task is not None
    assert [part.text for part in task.parts] == ["make", line, "Last"]


@pytest.mark.parametrize("info", ["", "x`y", "`x", "``x", "````x"])
@pytest.mark.parametrize("body", ["", "a\n\nNotes:", "a\n```\n\nb\n```", "````\n```"])
def test_a_fence_is_told_from_a_language_and_from_the_code(
    info: str, body: str
) -> None:
    """A language may start with backticks, and the code may hold a fence itself."""
    rows = [code(body, info=info), code("x"), note("Last")]
    for task in (parse_task(text(*rows)), parse_task(text(*drawer("The Goal", *rows)))):
        assert task is not None
        found = [(p.kind, p.info, p.text) for p in task.parts if p.kind != "drawer"]
        assert found == [
            ("code", info, body),
            ("code", "sh", "x"),
            ("note", "", "Last"),
        ]


@pytest.mark.parametrize("info", LANGUAGES)
def test_code_never_leaves_its_drawer(info: str) -> None:
    for between in ([], [code("x", info=info)], [row("continuation", "```a``` b")]):
        rows = [
            *drawer("Notes", code(DECOY, info=info), *between),
            *drawer("Empty"),
            *drawer("The Goal", note("One line", depth=1), code(DECOY, info=info)),
        ]
        task = parse_task(text(*rows))
        assert task is not None
        assert [part.text for part in task.of("drawer")] == ["Empty", "The Goal"]
        found = [(p.section, p.info, p.text) for p in task.of("code")]
        assert (found[0], found[-1]) == (
            ("Notes", info, DECOY),
            ("The Goal", info, DECOY),
        )
        assert [(p.section, p.text) for p in task.of("note")] == [
            ("The Goal", "One line")
        ]


def test_a_line_that_no_fence_closes_is_prose_and_not_a_language() -> None:
    body = "Title\n\nNotes:\n```foo```bar\n- a\n  ```\n\nThe Goal:\n- b"
    task = parse_task(body)
    assert task is not None
    assert [(part.section, part.kind) for part in task.parts] == [
        ("Notes", "continuation"),
        ("Notes", "note"),
        ("Notes", "continuation"),
        ("The Goal", "drawer"),
        ("The Goal", "note"),
    ]


def test_a_code_span_opens_no_block_that_a_later_fence_closes() -> None:
    line = "```make``` runs it"
    task = parse_task(text(code("make"), row("continuation", line), code("x", info="")))
    assert task is not None
    assert [part.text for part in task.parts] == ["make", line, "x"]


@pytest.mark.parametrize(
    ("line", "body"),
    [("````a``` b", "a\n```\n\nNotes:\n- b"), ("```js `x", "a\n\nNotes:\n- b")],
)
def test_prose_that_starts_like_a_fence_leaves_the_code_below_it_alone(
    line: str, body: str
) -> None:
    """Read as a fence, the line would end at the first one of the code."""
    for info in ("", "sh"):
        rows = [row("continuation", line), code(body, info=info), note("Last")]
        task = parse_task(text(*drawer("The Goal", *rows)))
        assert task is not None
        assert [(part.section, part.kind, part.text) for part in task.parts] == [
            ("The Goal", "drawer", "The Goal"),
            ("The Goal", "continuation", line),
            ("The Goal", "code", body),
            ("The Goal", "note", "Last"),
        ]


@pytest.mark.parametrize(
    "other",
    [
        "",
        "\n\nNotes:\n- x",
        "Title\nTask: a.md#^x · in a\nType: dev\nOne line too many",
        "Title\nNo metadata",
        "Title\n\nRelated\n- depends on Peer",
        "Title\n\n The Goal:\n- starts in the second column",
        "Title\n\nNotes:\n- a\n\nNotes:\n- b",
        "Title\n\nNotes:\n- a\n\nRequirements:\n1. [ ] b",
        "Title\n\nThe Goal:\n- a\n\nNotes:\n- b",
        "Title\n\nNOTES:\n- a",
        "Title\n\nThe Goal:\n- a\n\nLater:\n\nthe  goal:\n- b",
        "Title\n\nNotes:\n- a\n\n\nThe Goal:\n- b",
        "Title\n\nNotes:\n```sh\nnever closed\n\nstill open",
    ],
)
def test_text_of_another_shape_is_not_read(other: str) -> None:
    assert parse_task(other) is None


@pytest.mark.parametrize("title", ["Notes:", "```sh", "Ship: ```x```:"])
def test_the_first_line_is_always_the_title(title: str) -> None:
    task = parse_task(text(note("A"), title=title))
    assert task is not None
    assert (task.title, [part.text for part in task.parts]) == (title, ["A"])


@pytest.mark.parametrize(
    "body",
    [
        "Requirements:",
        "Notes:\n\nThe Goal:\n\nLater:",
        "Retired requirements:\n\nThe Goal:\n- a\n\nLater:",
    ],
)
def test_sections_without_rows_are_read(body: str) -> None:
    task = parse_task(f"Title\n\n{body}")
    assert task is not None
    drawers = [part.text for part in task.of("drawer")]
    assert drawers == [name for name in ("The Goal", "Later") if name in body]


SIGNED = {"stamp": "2026-12-20 10:19", "signer": "athena.x"}
#: Tasks with drawers: the rows, the sections of the text, and what each line reads as.
DRAWERS: dict[str, tuple[list[Any], str, list[tuple[str, str, str]]]] = {
    "built-in sections first, then drawers in task order": (
        [
            *drawer("Later", note("L")),
            req("1", "R"),
            *drawer("Ideas", note("I")),
            req("2", "D", state="dropped"),
            note("N"),
        ],
        "Requirements:\n1. [ ] R\n\nRetired requirements:\n2. [dropped] D\n\n"
        "Notes:\n- N\n\nLater:\n- L\n\nIdeas:\n- I",
        [
            ("Requirements", "requirement", "R"),
            ("Retired requirements", "requirement", "D"),
            ("Notes", "note", "N"),
            ("Later", "drawer", "Later"),
            ("Later", "note", "L"),
            ("Ideas", "drawer", "Ideas"),
            ("Ideas", "note", "I"),
        ],
    ),
    "a Notes drawer joins the loose notes": (
        [
            note("1"),
            *drawer("NOTES", note("2")),
            note("3"),
            *drawer("Notes", note("4")),
        ],
        "Notes:\n- 1\n- 2\n- 3\n- 4",
        [("Notes", "note", str(n)) for n in range(1, 5)],
    ),
    "one drawer spelled in two ways": (
        [*drawer("The Goal", note("A")), note("N"), *drawer("the  GOAL", note("B"))],
        "Notes:\n- N\n\nThe Goal:\n- A\n- B",
        [
            ("Notes", "note", "N"),
            ("The Goal", "drawer", "The Goal"),
            ("The Goal", "note", "A"),
            ("The Goal", "note", "B"),
        ],
    ),
    "drawers called like a built-in section": (
        [
            *drawer("requirements", note("A")),
            *drawer("Retired requirements", note("B")),
            *drawer("Requirements (drawer)", note("C")),
        ],
        "requirements (drawer):\n- A\n\nRetired requirements (drawer):\n- B\n\n"
        "Requirements (drawer) (drawer):\n- C",
        [
            ("requirements (drawer)", "drawer", "requirements (drawer)"),
            ("requirements (drawer)", "note", "A"),
            (
                "Retired requirements (drawer)",
                "drawer",
                "Retired requirements (drawer)",
            ),
            ("Retired requirements (drawer)", "note", "B"),
            (
                "Requirements (drawer) (drawer)",
                "drawer",
                "Requirements (drawer) (drawer)",
            ),
            ("Requirements (drawer) (drawer)", "note", "C"),
        ],
    ),
    "drawers that look alike once their links are hidden": (
        [
            *drawer("[private link] (drawer)"),
            *drawer("[[mail/a]]", note("A"), title=[peer(mail=True)]),
            *drawer("[[mail/b]]", note("B"), title=[peer(mail=True)]),
            *drawer("[[n|Notes]]", note("C"), title=[peer("Notes")]),
        ],
        "[private link] (drawer):\n\n[private link]:\n- A\n\n"
        "[private link] (drawer 2):\n- B\n\nNotes (drawer):\n- C",
        [
            ("[private link] (drawer)", "drawer", "[private link] (drawer)"),
            ("[private link]", "drawer", "[private link]"),
            ("[private link]", "note", "A"),
            ("[private link] (drawer 2)", "drawer", "[private link] (drawer 2)"),
            ("[private link] (drawer 2)", "note", "B"),
            ("Notes (drawer)", "drawer", "Notes (drawer)"),
            ("Notes (drawer)", "note", "C"),
        ],
    ),
    "drawers without rows": (
        [*drawer("Notes"), *drawer("The Goal"), *drawer("Later")],
        "Notes:\n\nThe Goal:\n\nLater:",
        [("The Goal", "drawer", "The Goal"), ("Later", "drawer", "Later")],
    ),
    "prose that goes on with the drawer's own line": (
        [
            *drawer("The Goal", row("continuation", "one"), row("continuation", "two")),
            note("N"),
            *drawer("Notes", row("continuation", "three")),
            *drawer("the goal", row("continuation", "Notes:"), note("A")),
        ],
        "Notes:\n- N\nthree\n\nThe Goal:\none two\nNotes:\n- A",
        [
            ("Notes", "note", "N"),
            ("Notes", "continuation", "three"),
            ("The Goal", "drawer", "The Goal"),
            ("The Goal", "continuation", "one two"),
            ("The Goal", "continuation", "Notes:"),
            ("The Goal", "note", "A"),
        ],
    ),
    "titles that look like something else": (
        [
            *drawer("What's next, and why?", note("A")),
            *drawer("```x``` first"),
            *drawer("- [ ] follow-ups"),
            *drawer("a:", note("B"), title=[peer("a:")]),
        ],
        "What's next, and why?:\n- A\n\n```x``` first:\n\n- [ ] follow-ups:\n\n"
        "a::\n- B",
        [
            ("What's next, and why?", "drawer", "What's next, and why?"),
            ("What's next, and why?", "note", "A"),
            ("```x``` first", "drawer", "```x``` first"),
            ("- [ ] follow-ups", "drawer", "- [ ] follow-ups"),
            ("a:", "drawer", "a:"),
            ("a:", "note", "B"),
        ],
    ),
    "every kind of row, each one level further left": (
        drawer(
            "The Goal",
            note("Signed", **SIGNED),
            note("Below", depth=2),
            note("Deeper", depth=3),
            check("Look", True),
            code("a\n\nNotes:\n- b"),
            subtask("Dig"),
            note([embed(1)]),
        ),
        "The Goal:\n- 2026-12-20 10:19 · athena.x — Signed\n  - Below\n    - Deeper\n"
        "- [x] Look\n```sh\na\n\nNotes:\n- b\n```\n- Subtask [ready]: Dig\n"
        "- image-1.png",
        [
            ("The Goal", "drawer", "The Goal"),
            ("The Goal", "note", "Signed"),
            ("The Goal", "note", "Below"),
            ("The Goal", "note", "Deeper"),
            ("The Goal", "checklist", "Look"),
            ("The Goal", "code", "a\n\nNotes:\n- b"),
            ("The Goal", "subtask", "Dig"),
            ("The Goal", "note", "image-1.png"),
        ],
    ),
}


@pytest.mark.parametrize("case", DRAWERS)
def test_a_drawer_reads_back_as_a_section(case: str) -> None:
    rows, sections, read = DRAWERS[case]
    files = ("a.png",) if "image-1" in sections else ()
    task = request(*rows, files=files)
    mirror = render_task_mirror(task, MirrorPolicy.bead)
    assert mirror.holds == ()
    head = "Plan the launch\nTask: bob.md#^launch · in bob ‹ dev"  # noqa: RUF001
    assert mirror.text == f"{head}\n\n{sections}"
    assert "\n\n".join(part.rendered for part in mirror.parts) == mirror.text
    # No row is lost: not a merged drawer, and not an empty one.
    assert set(mirror.parity.rows) == {item.id for item in task.snapshot.rows or ()}
    parsed = parse_task(mirror.text)
    assert parsed is not None
    assert [(part.section, part.kind, part.text) for part in parsed.parts] == read


def test_a_row_under_a_heading_has_no_owner() -> None:
    task = parse_task(
        text(
            note("N"), *drawer("The Goal", note("A"), note("B", depth=2)), *drawer("X")
        )
    )
    assert task is not None
    assert [(part.text, part.depth, part.parent) for part in task.parts] == [
        ("N", 1, None),
        ("The Goal", 1, None),
        ("A", 1, None),
        ("B", 2, 2),
        ("X", 1, None),
    ]


#: Words that look like something the renderer writes.
_WORDS = (
    "ship",
    "+2026",
    "[x]",
    "`code`",
    "**bold**",
    "—",
    "·",
    "1.",
    "-",
    "Notes:",
    "“quoted”",
    "[link withheld]",
)
#: Drawer titles as Bob sends them. Some are one drawer, or the name of a section.
_TITLES = (
    "What to check",
    "what  to CHECK",
    "Notes",
    "NOTES",
    "Requirements",
    "retired Requirements",
    "follow-ups",
    "What's next?",
    "```x``` first",
    "- [ ] later",
)


def _random_rows(rng: random.Random) -> list[Any]:
    def say() -> str:
        return " ".join(["go", *rng.choices(_WORDS, k=rng.randrange(6))])

    made: list[Any] = []
    in_drawer = False
    for _ in range(rng.randrange(12)):
        owners = [
            item["depth"]
            for item in made[-1:]
            if item["role"] not in ("code", "continuation", "subtask")
        ]
        depth = rng.randint(1, (owners[0] if owners else 0) + 1)
        role = rng.choice(
            ["req", "note", "drawer", "checklist", "code", "subtask", "continuation"]
        )
        if depth == 1:
            in_drawer = role == "drawer"
        elif role == "drawer":
            role = "note"
        elif role == "req" and in_drawer:
            role = "checklist"
        if role == "req":
            state = rng.choice(["pending", "pending", "met", "dropped"])
            born = rng.choice([{}, {"created_at": "2026-12-20T10:18"}])
            path = ".".join(["1"] * depth)
            made.append(req(path, say(), state=state, **born))
        elif role == "code":
            lines = rng.choices(["", "Notes:", "```", "  x", "- y"], k=rng.randrange(6))
            made.append(code("\n".join(lines), depth=depth))
        elif role == "note":
            stamp = rng.choice(
                [
                    {},
                    {"stamp": "2026-12-20 10:19"},
                    {"stamp": "2026-12-20 10:19", "signer": "athena.x.1"},
                ]
            )
            made.append(note(say(), depth=depth, **stamp))
        elif role == "checklist":
            made.append(row(role, say(), depth=depth, checked=rng.random() < 0.5))
        elif role == "drawer":
            made += drawer(rng.choice(_TITLES))
        elif role == "subtask":
            made.append(row(role, say(), depth=depth, title="s", lane="next"))
        else:
            made.append(row(role, say(), depth=depth))
    return made


def _expected(task: AgentRequest) -> list[dict[str, Any]]:
    """What each row should read as, told from the wire and not from the text."""
    sections: dict[str, list[dict[str, Any]]] = {name: [] for name in BUILT_IN_SECTIONS}
    headings = {"NOTES": "Notes"}
    made: dict[str | None, dict[str, Any]] = {}
    #: The row whose own words the next continuation goes on with, if any.
    open_row: str | None = ""
    for item in task.snapshot.rows or ():
        above = made.get(item.parent)
        section = above["section"] if above else "Notes"
        entry = {"kind": item.role, "born": "", "above": above, "depth": 1}
        if item.role == "drawer":
            title = " ".join((item.name or "").split())
            named = f"{title} (drawer)" if title.capitalize() in sections else title
            section = headings.setdefault(title.upper(), named)
            entry |= {"section": section, "text": section}
            sections.setdefault(section, [entry])
            made[item.id], open_row = entry, ""
            continue
        if item.role == "req":
            section = "Requirements"
            if item.state != "pending":
                section = "Retired requirements"
            entry["kind"] = "requirement"
        said = item.text if item.role == "code" else item.parts[0].text
        if item.role == "continuation":
            if open_row == item.parent:
                sections[section][-1]["text"] += f" {said}"
                continue
            open_row = item.parent
        else:
            open_row = "" if item.role == "code" else item.id
        if above and above["kind"] != "drawer":
            entry["depth"] = above["depth"] + 1
        born = (item.created_at or item.stamp or "").replace("T", " ")
        made[item.id] = entry | {"section": section, "text": said, "born": born}
        sections[section].append(made[item.id])
    return [entry for rows in sections.values() for entry in rows]


def test_whatever_the_renderer_writes_is_read_back() -> None:
    rng = random.Random(16)
    for _ in range(1500):
        rows = _random_rows(rng)
        task = request(*rows)
        mirror = render_task_mirror(task, MirrorPolicy.bead)
        assert mirror.holds == ()
        assert "\n\n".join(part.rendered for part in mirror.parts) == mirror.text
        parsed = parse_task(mirror.text)
        assert parsed is not None, mirror.text
        wanted = _expected(task)
        for key in ("section", "kind", "text", "born", "depth"):
            assert [getattr(part, key) for part in parsed.parts] == [
                entry[key] for entry in wanted
            ], mirror.text
        for part, entry in zip(parsed.parts, wanted, strict=True):
            above = entry["above"]
            if above is None or above["kind"] == "drawer":
                assert part.parent is None, mirror.text
            elif above["section"] == entry["section"]:
                assert part.parent is not None, mirror.text
                assert wanted[part.parent] is above, mirror.text
        assert not compare_asks(mirror.text, mirror.text).update


# --------------------------------------------------------------------------- #
# What counts as a change
# --------------------------------------------------------------------------- #

FAST = req("1", "Make launches fast", created_at="2026-12-20T10:18")
#: Each edit, as the rows before, the rows after, and the lines the agent reads.
REMINDED: dict[str, tuple[str, str, list[str]]] = {
    "title": (
        text(title="Plan the launch"),
        text(title="Plan the relaunch"),
        ["~ Title", "    was: Plan the launch", "    now: Plan the relaunch"],
    ),
    "requirement added": (
        text(FAST),
        text(FAST, req("2", "Show the old value")),
        ["+ Requirement 2: Show the old value"],
    ),
    "nested requirement added": (
        text(FAST),
        text(FAST, req("1.1", "On both servers")),
        ["+ Requirement 1.1: On both servers"],
    ),
    "requirement reworded beyond recognition": (
        text(FAST),
        text(req("1", "Ninety seconds at most", created_at="2026-12-20T10:18")),
        [
            "~ Requirement 1",
            "    was: Make launches fast",
            "    now: Ninety seconds at most",
        ],
    ),
    "requirement without a birth minute reworded": (
        text(req("1", "Keep the log short"), req("2", "Ship it")),
        text(req("1", "Ship it"), req("2", "Keep the log very short")),
        [
            "~ Requirement 2",
            "    was: Keep the log short",
            "    now: Keep the log very short",
        ],
    ),
    "requirement without a birth minute replaced": (
        text(req("1", "Ship it"), req("2", "Use polling")),
        text(req("1", "Ship it"), req("2", "Watch one file")),
        ["~ Requirement 2", "    was: Use polling", "    now: Watch one file"],
    ),
    "requirement replaced by a later one": (
        text(FAST),
        text(req("1", "Make launches cheap", created_at="2026-12-21T09:00")),
        [
            "+ Requirement 1: Make launches cheap",
            "- Requirement 1: Make launches fast",
        ],
    ),
    "requirement dropped": (
        text(FAST, note("Why", depth=2)),
        text(FAST | {"state": "dropped"}, note("Why", depth=2)),
        [
            "~ Requirement 1",
            "    was: [ ] Make launches fast",
            "    now: [dropped] Make launches fast",
        ],
    ),
    "requirement removed": (
        text(req("1", "Ship it"), req("2", "Test it")),
        text(req("1", "Test it")),
        ["- Requirement 1: Ship it"],
    ),
    "note added": (
        text(note("Keep this")),
        text(note("New"), note("Keep this")),
        ["+ Note: New"],
    ),
    "note reworded": (
        text(note("Try polling", stamp="2026-12-20 10:19")),
        text(note("Watch a file", stamp="2026-12-20 10:19")),
        ["~ Note", "    was: Try polling", "    now: Watch a file"],
    ),
    "note continued": (
        text(note("Try polling first"), note("Last")),
        text(
            note("Try polling first"),
            row("continuation", "today", depth=2),
            note("Last"),
        ),
        ["~ Note", "    was: Try polling first", "    now: Try polling first today"],
    ),
    "note removed": (
        text(note("Try polling first"), note("Last")),
        text(note("Last")),
        ["- Note: Try polling first"],
    ),
    "note from another agent": (
        text(),
        text(note("Mind the gap", stamp="2026-12-20 10:19", signer="athena.other")),
        ["+ Note: Mind the gap"],
    ),
    "checklist item checked": (
        text(check("Draft"), check("Send")),
        text(check("Draft", True), check("Send")),
        ["~ Checklist item", "    was: [ ] Draft", "    now: [x] Draft"],
    ),
    "checklist items added": (
        text(check("Draft")),
        text(check("Draft"), check("Send"), check("Rest", True)),
        ["+ Checklist item: Send", "+ Checklist item: [x] Rest"],
    ),
    "section added": (
        text(),
        text(*drawer("What to verify", note("It"))),
        ["+ Section: What to verify", "+ Note in “What to verify”: It"],
    ),
    "section renamed": (
        text(*drawer("The goal", note("It"))),
        text(*drawer("The real goal", note("It"))),
        ["~ Section", "    was: The goal", "    now: The real goal"],
    ),
    "section removed": (
        text(note("A"), *drawer("Ideas", note("It"), code("ls"))),
        text(note("A")),
        [
            "- Section: Ideas",
            "- Note in “Ideas”: It",
            "- Code block (sh) in “Ideas”: ls",
        ],
    ),
    "note reworded in a section": (
        text(*drawer("The Goal", note("Badges fit one line"))),
        text(*drawer("The Goal", note("Badges fit two lines"))),
        [
            "~ Note in “The Goal”",
            "    was: Badges fit one line",
            "    now: Badges fit two lines",
        ],
    ),
    "note moved and reworded": (
        text(*drawer("The Goal", note("Badges fit one line")), *drawer("Later")),
        text(*drawer("The Goal"), *drawer("Later", note("Badges fit two lines"))),
        [
            "~ Note in “Later”",
            "    was: Badges fit one line",
            "    now: Badges fit two lines",
        ],
    ),
    "note added to the Notes drawer": (
        text(*drawer("Notes", note("A"))),
        text(*drawer("Notes", note("A"), note("B"))),
        ["+ Note: B"],
    ),
    "checklist item checked in a section": (
        text(*drawer("The Goal", check("Draft"))),
        text(*drawer("The Goal", check("Draft", True))),
        ["~ Checklist item in “The Goal”", "    was: [ ] Draft", "    now: [x] Draft"],
    ),
    "prose under a section's title": (
        text(*drawer("The Goal")),
        text(*drawer("The Goal", row("continuation", "in one line"))),
        ["+ Text in “The Goal”: in one line"],
    ),
    "code changed": (
        text(code("set -e\nmake fast\necho done")),
        text(code("set -e\nmake quick\necho done")),
        ["~ Code block (sh)", "    was: make fast", "    now: make quick"],
    ),
    "code gained a line": (
        text(code("set -e\nmake")),
        text(code("set -e\nmake\necho ok")),
        ["~ Code block (sh)", "    was: (nothing)", "    now: echo ok"],
    ),
    "code added": (
        text(),
        text(code("a\n  b", info="")),
        ["+ Code block:", "    a", "      b"],
    ),
    "subtask added": (
        text(),
        text(subtask("Order parts")),
        ["+ Subtask: Order parts"],
    ),
    "subtask done": (
        text(subtask("Order parts", "next")),
        text(subtask("Order parts", "done")),
        ["~ Subtask", "    was: [next] Order parts", "    now: [done] Order parts"],
    ),
    "picture added": (
        text(note("See")),
        text(note([*words("See "), embed(1)]), files=("a.png",)),
        ["~ Note", "    was: See", "    now: See image-1.png"],
    ),
    "picture replaced": (
        text(note([embed(1)]), files=("a.png",)),
        text(note([embed(1)]), files=("a.png",), attachment_labels={1: "image-2.png"}),
        ["+ Note: image-2.png", "- Note: image-1.png"],
    ),
}


@pytest.mark.parametrize("edit", REMINDED)
def test_an_edit_to_what_the_task_asks_for_reminds(edit: str) -> None:
    old, new, lines = REMINDED[edit]
    changes = compare_asks(old, new)
    assert changes.remind and changes.update and not changes.replaced
    assert told(changes) == lines


BUSY = (FAST, req("1.1", "On both servers"), req("2", "Log it"), note("A"), note("B"))
#: Edits that leave what the task asks for alone.
QUIET: dict[str, tuple[str, str]] = {
    "due date, priority, schedule and tags": (
        text(*BUSY, metadata={"due": "2026-12-23", "tags": ["#work"]}),
        text(
            *BUSY,
            metadata={"priority": "high", "scheduled": "2026-12-21", "tags": ["#x"]},
        ),
    ),
    "moved to another note, or given a block ID": (
        text(*BUSY),
        text(*BUSY, locator="garden.md#^other", chain=("garden",)),
    ),
    "the task's own lane, as when it is done or canceled": (
        text(*BUSY, lane="ready"),
        text(*BUSY, lane="done"),
    ),
    "a subtask's lane": (
        text(subtask("Order parts", "ready")),
        text(subtask("Order parts", "in_progress")),
    ),
    "rows moved": (
        text(*BUSY),
        text(req("1", "Log it"), FAST | {"path": "2"}, req("2.1", "On both servers"))
        + "\n\nNotes:\n- B\n- A",
    ),
    "a nested requirement moved to the top": (
        text(FAST, req("1.1", "On both servers")),
        text(FAST, req("2", "On both servers")),
    ),
    "a note moved to another section": (
        text(note("A"), *drawer("The Goal", note("B")), *drawer("Later")),
        text(*drawer("The Goal", note("A")), *drawer("Later", note("B"))),
    ),
    "sections moved": (
        text(*drawer("The Goal", note("A")), *drawer("Later", note("B"))),
        text(*drawer("Later", note("B")), *drawer("The Goal", note("A"))),
    ),
    "a note dated later": (text(note("A")), text(note("A", stamp="2026-12-20 10:19"))),
    "a code block's language": (
        text(code("ls", info="sh")),
        text(code("ls", info="zsh")),
    ),
}


@pytest.mark.parametrize("edit", QUIET)
def test_any_other_edit_waits_for_the_next_real_change(edit: str) -> None:
    old, new = QUIET[edit]
    changes = compare_asks(old, new)
    assert changes == AskChanges()
    assert not changes.remind and not changes.update
    assert update_note(changes) is None


@pytest.mark.parametrize("info", LANGUAGES)
def test_an_edit_below_code_in_another_drawer_names_its_own(info: str) -> None:
    above = drawer("Notes", code(DECOY, info=info))
    old = text(*above, *drawer("The Goal", note("One line")))
    new = text(*above, *drawer("The Goal", note("One line"), note("No wrapping")))
    changes = compare_asks(old, new)
    assert (changes.update, changes.remind) == (True, True)
    assert told(changes) == ["+ Note in “The Goal”: No wrapping"]


def test_filing_loose_notes_into_the_notes_drawer_changes_nothing() -> None:
    rows = [note("A", **SIGNED), note("B", depth=2), code("ls")]
    assert text(*rows) == text(*drawer("Notes", *rows))


@pytest.mark.parametrize("dated", [{}, {"stamp": "2026-12-20 10:19"}])
def test_the_twin_that_was_deleted_is_the_one_named(dated: dict[str, Any]) -> None:
    """Two drawers can hold the same words. The other one's row went nowhere."""
    twin = note("Retry", **dated)

    def task(*, one: bool, two: bool, name: str = "The first try") -> str:
        fill = [note(f"Filler {n}") for n in range(3)]
        return text(
            *drawer(name, *([twin] if one else []), *fill),
            *drawer("Second", *([twin] if two else [])),
        )

    both = task(one=True, two=True)
    assert told(compare_asks(both, task(one=False, two=True))) == [
        "- Note in “The first try”: Retry"
    ]
    assert told(compare_asks(both, task(one=True, two=False))) == [
        "- Note in “Second”: Retry"
    ]
    assert told(compare_asks(task(one=False, two=True), both)) == [
        "+ Note in “The first try”: Retry"
    ]
    # A drawer that was renamed is still the same place.
    renamed = task(one=True, two=False, name="The first attempt")
    assert told(compare_asks(both, renamed)) == [
        "~ Section",
        "    was: The first try",
        "    now: The first attempt",
        "- Note in “Second”: Retry",
    ]


def test_two_identical_requirements_are_two_requirements() -> None:
    twins = [req("1", "Retry"), req("2", "Retry")]
    assert told(compare_asks(text(*twins), text(req("1", "Retry")))) == [
        "- Requirement 2: Retry"
    ]
    assert told(compare_asks(text(req("1", "Retry")), text(*twins))) == [
        "+ Requirement 2: Retry"
    ]
    born = [item | {"created_at": "2026-12-20T10:18"} for item in twins]
    reworded = [born[0], born[1] | {"parts": words("Retry twice")}]
    assert told(compare_asks(text(*born), text(*reworded))) == [
        "~ Requirement 2",
        "    was: Retry",
        "    now: Retry twice",
    ]


def test_requirements_born_together_pair_by_their_words() -> None:
    def born(path: str, said: str) -> Any:
        return req(path, said, created_at="2026-12-20T10:18")

    old = text(born("1", "Alpha beta"), born("2", "Gamma delta"), born("3", "Epsilon"))
    new = text(born("1", "Gamma delta now"), born("2", "Epsilon"))
    assert told(compare_asks(old, new)) == [
        "~ Requirement 1",
        "    was: Gamma delta",
        "    now: Gamma delta now",
        "- Requirement 1: Alpha beta",
    ]


def test_text_that_cannot_be_read_is_replaced_as_a_whole() -> None:
    old = "Plan the launch\n\nRelated\n- depends on “Peer”"
    changes = compare_asks(old, text(FAST))
    assert changes == AskChanges(replaced=True)
    assert changes.remind and changes.update
    assert update_note(changes) == (
        "Bob task updated\n\n"
        "The task text was replaced.\n\n"
        "The Bob Task section is the current version."
    )
    assert compare_asks(old, f"{old}\n") == AskChanges()


# --------------------------------------------------------------------------- #
# The bead's own agents
# --------------------------------------------------------------------------- #


def _mine(said: str, minute: str = "10:30", signer: str = f"athena.{MINE}") -> Any:
    return note(said, stamp=f"2026-12-20 {minute}", signer=signer)


@pytest.mark.parametrize("signer", [MINE, f"athena.{MINE}", f"apollo.{MINE}"])
def test_an_agents_own_note_updates_the_bead_without_a_reminder(signer: str) -> None:
    with_note = text(
        note("A"), _mine("Found it", signer=signer), note("Detail", depth=2)
    )
    without = text(note("A"))
    mine = [_mine("Found it", signer=signer), note("Detail", depth=2)]
    in_drawer = text(*drawer("Log", *mine)), text(*drawer("Log"))
    for one, two in ((without, with_note), in_drawer):
        for old, new in ((one, two), (two, one)):
            changes = compare_asks(old, new, own_agents={MINE})
            assert changes == AskChanges(own=2)
            assert changes.update and not changes.remind
            assert update_note(changes) is None
            assert compare_asks(old, new).remind


def test_an_agents_reworded_note_is_its_own_change() -> None:
    old, new = text(_mine("Found it")), text(_mine("Fixed it"))
    assert compare_asks(old, new, own_agents={MINE}) == AskChanges(own=1)


@pytest.mark.parametrize("signer", [f"athena.{MINE}.land", "athena.x-bob-cli-7", "bob"])
def test_a_similar_name_is_another_agent(signer: str) -> None:
    changes = compare_asks(text(), text(_mine("Hi", signer=signer)), own_agents={MINE})
    assert told(changes) == ["+ Note: Hi"]


def test_a_reply_under_an_agents_note_reminds() -> None:
    old = text(_mine("Shall I use polling?"))
    new = text(_mine("Shall I use polling?"), note("No, watch a file", depth=2))
    changes = compare_asks(old, new, own_agents={MINE})
    assert told(changes) == ["+ Note: No, watch a file"]
    # Signed or dated by somebody else, it is a reply even when both are new.
    for facts in (
        {"stamp": "2026-12-20 10:31"},
        {"stamp": "2026-12-20", "signer": "z"},
    ):
        new = text(_mine("Shall I?"), note("No", depth=2, **facts))
        changes = compare_asks(text(), new, own_agents={MINE})
        assert told(changes) == ["+ Note: No"]
        assert changes.own == 1


def test_an_agents_note_never_hides_the_one_it_replaced() -> None:
    old = text(note("Use polling for the first version"))
    new = text(_mine("Use polling for the next version"))
    changes = compare_asks(old, new, own_agents={MINE})
    assert told(changes) == ["- Note: Use polling for the first version"]
    assert changes.own == 1


# --------------------------------------------------------------------------- #
# Links to other tasks
# --------------------------------------------------------------------------- #


def _after(*links: dict[str, Any], **names: Any) -> MirrorRender:
    parts = words("After ")
    for link in links:
        parts += [link, *words(" and ")]
    return rendered(note([*parts, *words("tea")]), **names)


@pytest.mark.parametrize(
    ("before", "now"),
    [
        ({}, {"bound_beads": {PEER: "k3"}}),
        ({}, {"linked_titles": {PEER: "Dig the beds"}}),
        ({"linked_titles": {PEER: "Dig the beds"}}, {}),
        (
            {"linked_titles": {PEER: "Dig the beds"}},
            {"linked_titles": {PEER: "Dig two beds"}, "bound_beads": {PEER: "k3"}},
        ),
    ],
)
def test_another_tasks_new_title_or_bead_is_no_change(
    before: dict[str, Any], now: dict[str, Any]
) -> None:
    old, new = _after(peer(), **before), _after(peer(), **now)
    assert old.text != new.text
    assert compare_asks(old.text, new.text, task_links=new.task_links) == AskChanges()


def test_a_link_in_the_title_is_read_the_same_way() -> None:
    title = [*words("Finish "), peer("the beds")]
    old = rendered(title=title)
    new = rendered(title=title, bound_beads={PEER: "k3"})
    assert new.task_links == (TaskLinkText("the beds (bead:k3)", "the beds"),)
    assert compare_asks(old.text, new.text, task_links=new.task_links) == AskChanges()


def test_a_link_in_a_drawers_title_is_read_the_same_way() -> None:
    rows = drawer("After [[garden]]", note("Rest"), title=[*words("After "), peer()])
    old, new = rendered(*rows), rendered(*rows, linked_titles={PEER: "Dig"})
    assert "\n\nAfter “Dig”:\n- Rest" in new.text
    assert compare_asks(old.text, new.text, task_links=new.task_links) == AskChanges()


def test_words_around_a_link_still_count() -> None:
    titles = {PEER: "Dig the beds", "garden.md#^two": "Buy seeds"}
    one, two = peer(), peer(locator="garden.md#^two")
    old = _after(one, two, linked_titles=titles)
    new = _after(one, linked_titles=titles)
    changes = compare_asks(old.text, new.text, task_links=new.task_links)
    assert told(changes) == [
        "~ Note",
        "    was: After “Dig the beds” and “Buy seeds” and tea",
        "    now: After “Dig the beds” and tea",
    ]


def test_a_link_to_another_bead_counts() -> None:
    old = _after(peer(), linked_titles={PEER: "Dig"}, bound_beads={PEER: "k3"})
    new = _after(peer(), linked_titles={PEER: "Sow"}, bound_beads={PEER: "k4"})
    assert compare_asks(old.text, new.text, task_links=new.task_links).remind


# --------------------------------------------------------------------------- #
# Links to reports
# --------------------------------------------------------------------------- #


def study(
    display: str = "cache", *, task: bool = False, **changes: Any
) -> dict[str, Any]:
    """A link to a report's note, or to its reading task."""
    link = peer(display)
    link["target"] |= {"stem": "cache", "report": report(**changes)}
    if not task:
        link["target"] |= {"kind": "note", "locator": None}
    return link


def says(facts: str = FACTS, **changes: Any) -> dict[Report, str]:
    found = Report.from_json(report(**changes))
    assert found is not None
    return {found: facts}


#: Every way the words of one and the same report can read on a bead.
READINGS: dict[str, dict[str, Any]] = {
    "plain": {},
    "withheld": {"public_reports": frozenset()},
    "title": {"linked_titles": {PEER: "Read it"}},
    "bead": {"linked_titles": {PEER: "Read it"}, "bound_beads": {PEER: "k3"}},
    "words": {"report_facts": says()},
    "renamed": {"report_facts": says(f"report in basalt · research:{PATH}")},
    "all": {
        "linked_titles": {PEER: "Read it now"},
        "bound_beads": {PEER: "k3"},
        "report_facts": says(),
    },
}


@pytest.mark.parametrize("task", [False, True])
@pytest.mark.parametrize("display", ["cache", "the study"])
@pytest.mark.parametrize("before", READINGS)
@pytest.mark.parametrize("now", READINGS)
def test_where_a_report_is_never_counts_as_an_edit(
    before: str, now: str, display: str, task: bool
) -> None:
    link = study(display, task=task)
    old, new = _after(link, **READINGS[before]), _after(link, **READINGS[now])
    assert compare_asks(old.text, new.text, task_links=new.task_links) == AskChanges()


def test_a_report_with_a_new_title_or_a_new_address_is_no_change() -> None:
    old = _after(study(), report_facts=says())
    new = _after(
        study(title="Why the cache goes stale"),
        report_facts=says(title="Why the cache goes stale"),
    )
    assert TITLE in old.text and "Why the cache" in new.text
    assert compare_asks(old.text, new.text, task_links=new.task_links) == AskChanges()
    # Bob had no address for it when the bead was drafted.
    before = _after(study(repo=None))
    assert "research:" not in before.text
    assert compare_asks(before.text, new.text, task_links=new.task_links) == (
        AskChanges()
    )


OTHER = {"repo": {**report()["repo"], "path": "202611/heap/heap.md"}}


@pytest.mark.parametrize("task", [False, True])
@pytest.mark.parametrize("display", ["cache", "the study"])
@pytest.mark.parametrize("found", [True, False])
def test_another_report_counts(display: str, task: bool, found: bool) -> None:
    """Even when the lookup of the new one failed: Bob has its address anyway."""
    old = _after(study(display, task=task), report_facts=says())
    facts = says("report in atlas · research:202611/heap/heap.md", **OTHER)
    new = _after(
        study(display, task=task, **OTHER), report_facts=facts if found else {}
    )
    assert compare_asks(old.text, new.text, task_links=new.task_links).remind


def test_the_same_path_in_another_project_is_another_report() -> None:
    changes = {"title": "How big the heap gets"}
    old = _after(study(), report_facts=says())
    new = _after(
        study(**changes),
        report_facts=says(f"report in basalt · research:{PATH}", **changes),
    )
    assert compare_asks(old.text, new.text, task_links=new.task_links).remind


def test_a_link_that_leaves_the_report_counts() -> None:
    old = _after(study(), report_facts=says())
    note_link = study()
    del note_link["target"]["report"]
    for link in (note_link, peer()):
        new = _after(link, linked_titles={PEER: "Dig the beds"})
        assert compare_asks(old.text, new.text, task_links=new.task_links).remind
    # Words that only look like a title were Bryan's own.
    new = _after(study())
    changes = compare_asks(text(note("After “x” and tea")), new.text)
    assert changes.remind
    assert compare_asks(
        text(note("After “x” and tea")), new.text, task_links=new.task_links
    ).remind


def test_a_report_title_with_quotes_can_still_be_told_apart() -> None:
    changes = {"title": "What “stale” means"}
    old = _after(study(**changes), report_facts=says(**changes))
    new = _after(study(**changes))
    assert "“What ‘stale’ means” (report in" in old.text  # noqa: RUF001
    assert compare_asks(old.text, new.text, task_links=new.task_links) == AskChanges()


# --------------------------------------------------------------------------- #
# The note
# --------------------------------------------------------------------------- #


def test_the_note_reads_as_designed() -> None:
    old = text(FAST, req("2", "Log it"), note("Try polling first"))
    new = text(
        req(
            "1",
            "Make launches start within 90 seconds of the tag",
            created_at="2026-12-20T10:18",
        ),
        req("2", "Log it"),
        req("3", "Show the old and the new value when a field changes."),
    )
    assert update_note(compare_asks(old, new)) == (
        "Bob task updated\n"
        "\n"
        "```text\n"
        "+ Requirement 3: Show the old and the new value when a field changes.\n"
        "~ Requirement 1\n"
        "    was: Make launches fast\n"
        "    now: Make launches start within 90 seconds of the tag\n"
        "- Note: Try polling first\n"
        "```\n"
        "\n"
        "The Bob Task section is the current version."
    )


def test_new_files_are_attached_below_the_note() -> None:
    changes = compare_asks(text(), text(note([embed(1)]), files=("a.png",)))
    body = update_note(changes, ["image-1.png", "pdf-1.pdf"])
    assert body is not None
    assert body.endswith(
        "current version.\n\n@attachment:image-1.png\n@attachment:pdf-1.pdf"
    )


def test_the_note_of_an_epic_says_whose_task_it_means() -> None:
    said = "The Bob Task section is mine."
    body = update_note(compare_asks(text(), text(note(said))), ["image-1.png"])
    assert body is not None
    found = note_for_epic(body, "bob-cli-7")
    # The task's own words stay as they are.
    assert said in found and found.count("bob-cli-7") == 1
    assert found.endswith(
        "The Bob Task section of bob-cli-7 is the current version."
        "\n\n@attachment:image-1.png"
    )
    assert "Bob Task section of bob-cli-7 is as it was" in note_for_epic(
        DONE_NOTE, "bob-cli-7"
    )
    assert note_for_epic("Something else.", "bob-cli-7") == "Something else."


def test_a_long_note_stops_after_whole_changes() -> None:
    many = [note(f"Item {n}") for n in range(30)]
    lines = told(compare_asks(text(), text(*many)))
    assert len(lines) == NOTE_LINES + 1
    assert lines[-2:] == ["+ Note: Item 19", "and 10 more"]
    # A change is never cut in half: six of three lines each leave two lines free.
    old = [note(f"Item {n}", stamp=f"2026-12-20 10:{n:02}") for n in range(8)]
    new = [item | {"parts": words(f"Thing {n}")} for n, item in enumerate(old)]
    lines = told(compare_asks(text(*old), text(*new)))
    assert lines[-2:] == ["    now: Thing 5", "and 2 more"]
    exact = told(compare_asks(text(), text(*many[:NOTE_LINES])))
    assert len(exact) == NOTE_LINES and "more" not in exact[-1]


def test_a_long_code_block_is_cut_on_each_side() -> None:
    old = "\n".join(f"old {n}" for n in range(9))
    new = "\n".join(f"new {n}" for n in range(9))
    lines = told(compare_asks(text(code(old)), text(code(new, info="py"))))
    assert len(lines) == 2 * CODE_LINES + 2
    same = "\n".join(f"same {n}" for n in range(9))
    lines = told(
        compare_asks(text(code(f"{same}\n{old}")), text(code(f"{same}\n{new}")))
    )
    assert lines[0] == "~ Code block (sh)"
    assert len(lines) == 1 + 2 * CODE_LINES
    assert lines[1:3] == ["    was: old 0", "         old 1"]
    assert lines[CODE_LINES] == "         … 4 more lines"


def test_fences_inside_the_note_never_close_it() -> None:
    new = text(note("Use ````text```` here"), code("echo '```'\n@attachment:x #plan"))
    body = update_note(compare_asks(text(), new))
    assert body is not None
    assert "\n`````text\n+ Note: Use ````text```` here\n" in body
    assert body.count("`````") == 2


def test_a_note_holds_no_more_than_the_beads_text_does() -> None:
    secret = peer("diary") | {}
    secret["target"] = secret["target"] | {"chain_stems": ["journal"]}
    task = request(note([*words("See "), secret, *words(" at [[raw]]")]))
    new = render_task_mirror(task, MirrorPolicy.bead, private_sources=["journal"])
    body = update_note(compare_asks(text(), new.text, task_links=new.task_links))
    assert body is not None and "See [private link] at [link withheld]" in body
    assert new.task_links == ()
    assert not leaks_links(body)


def test_task_text_stays_out_of_every_repr() -> None:
    old = text(note("Hush"), *drawer("Whisper", note("Psst")), title="Quiet")
    new = text(note("Loud words"), *drawer("Shout", note("Hey")))
    parsed = parse_task(old)
    assert isinstance(parsed, ParsedTask)
    shown = repr(parsed) + repr(parsed.parts) + repr(compare_asks(old, new))
    for said in ("Hush", "Quiet", "Loud", "launch", "Whisper", "Psst", "Shout", "Hey"):
        assert said not in shown
