"""The Linked Tasks section of a dispatched bead, against a real debug ``bob``."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from bob_sase.config import LinkedTasksConfig
from bob_sase.draft import bead_rules_description
from bob_sase.linked_copies import COPY_INTRO, plan_copies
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
    ship, *_ = TASKS
    peers = (
        "- [/] #task Mix the soil ^mix\n  - [ ] Sieve it\n  - Ask [[#^plan|Ann]]",
        "- [x] #task Prove it grows ^prove\n  - 🪢 **LINKS:** [[#^plan]]",
        "- [ ] #task Plan the beds ^plan",
    )
    bead = _dispatch(world, ship, *peers)
    section = bead.fields["linked_tasks"]
    assert "“Mix the soil”\n  in progress · snapshot: linked-mix.md\n" in section
    # A title, or a title and managed lines, is all in the row.
    assert section.count("snapshot:") == 1 and "not copied" not in section
    (wire,) = bead.copies
    assert (wire["name"], wire["visibility"]) == ("linked-mix.md", "private")
    assert world.image_uploader.verify(wire)

    finder = LinkedTaskFinder(
        bob=world.bob(), directory=world.directory, config=world.config()
    )
    line = world.bob().request_for_task(world.request().anchor)
    (copy,) = plan_copies(
        finder.find(line, project=world.directory.project, visibility="private")
    )
    assert copy.sha256 == wire["sha256"]
    text = copy.data.decode()
    assert text.startswith(f"{COPY_INTRO}\n\nMix the soil\nTask: {NOTE}#^mix")
    assert "1. [ ] Sieve it" in text and "- Ask Ann" in text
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
