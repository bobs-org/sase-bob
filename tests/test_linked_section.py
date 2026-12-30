"""The Linked Tasks section, and the titles that links in the task's own text show.

Every case goes through the real gatherer, so no row is built from a shape production
never sends.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from bob_sase.draft import TITLE_CHARS, TaskProjection, prepare_bead_projection
from bob_sase.linked_section import (
    LINKED_INTRO,
    LinkedSection,
    late_note,
    render_linked_tasks,
)
from bob_sase.linked_tasks import LINKED_TASK_LIMIT, LinkedTasks
from bob_sase.mirror import leaks_links
from bob_sase.sase_api import LATE_LINKS_LEAD
from fakes.fake_vault import Task
from fakes.linked_world import LinkWorld


@pytest.fixture
def world() -> LinkWorld:
    return LinkWorld()


def _section(world: LinkWorld) -> LinkedSection:
    section = render_linked_tasks(world.find())
    assert not leaks_links(section.text or "")
    return section


def _rows(world: LinkWorld) -> list[str]:
    """Each row of a section that leaves nothing out."""
    section = _section(world)
    assert section.text is not None
    intro, *rows = section.text.split("\n\n")
    assert intro == LINKED_INTRO
    assert section == LinkedSection(section.text, has_bead=" · bead:" in section.text)
    return rows


def _projection(world: LinkWorld) -> TaskProjection:
    return prepare_bead_projection(world.request(), linked=world.find())


def _titled(
    world: LinkWorld, title: str, *parts: dict[str, Any], **changes: Any
) -> Task:
    """A linked task whose title Bob sends as ``parts``, or as plain text."""
    peer = world.peer(**changes)
    peer.title = title
    peer.mirror = {
        "title_parts": list(parts) or [{"t": "text", "text": title}],
        "rows": [],
        "attachments": [],
        "metadata": {"tags": []},
    }
    world.link(("links", world.vault.target(peer)))
    return peer


# --------------------------------------------------------------------------- #
# How a row reads
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("kind", "extra", "row"),
    [
        ("links", {"label": "tested by"}, "this task — tested by → {}"),
        ("links", {}, "this task — links to → {}"),
        ("linked-from", {"label": "tested by"}, "{} — tested by → this task"),
        ("linked-from", {}, "{} — links to → this task"),
        ("depends-on", {}, "this task — depends on → {}"),
        ("blocks", {}, "{} — depends on → this task"),
        ("text", {}, "this task — mentions → {}"),
        ("linked-from", {"mention": True}, "{} — mentions → this task"),
    ],
)
def test_the_task_holding_the_link_is_on_the_left(
    world: LinkWorld, kind: str, extra: dict[str, Any], row: str
) -> None:
    target = world.vault.target(world.peer(), **extra)
    if kind == "text":
        world.link(text=[target])
    else:
        world.link((kind, target))
    assert _rows(world) == [row.format("“The peer task”") + "\n  ready"]


def test_a_row_says_what_the_label_means_then_the_lane_and_the_bead(
    world: LinkWorld,
) -> None:
    label = {"label": "implemented by", "label_description": "It does all of this."}
    done = world.vault.target(world.peer("done", bead="dev-7", lane="done"), **label)
    busy = world.vault.target(world.peer("busy", lane="in_progress"))
    world.link(("links", done), ("depends-on", busy), text=[done, busy])
    assert _rows(world) == [
        "this task — implemented by → “The done task”\n"
        "  It does all of this.\n"
        "  done · bead:dev-7",
        "this task — depends on → “The busy task”\n  in progress",
    ]


@pytest.mark.parametrize(
    ("title", "shown"),
    [
        ("Never use [[ in a title", "Never use [ [ in a title"),
        ("Say [[Secret Note]] less", "Say [link withheld] less"),
        ("Drop http:// everywhere", "Drop http everywhere"),
        ("Read http://example.com now", "Read [link withheld] now"),
        ("Fix `[[` in ```code```", "Fix `[ [` in ```code```"),
        ("T" * (TITLE_CHARS + 9), "T" * (TITLE_CHARS - 1) + "…"),
    ],
)
def test_a_hostile_title_keeps_its_row_and_never_leaks(
    world: LinkWorld, title: str, shown: str
) -> None:
    """One raw link on a bead stops all intake, so a title gets no say in it."""
    peer = _titled(world, title)
    assert _rows(world) == [f"this task — links to → “{shown}”\n  ready"]
    world.link(text=[world.vault.target(peer)])
    text = _projection(world).worker.text
    assert f"“{shown}”" in text and not leaks_links(text)


def test_a_title_comes_from_the_renderer_not_the_raw_text(world: LinkWorld) -> None:
    """Its own links are a second step away, so nothing has cleared their names."""
    world.block["private_sources"] = ["journal"]
    far = world.vault.target(world.peer("far", bead="sase-9", path="far.md"))
    note = {"kind": "note", "stem": "journal", "chain_stems": ["journal"]}
    _titled(
        world,
        "Raw [[title]]",
        {"t": "text", "text": "After "},
        {"t": "link", "display": "far", "target": far},
        {"t": "text", "text": " and "},
        {"t": "link", "display": "journal", "target": note},
    )
    (row,) = _rows(world)
    assert row.startswith("this task — links to → “After far and [private link]”\n")


@pytest.mark.parametrize(
    ("parts", "shown"),
    [([], "Email task · peer"), ([{"t": "text", "text": "Reply to "}], None)],
)
def test_an_email_task_never_shows_its_subject(
    world: LinkWorld, parts: list[dict[str, Any]], shown: str | None
) -> None:
    mail = {"kind": "note", "mail": True, "stem": "SUBJECT"}
    link = {"t": "link", "display": "SUBJECT", "target": mail}
    _titled(world, "SUBJECT", *parts, link, flags={"gmail": True})
    (row,) = _rows(world)
    assert f"“{shown or 'Reply to [private link]'}”" in row


# --------------------------------------------------------------------------- #
# Whole notes
# --------------------------------------------------------------------------- #


def _note(display: str, **target: Any) -> dict[str, Any]:
    return {"display": display, "kind": "note", "stem": "plans"} | target


def test_a_whole_note_keeps_a_plain_row(world: LinkWorld) -> None:
    world.link(
        ("links", _note("plans", path="plans.md")),
        ("linked-from", _note("", stem="log", path="log.md")),
        # The same note again, by a stronger link.
        ("depends-on", _note("the plans", path="plans.md")),
        ("links", world.vault.target(world.peer())),
    )
    assert _rows(world) == [
        "this task — links to → “The peer task”\n  ready",
        "this task — depends on → the plans (note)",
        "log (note) — links to → this task",
    ]


@pytest.mark.parametrize(
    "target",
    [
        _note("plans", fragment_kind="heading"),
        _note("Release steps", fragment_kind="block"),
        _note("  ", stem=None),
        _note("gone", kind="missing"),
        _note("twins", kind="ambiguous"),
        _note("thread", mail=True),
        _note("journal", chain_stems=["Journal", "root"]),
    ],
)
def test_nothing_else_gets_a_row(world: LinkWorld, target: dict[str, Any]) -> None:
    world.block["private_sources"] = ["journal"]
    world.link(("links", target))
    assert world.find() == LinkedTasks()
    assert _section(world) == LinkedSection()


# --------------------------------------------------------------------------- #
# What it leaves out
# --------------------------------------------------------------------------- #


def test_every_kind_left_out_is_counted_after_the_rows(world: LinkWorld) -> None:
    world.public.add("sase")
    vault = world.vault
    gone = [vault.target(world.peer(f"gone{n}", path="gone.md")) for n in range(2)]
    vault.notes["gone.md"].clear()
    hidden = vault.target(world.peer("hidden", path="secret.md", project="dev"))
    shown = [
        vault.target(world.peer(f"p{n}", audience="public"))
        for n in range(LINKED_TASK_LIMIT)
    ]
    world.link(*(("links", target) for target in [hidden, *gone, *shown]))
    section = _section(world)
    assert section.text is not None
    blocks = section.text.split("\n\n")
    assert len(blocks) == 1 + (LINKED_TASK_LIMIT - 3) + 1
    assert blocks[-1] == (
        "1 more linked task is private and is not shown.\n"
        "2 more linked tasks could not be read.\n"
        "3 more linked tasks are past the limit of 20 and not shown."
    )
    assert (section.private, section.unreadable, section.over_limit) == (1, 2, 3)
    assert "hidden" not in section.text and "gone" not in section.text


@pytest.mark.parametrize("why", ["private project", "email task"])
def test_a_public_bead_shows_only_the_count_of_private_tasks(
    world: LinkWorld, why: str
) -> None:
    world.public.add("sase")
    changes: dict[str, Any] = (
        {"project": "dev"} if why == "private project" else {"flags": {"gmail": True}}
    )
    target = world.vault.target(world.peer("SECRET", bead="dev-2", **changes))
    world.link(("links", target), text=[target])
    projection = _projection(world)
    assert render_linked_tasks(projection.linked).text == (
        "1 linked task is private and is not shown."
    )
    assert projection.worker.text.startswith("Ship the notes peers\n")
    assert "dev-2" not in projection.worker.text


def test_a_task_bob_cannot_fully_describe_keeps_its_bead_link(world: LinkWorld) -> None:
    """Its title is unsafe to guess, but the bead ID says nothing about the task."""
    peer = _titled(world, "Odd", {"t": "newer", "text": "Odd"}, bead="sase-2")
    world.link(text=[world.vault.target(peer)])
    assert _section(world) == LinkedSection(
        "1 linked task could not be read.", unreadable=1
    )
    assert [link.target for link in world.bead_links()] == ["bead:sase-2"]
    text = _projection(world).worker.text
    assert text.startswith("Ship the notes peers (bead:sase-2)\n")


def test_a_row_that_leaks_is_left_out_and_counted(world: LinkWorld) -> None:
    world.link(("links", _note("[[plans")), ("links", world.vault.target(world.peer())))
    section = _section(world)
    assert section.unreadable == 1 and section.text is not None
    assert section.text.endswith("\n\n1 more linked task could not be read.")


def test_a_task_without_links_has_no_section(world: LinkWorld) -> None:
    assert _section(world) == LinkedSection()


def test_the_switch_leaves_links_as_bob_displays_them(world: LinkWorld) -> None:
    target = world.vault.target(world.peer(bead="sase-2"))
    world.link(("links", target), ("links", _note("plans")), text=[target])
    shown = _projection(world).worker
    assert shown.text.startswith("Ship the notes “The peer task” (bead:sase-2)\n")
    world.block["linked_tasks"] = {"enabled": False}
    off = _projection(world)
    assert off.worker.text.startswith("Ship the notes peers\n")
    assert off.worker.text == shown.plain_text
    assert render_linked_tasks(off.linked) == LinkedSection()


def test_a_linked_task_never_moves_the_digest(world: LinkWorld) -> None:
    peer = world.peer()
    target = world.vault.target(peer)
    world.link(text=[target])
    before = _projection(world)
    peer.title, peer.lane = "Renamed", "done"
    peer.links.append("agents/2026/sase-2")
    world.vault.claimed_elsewhere("sase-2", "private")
    world.link(("links", world.vault.target(peer)), text=[world.vault.target(peer)])
    after = _projection(world)
    assert "“Renamed” (bead:sase-2)" in after.worker.text
    assert after.digest() == before.digest()
    world.holder.title = "Ship the other notes"
    world.link(text=[target])
    assert _projection(world).digest() != before.digest()


# --------------------------------------------------------------------------- #
# The note about tasks linked after dispatch
# --------------------------------------------------------------------------- #


def test_a_late_note_reads_as_the_section_does(world: LinkWorld) -> None:
    label = {"label": "extended by", "label_description": "It goes further."}
    world.link(
        ("linked-from", world.vault.target(world.peer("one"), **label)),
        ("depends-on", world.vault.target(world.peer("two"))),
    )
    tasks = world.find().tasks
    section = render_linked_tasks(world.find()).text
    assert late_note(tasks, {}) == f"{LATE_LINKS_LEAD}\n\n```text\n{section}\n```"


def test_a_late_note_fences_whatever_a_title_holds(world: LinkWorld) -> None:
    _titled(world, "Close ``` and [[ then see http://")
    text = late_note(world.find().tasks, {})
    assert text.count("````") == 2 and "Close ``` and [ [ then see http" in text
    assert not leaks_links(text)


def test_a_late_note_without_a_row_is_not_written(world: LinkWorld) -> None:
    world.link(("links", world.vault.target(world.peer())))
    (task,) = world.find().tasks
    assert late_note([replace(task, title="")], {}) == ""
    assert late_note([], {}) == ""
