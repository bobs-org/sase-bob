"""The Linked Tasks section of a dispatched bead, against a real debug ``bob``."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace

import pytest

from bob_sase.config import LinkedTasksConfig
from bob_sase.draft import bead_rules_description
from bob_sase.late_links import LATE_COUNT_KEYS
from bob_sase.linked_copies import COPY_INTRO
from bob_sase.linked_tasks import LinkedTaskFinder
from bob_sase.mirror import leaks_links
from bob_sase.visibility import StoreVisibility
from e2e.harness import NOTE, SETTLE, Suite
from fakes.fake_beads import StoredBead

pytestmark = pytest.mark.e2e

STEM = NOTE.rsplit("/", 1)[-1].removesuffix(".md")
SENTENCE = "The other task proves that it works."
TASKS = (
    "- [ ] #task Ship after [[#^mix]] #agent ^ship\n"
    "  - 🪢 **LINKS:** tested by [[#^prove]] • [[#^mix]]\n"
    "  - 🪢 **LINKED FROM:** [[#^plan]] (implemented by)\n"
    "  - Ask [[#^mix|the mixer]] first",
    "- [/] #task Mix the soil without any http:// or [[ ^mix",
    "- [x] #task Prove it grows ^prove",
    "- [ ] #task Plan the beds ^plan",
)
SECTION = f"""\
Other tasks, for context. They are not part of this one.

this task — tested by → “Prove it grows”
  {SENTENCE}
  done

this task — links to → “Mix the soil without any http or [ [”
  in progress

“Plan the beds” — implemented by → this task
  ready"""


@pytest.fixture
def world(e2e: Suite) -> Suite:
    """A vault whose label journal explains ``tested by``, as Bob writes it."""
    journal = e2e.vault / ".bob" / "relations" / "athena.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    event = {
        "v": 1,
        "ts": "2026-12-10T10:00:00-05:00",
        "host": "athena",
        "kind": "relation_label.describe",
        "key": "tested by",
        "name": "tested by",
        "description": SENTENCE,
        "via": "bob-cli",
    }
    journal.write_text(json.dumps(event) + "\n")
    e2e.set_writer("athena")
    return e2e


def _dispatch(world: Suite, *tasks: str) -> StoredBead:
    """The bead of the note's one tagged task."""
    world.write_tasks(*tasks)
    world.tick()
    world.advance(SETTLE)
    world.tick()
    bead_id = world.request().bead_id
    assert bead_id is not None
    return world.beads.get(bead_id)


def test_a_dispatched_bead_names_its_linked_tasks(world: Suite) -> None:
    bead = _dispatch(world, *TASKS)
    assert bead.fields["linked_tasks"] == SECTION
    assert bead.description == bead_rules_description(linked_tasks=True)
    text = bead.fields["bob_task"]
    assert text.startswith("Ship after “Mix the soil without any http or [ [”\n")
    # An alias wins over the title, and managed lines never reach the task's text.
    assert "- Ask the mixer first" in text
    assert "tested by" not in text and "LINK" not in text
    for value in (bead.title, bead.description, *bead.fields.values()):
        assert not leaks_links(value)


def test_a_linked_task_that_says_more_is_copied(world: Suite) -> None:
    guide = _dispatch(world, _tagged("guide"))
    ship, *_ = TASKS
    peers = (
        "- [/] #task Mix the soil ^mix\n  - [ ] Sieve it\n  - Ask [[#^plan|Ann]]"
        " about [[#^sieve]]",
        "- [x] #task Prove it grows ^prove\n  - 🪢 **LINKS:** [[#^plan]]",
        "- [ ] #task Plan the beds ^plan",
        "- [ ] #task Find a sieve ^sieve\n  - See [[#^guide]]",
    )
    world.replace_note(world.read_note() + "\n".join((ship, *peers)) + "\n")
    world.tick()
    world.advance(SETTLE)
    world.tick()
    bead = _beads(world)["ship"]
    section = bead.fields["linked_tasks"]
    assert "“Mix the soil”\n  in progress · snapshot: linked-mix.md\n" in section
    assert "done · snapshot: linked-prove.md" in section
    assert section.count("snapshot:") == 2 and "not copied" not in section
    assert "sieve" not in section and guide.id not in section and not bead.bob_links
    mix, prove = bead.copies
    assert [mix["name"], prove["name"]] == ["linked-mix.md", "linked-prove.md"]
    assert all(
        wire["visibility"] == "private" and world.image_uploader.verify(wire)
        for wire in bead.copies
    )

    finder = LinkedTaskFinder(
        bob=world.bob(), directory=world.directory, config=world.config()
    )
    line = world.bob().request_for_task(f"{NOTE}#^ship")
    project = world.directory.project
    copy, short = finder.find(
        line, project=project, visibility="private", copies=True
    ).copies
    assert (copy.sha256, short.sha256) == (mix["sha256"], prove["sha256"])
    assert "- links to → “Plan the beds”" in short.data.decode()
    text = copy.data.decode()
    assert text.startswith(f"{COPY_INTRO}\nTasks it links to")
    assert f"Mix the soil\nTask: {NOTE}#^mix" in text
    assert "1. [ ] Sieve it" in text and "- Ask Ann" in text
    assert "§1 · Find a sieve" in text and f"bead:{guide.id}" in text
    assert not leaks_links(text)


def test_the_switch_leaves_the_text_as_bob_displays_it(
    world: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = replace(world.config(), linked_tasks=LinkedTasksConfig(enabled=False))
    monkeypatch.setattr(world, "config", lambda: off)
    bead = _dispatch(world, *TASKS)
    assert "linked_tasks" not in bead.fields
    assert bead.description == bead_rules_description()
    assert bead.fields["bob_task"].startswith(f"Ship after {STEM}\n")


def test_a_public_bead_only_counts_a_task_of_no_public_project(world: Suite) -> None:
    (world.vault / "areas" / "attic.md").write_text(
        '---\ntype: "[[area]]"\n---\n\n- [ ] #task SECRET errand ^errand\n'
    )
    world.directory.store = StoreVisibility("o/garden-lab", "public", "metadata")
    bead = _dispatch(world, "- [ ] #task Ship after [[attic#^errand]] #agent ^ship")
    assert bead.fields["linked_tasks"] == "1 linked task is private and is not shown."
    assert bead.fields["bob_task"].startswith("Ship after attic\n")
    assert "SECRET" not in repr(bead)


# --------------------------------------------------------------------------- #
# Links added after dispatch
# --------------------------------------------------------------------------- #


def _tagged(block: str) -> str:
    return f"- [ ] #task Do the {block} #agent ^{block}"


def _relink(world: Suite, block: str, *rows: str) -> None:
    """Add ``rows`` under a dispatched task, as Bryan would in his editor."""
    lines = world.read_note().splitlines()
    at = next(n for n, line in enumerate(lines) if line.endswith(f"^{block}"))
    lines[at + 1 : at + 1] = [f"  - {row}" for row in rows]
    world.replace_note("\n".join(lines) + "\n")


def _beads(world: Suite) -> dict[str, StoredBead]:
    """Each dispatched task's bead, by the task's block ID."""
    return {
        request.block_id: world.beads.get(request.bead_id or "")
        for request in world.requests()
    }


def test_links_added_after_dispatch_reach_the_bead(world: Suite) -> None:
    world.write_tasks(
        _tagged("ship"),
        _tagged("mix"),
        "- [ ] #task Plan the beds ^plan\n  - [ ] Measure them",
    )
    world.tick()
    world.advance(SETTLE)
    world.tick()
    beads = _beads(world)
    ship, mix = beads["ship"], beads["mix"]
    assert ship.bob_links == mix.bob_links == ()

    _relink(world, "ship", "🪢 **LINKS:** tested by [[#^mix]] • [[#^plan]]")
    world.advance(3600)
    counts = world.tick().counts
    assert (counts["late_links"], counts["late_notes"]) == (1, 1)
    assert counts["late_failed"] == 0
    (link,) = ship.bob_links
    assert (link.target_id, link.label, link.sentence) == (
        mix.id,
        "tested by",
        SENTENCE,
    )
    (note,) = ship.late_notes
    assert "“Plan the beds”\n  ready · snapshot: linked-plan.md" in note
    assert "Do the mix" not in note and not leaks_links(note)
    (wire,) = ship.late_files
    assert world.image_uploader.verify(wire)

    world.advance(3600)
    counts = world.tick().counts
    assert not any(counts[key] for key in LATE_COUNT_KEYS)


@pytest.mark.parametrize("stale", [False, True])
def test_an_archived_task_still_gains_links(world: Suite, stale: bool) -> None:
    """Both ends move to ``done/``, and only the new link reaches the bead."""
    world.write_tasks(
        f"{_tagged('ship')}\n  - 🪢 **LINKS:** [[#^plan]]",
        _tagged("mix"),
        "- [x] #task Plan the beds ✅ 2026-01-02 ^plan\n  - [x] Measure them",
    )
    world.tick()
    world.advance(SETTLE)
    world.tick()
    ship = _beads(world)["ship"]
    assert [wire["name"] for wire in ship.copies] == ["linked-plan.md"]
    world.answer_launch(f"bob-launch-{ship.id}")
    world.start_worker(ship.id, done=True)
    world.tick()

    card = next(world.vault.glob(f"agents/*/{ship.id}.md"))
    live = card.read_text()
    lines = world.read_note().splitlines()
    at = next(n for n, line in enumerate(lines) if line.endswith("^ship"))
    lines[at] = (
        lines[at].replace("- [/]", "- [x]").replace(" ^ship", " ✅ 2026-01-02 ^ship")
    )
    _write(world, lines)
    _relink(world, "ship", "Ask [[#^mix]]")
    _archive(world)
    assert "^ship" not in world.read_note() and "^plan" not in world.read_note()
    if stale:
        # Some cards kept the address of the live note.
        card.write_text(live)

    world.advance(3600)
    counts = world.tick().counts
    assert (counts["late_links"], counts["late_notes"]) == (1, 0), counts
    assert ship.late_notes == []


def _write(world: Suite, lines: list[str]) -> None:
    world.replace_note("\n".join(lines) + "\n")


def _archive(world: Suite) -> None:
    text = world.read_note().replace("---\n", "---\narchive_keep: 1\n", 1)
    world.replace_note(text)
    done = subprocess.run(
        [str(world.bob_bin), "task", "archive", "--threshold", "1", "-f", "json"],
        env=world.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_report_note_and_reading_task_share_one_row(
    world: Suite,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bob_sase.linked_section import REPORT_RULE
    from fakes.reports import FACTS, PATH, report, resolver

    calls = resolver(monkeypatch, world.directory)
    folder = world.vault / "ref/chat"
    folder.mkdir(parents=True)
    store = ".bob/ref-sources/chat/cache--aaaaaaaaaaaa"
    (folder / "cache.md").write_text(
        '---\ntype: "[[ref]]"\ntitle: Cache age\n'
        "captured: 2026-11-14T09:12-0500\nagent: atlas-42\n"
        f"source_markdown: {store}/source.md\n"
        "---\n# Cache age\n\n![[reading#^ref-cache]]\n\n"
        "## Highlights\n\nA private annotation.\n"
    )
    catalog = world.vault / store / "code.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(json.dumps({"source": {"repo": report()["repo"]}}))
    (world.vault / "reading.md").write_text(
        "- [ ] #task #ref [[ref/chat/cache|Read this]] ^ref-cache\n"
    )
    bead = _dispatch(
        world,
        "- [ ] #task Compare [[cache]] #agent ^ship\n"
        "  - Ask about [[reading#^ref-cache]] and [[cache|the study]]\n"
        "  - 🪢 **LINKS:** tested by [[reading#^ref-cache]]",
    )
    rows = bead.fields["linked_tasks"]
    assert rows.count(FACTS) == 1 and "tested by" in rows
    assert REPORT_RULE in bead.description and "private annotation" not in rows
    assert calls == [[f"atlas research:{PATH}"]]
    # The text says the same, by a note link, a task link, and an alias.
    text = bead.fields["bob_task"]
    assert text.startswith(f"Compare “Cache age” ({FACTS})\n")
    assert f"({FACTS}) and the study ({FACTS})" in text and text.count(FACTS) == 3
    assert bead.title == "Compare “Cache age”" and not leaks_links(text)
