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
    MirrorPolicy,
    MirrorRender,
    TaskLinkText,
    render_task_mirror,
)
from bob_sase.models import AgentRequest
from fakes.fake_bob import fixture_json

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


def subtask(text: str, lane: str = "ready") -> Any:
    return row("subtask", text, title=text, lane=lane, locator="bob.md#^sub")


def embed(n: int) -> dict[str, Any]:
    return {"t": "embed", "attachment": n}


def peer(display: str = "garden", locator: str = PEER) -> dict[str, Any]:
    return {
        "t": "link",
        "display": display,
        "target": {
            "kind": "task",
            "stem": "garden",
            "locator": locator,
            "chain_stems": ["garden"],
            "agent_stems": [],
            "mail": False,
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
        for key in ("bound_beads", "linked_titles", "attachment_labels")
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
        ),
        TaskPart(
            "note",
            "Publish automatically, without a gate. Include claims too.",
            depth=2,
            parent=0,
            born="2026-12-20 10:19",
            signer="Bryan",
        ),
        TaskPart(
            "requirement",
            "Check retry behavior",
            depth=2,
            parent=0,
            number="1.1",
            state="pending",
        ),
        TaskPart("requirement", "Private only", number="2", state="dropped"),
        TaskPart("drawer", "**What to verify**"),
        TaskPart("checklist", "First draft image-2.jpg", 2, 4, state="x"),
        TaskPart("checklist", "Redo image-1.png", 2, 4),
        TaskPart("code", "  echo '```'\n  echo '$(inert)'", 2, 4, info="sh"),
        TaskPart("subtask", "Check links", state="next"),
        TaskPart(
            "note", "See [private link] for details web <https://private.example>"
        ),
        TaskPart("note", "[remote media withheld] [embedded note withheld]"),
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


def test_a_fence_info_with_backticks_still_opens_a_block() -> None:
    task = parse_task(text(code("a\n\nb", info="x`y"), note("Last")))
    assert task is not None
    assert [(p.kind, p.info, p.text) for p in task.parts] == [
        ("code", "x`y", "a\n\nb"),
        ("note", "", "Last"),
    ]


@pytest.mark.parametrize(
    "other",
    [
        "",
        "\n\nNotes:\n- x",
        "Title\nTask: a.md#^x · in a\nType: dev\nOne line too many",
        "Title\nNo metadata",
        "Title\n\nRelated:\n- depends on Peer",
        "Title\n\nNotes:",
        "Title\n\nNotes:\n- a\n\nNotes:\n- b",
        "Title\n\nNotes:\n- a\n\nRequirements:\n1. [ ] b",
        "Title\n\nNotes:\n```sh\nnever closed\n\nstill open",
    ],
)
def test_text_of_another_shape_is_not_read(other: str) -> None:
    assert parse_task(other) is None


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


def _random_rows(rng: random.Random) -> list[Any]:
    def say() -> str:
        return " ".join(["go", *rng.choices(_WORDS, k=rng.randrange(6))])

    made: list[Any] = []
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
            made.append(row(role, "What to check", depth=depth, name="What to check"))
        elif role == "subtask":
            made.append(row(role, say(), depth=depth, title="s", lane="next"))
        else:
            made.append(row(role, say(), depth=depth))
    return made


def _expected(task: AgentRequest) -> list[tuple[str, str, str]]:
    """What each row should read as, told from the wire and not from the text."""
    sections: dict[str, list[tuple[str, str, str]]] = {
        "active": [],
        "retired": [],
        "notes": [],
    }
    section_of: dict[str | None, str] = {None: "notes"}
    #: The row whose own words the next continuation goes on with, if any.
    open_row: str | None = ""
    for item in task.snapshot.rows or ():
        section = section_of[item.parent]
        if item.role == "req":
            section = "active" if item.state == "pending" else "retired"
        section_of[item.id] = section
        said = item.text if item.role == "code" else item.parts[0].text
        if item.role == "continuation":
            if open_row == item.parent:
                kind, start, born = sections[section].pop()
                sections[section].append((kind, f"{start} {said}", born))
                continue
            open_row = item.parent
        else:
            open_row = "" if item.role == "code" else item.id
        kind = "requirement" if item.role == "req" else item.role
        said = f"**{said}**" if item.role == "drawer" else said
        born = (item.created_at or item.stamp or "").replace("T", " ")
        sections[section].append((kind, said, born))
    return [entry for rows in sections.values() for entry in rows]


def test_whatever_the_renderer_writes_is_read_back() -> None:
    rng = random.Random(16)
    for _ in range(1500):
        rows = _random_rows(rng)
        task = request(*rows)
        mirror = render_task_mirror(task, MirrorPolicy.bead)
        assert mirror.holds == ()
        parsed = parse_task(mirror.text)
        assert parsed is not None, mirror.text
        # A bare prose line that starts in bold reads as a heading: same words.
        found = [
            ("continuation" if part.kind == "drawer" else part.kind, part.text)
            for part in parsed.parts
        ]
        wanted = [
            ("continuation" if kind == "drawer" else kind, said)
            for kind, said, _ in _expected(task)
        ]
        assert found == wanted, mirror.text
        assert [part.born for part in parsed.parts] == [
            born for _, _, born in _expected(task)
        ], mirror.text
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
        text(
            row("drawer", "What to verify", name="What to verify"), note("It", depth=2)
        ),
        ["+ Section: **What to verify**", "+ Note: It"],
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
    old = "Plan the launch\n\nRelated:\n- depends on “Peer”"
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
    for old, new in ((without, with_note), (with_note, without)):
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
    old, new = text(note("Hush"), title="Quiet"), text(note("Loud words"))
    parsed = parse_task(old)
    assert isinstance(parsed, ParsedTask)
    shown = repr(parsed) + repr(compare_asks(old, new))
    for said in ("Hush", "Quiet", "Loud", "launch"):
        assert said not in shown
