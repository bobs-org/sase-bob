"""Frozen task copies can follow outgoing links without expanding the bead."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from bob_sase.linked_copies import COPY_BYTES, COPY_INTRO, COPY_LIMIT, plan_copies
from bob_sase.linked_section import render_linked_tasks
from bob_sase.linked_tasks import GATHER_SECONDS, LINKED_TASK_LIMIT, WALK_SECONDS
from bob_sase.store import CopyPlan, MemoryUploader, StoreError, upload_copies
from fakes.fake_vault import Task, link_mirror, mirror_fields
from fakes.linked_world import LinkWorld


@pytest.fixture
def world() -> LinkWorld:
    return LinkWorld()


def _full(world: LinkWorld, name: str) -> Task:
    return world.peer(name, notes=[{"text": f"Work on {name}.", "depth": 1}])


def _to(
    world: LinkWorld, source: Task, *targets: Task, label: str | None = None
) -> None:
    """Add outgoing links without losing the task's own rows."""
    source.mirror = mirror_fields(source)
    source.mirror["relations"] = [
        {
            "kind": "links",
            "origin": "authored",
            "targets": [world.vault.target(task, label=label) for task in targets],
        }
    ]


def _reads(world: LinkWorld) -> list[str]:
    return [
        call[2].split("#^")[-1]
        for call in world.vault.calls
        if call[:2] == ("requests", "--task")
    ]


def _text(world: LinkWorld) -> str:
    (copy,) = world.copies()
    return copy.data.decode()


def test_shared_sections_cycles_and_the_beads_own_task(world: LinkWorld) -> None:
    root, a, b, end = [world.peer(name) for name in ("root", "a", "b", "end")]
    _to(world, world.holder, root)
    _to(world, root, a, b, world.holder)
    _to(world, a, end, root)
    _to(world, b, end)
    _to(world, end, a)
    text = _text(world)
    assert _reads(world) == ["ship", "root", "a", "b", "end"]
    assert "Tasks it links to are copied below, marked §." in text
    assert "see top of this file" in text and "see §1" in text
    assert "copied below as §3" in text and "see §3" in text
    assert text.count("\n§3 · The end task") == 1
    assert text.index("\n§1 · The a task") < text.index("\n§2 · The b task")
    assert "ship" not in text and "linked task" not in text and "this task" not in text
    linked = world.find()
    assert len(linked.tasks) == 1
    assert "snapshot: linked-root.md" in (
        render_linked_tasks(linked, {"peers.md#^root": "linked-root.md"}).text or ""
    )
    assert "not copied" not in (render_linked_tasks(linked).text or "")


def test_only_outgoing_links_compete_and_a_bead_stops_the_walk(
    world: LinkWorld,
) -> None:
    root = world.peer("root")
    bead = world.peer("guide", bead="design-2")
    _to(world, world.holder, root)
    _to(world, bead, world.peer("beyond"))
    link_mirror(
        root,
        ("linked-from", world.vault.target(bead, label="tested by")),
        ("blocks", world.vault.target(world.peer("incoming"))),
        text=[world.vault.target(bead)],
    )
    text = _text(world)
    assert _reads(world) == ["ship", "root", "guide"]
    assert "“The guide task” (bead:design-2)" in text
    assert "- mentions → “The guide task”\n  ready · bead:design-2" in text
    assert "tested by" not in text and "§" not in text
    assert world.bead_links() == ()


def test_private_links_keep_display_words_only_and_never_lead_on(
    world: LinkWorld,
) -> None:
    world.public.add(world.project)
    root = _full(world, "root")
    hidden = world.peer("hidden", project="dev", path="secret.md")
    private_bead = world.peer("reserved", bead="design-9")
    _to(world, world.holder, root)
    for task in (hidden, private_bead):
        _to(world, task, world.peer(f"behind-{task.block_id}"))
    _to(world, root, hidden, private_bead)
    assert root.mirror
    root.mirror["rows"][0]["parts"].append(
        {
            "t": "link",
            "display": "the sketch",
            "target": world.vault.target(private_bead),
        }
    )
    text = _text(world)
    assert _reads(world) == ["ship", "root", "hidden", "reserved"]
    assert "the sketch" in text and "2 linked tasks are private and not shown." in text
    for word in ("reserved", "hidden", "design-9", "behind", "secret"):
        assert word not in text


def test_a_title_alone_needs_a_visible_task_to_name(world: LinkWorld) -> None:
    world.public.add(world.project)
    root = world.peer("root")
    _to(world, world.holder, root)
    _to(
        world, root, world.holder, world.peer("hidden", project="dev", path="secret.md")
    )
    assert not world.copies()


def test_recurrence_never_walks_through_old_occurrences(world: LinkWorld) -> None:
    now, last, first = [world.peer(name) for name in ("now", "last", "first")]
    _to(world, world.holder, now)
    _to(world, now, last, label="recurred from")
    _to(world, last, first, label="recurred from")
    text = _text(world)
    assert _reads(world) == ["ship", "now", "last"]
    assert "- recurred from → “The last task”\n  ready · not copied" in text
    assert "§" not in text


def test_notes_and_counts_use_their_own_free_heading(world: LinkWorld) -> None:
    world.block["private_sources"] = ["journal"]
    root = _full(world, "root")
    _to(world, world.holder, root)
    gone = world.peer("gone", path="gone.md")
    _to(world, root, gone)
    del world.vault.notes["gone.md"]
    assert root.mirror
    root.mirror["rows"][0].update(
        role="drawer", name="Links", parts=[{"t": "text", "text": "Links"}]
    )
    for name, kind in (
        ("notes", "links"),
        ("journal", "links"),
        ("inbound", "linked-from"),
    ):
        root.mirror["relations"].append(
            {
                "kind": kind,
                "origin": "authored" if kind == "links" else "generated",
                "targets": [{"kind": "note", "stem": name, "chain_stems": [name]}],
            }
        )
    text = _text(world)
    assert "Links (drawer):\n- links to → notes (note)" in text
    assert "1 more linked task could not be read." in text
    assert "journal" not in text and "inbound" not in text


def test_title_only_files_cannot_take_an_existing_place(world: LinkWorld) -> None:
    title = world.peer("first")
    _to(world, title, world.peer("other"))
    full = [_full(world, str(n)) for n in range(COPY_LIMIT)]
    _to(world, world.holder, title, *full)
    assert [copy.name for copy in world.copies()] == [
        f"linked-{n}.md" for n in range(COPY_LIMIT)
    ]
    assert "other" not in _reads(world)


def test_direct_reads_and_shared_targets_have_priority(world: LinkWorld) -> None:
    direct = [_full(world, f"d{n}") for n in range(LINKED_TASK_LIMIT - 1)]
    _to(world, world.holder, *direct)
    last = world.peer("last")
    _to(world, direct[0], last, world.peer("past"))
    _to(world, direct[1], last)
    first, second, *_ = world.copies()
    assert _reads(world) == ["ship", *(t.block_id for t in direct), "last"]
    assert "1 more linked task is past the limit of 20" in first.data.decode()
    assert "The last task" in second.data.decode()


@pytest.mark.parametrize("budget", ["walk", "gather"])
def test_time_spent_walking_also_counts_against_gathering(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, budget: str
) -> None:
    root = _full(world, "root")
    _to(world, world.holder, root)
    _to(world, root, world.peer("slow"), world.peer("late"))
    now = 0.0
    read = world.vault.request_for_task

    def timed(locator: str) -> Any:
        nonlocal now
        if locator.endswith("^root") and budget == "gather":
            now += GATHER_SECONDS - 1
        if locator.endswith("^slow"):
            now += WALK_SECONDS if budget == "walk" else 1
        return read(locator)

    monkeypatch.setattr(world.vault, "request_for_task", timed)
    finder = world.finder(clock=lambda: now)
    (copy,) = world.copies(finder)
    assert _reads(world) == ["ship", "root", "slow"]
    assert "1 more linked task could not be read." in copy.data.decode()
    _to(world, world.holder, world.peer("next"))
    assert world.find(finder).unreadable == int(budget == "gather")


def test_no_outgoing_links_is_byte_for_byte_unchanged(world: LinkWorld) -> None:
    root = _full(world, "root")
    _to(world, world.holder, root)
    _to(world, root, world.holder)
    (copy,) = world.copies()
    assert (
        copy.data
        == (
            f"{COPY_INTRO}\n\nThe root task\nTask: peers.md#^root · in peers\n\n"
            "Notes:\n- Work on root.\n"
        ).encode()
    )
    assert copy.fallback is None


def test_a_raw_section_loses_only_its_exclusive_descendants(world: LinkWorld) -> None:
    root, bad, kept, lost, shared = [
        _full(world, key) for key in ("root", "bad", "kept", "lost", "shared")
    ]
    _to(world, world.holder, root)
    _to(world, root, bad, kept)
    _to(world, bad, lost, shared)
    _to(world, kept, shared)
    assert bad.mirror
    bad.mirror["rows"][0]["parts"] = [
        {"t": "text", "text": "[a"},
        {"t": "link", "display": "](b)", "target": {"kind": "note", "stem": "b"}},
    ]
    text = _text(world)
    assert "“The bad task”\n  ready · not copied" in text
    assert "lost" not in text and "[a](b)" not in text and "§3" not in text
    assert "§1 · The kept task" in text and "§2 · The shared task" in text


def test_one_byte_over_drops_only_the_last_section(world: LinkWorld) -> None:
    root, a, b = [_full(world, name) for name in ("root", "a", "b")]
    _to(world, world.holder, root)
    _to(world, root, a, b)
    (small,) = world.copies()
    b.notes.extend([{"text": "z" * 7000, "depth": 1} for _ in range(4)])
    (larger,) = world.copies()
    b.notes[-1]["text"] += "x" * (COPY_BYTES - larger.size)
    (exact,) = world.copies()
    assert exact.size == COPY_BYTES > small.size
    assert "§2 · The b task" in exact.data.decode()
    b.notes[-1]["text"] += "x"
    text = _text(world)
    assert "§1 · The a task" in text and "§2" not in text
    assert "“The b task”\n  ready · not copied" in text


@pytest.mark.parametrize("failure", ["refusal", "upload", "both refused"])
def test_only_a_refusal_retries_the_original_through_prepare(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root = _full(world, "root")
    _to(world, world.holder, root)
    _to(world, root, _full(world, "other"))
    linked = world.find()
    (plain,) = plan_copies(linked)
    (copy,) = world.copies()
    assert copy.fallback == plain.data != copy.data
    uploader = MemoryUploader(fail_uploads=int(failure == "upload"))
    prepare = uploader.prepare
    scanned = []

    def scan(**kwargs: Any) -> Any:
        scanned.append(kwargs["data"])
        if failure == "both refused" or (failure == "refusal" and len(scanned) == 1):
            raise StoreError("image_refused", "refused")
        return prepare(**kwargs)

    monkeypatch.setattr(uploader, "prepare", scan)
    plan = CopyPlan(
        linked, (copy,), world.finder().copying, lambda: uploader, lambda: "private"
    )
    files = upload_copies(plan, "private")
    if failure == "upload":
        assert scanned == [copy.data] and not files
    else:
        assert scanned == [copy.data, plain.data]
        if failure == "refusal":
            assert (
                files[copy.locator]["sha256"] == hashlib.sha256(plain.data).hexdigest()
            )
        else:
            assert not files


def test_overflow_without_sections_falls_back_to_the_task_alone(
    world: LinkWorld,
) -> None:
    root = _full(world, "root")
    _to(world, world.holder, root)
    _to(world, root, world.peer("other"))
    assert root.mirror
    rows = root.mirror["rows"]
    for n in range(2, 6):
        rows.append(
            {**rows[0], "id": f"r{n}", "parts": [{"t": "text", "text": "z" * 7000}]}
        )
    (short,) = world.copies()
    rows[0]["parts"][0]["text"] += "x" * (COPY_BYTES - short.size)
    (exact,) = world.copies()
    assert exact.size == COPY_BYTES and b"Links:" in exact.data
    rows[0]["parts"][0]["text"] += "x"
    (plain,) = plan_copies(world.find())
    assert world.copies() == (plain,) and b"Links:" not in plain.data


def test_two_files_number_the_same_tasks_from_their_own_top(world: LinkWorld) -> None:
    a, b, common = [_full(world, name) for name in ("a", "b", "common")]
    _to(world, world.holder, a, b)
    _to(world, a, b)
    _to(world, b, common)
    _to(world, common, a)
    first, second = world.copies()
    assert _reads(world) == ["ship", "a", "b", "common"]
    assert "§2 · The common task" in first.data.decode()
    assert "§1 · The common task" in second.data.decode()
    assert "§2 · The a task" in second.data.decode()
    for copy in (first, second):
        assert copy.data.count(b"see top of this file") == 1
