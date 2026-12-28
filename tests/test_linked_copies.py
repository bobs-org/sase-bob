"""Files that copy linked tasks without a bead: what they hold, and how they go up.

Every copy is planned from what the real gatherer returns.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

import pytest

from bob_sase.errors import BobCommandError
from bob_sase.linked_copies import (
    COPY_BYTES,
    COPY_INTRO,
    COPY_LIMIT,
    LinkedCopy,
    plan_copies,
)
from bob_sase.linked_section import render_linked_tasks
from bob_sase.linked_tasks import COPY_SECONDS, TimeBudget
from bob_sase.mirror import leaks_links
from bob_sase.sase_api import BeadDraft
from bob_sase.store import (
    CopyPlan,
    MemoryUploader,
    PreparedMirror,
    StoreError,
    with_linked_copies,
)
from fakes.fake_vault import Task
from fakes.linked_world import LinkWorld

BIG = "x" * (COPY_BYTES // 4)


@pytest.fixture
def world() -> LinkWorld:
    return LinkWorld()


def _link(world: LinkWorld, *peers: Task) -> None:
    world.link(*(("links", world.vault.target(peer)) for peer in peers))


def _said(text: str, **changes: Any) -> dict[str, Any]:
    """Changes that give a task one note, so it is more than a title."""
    return {"notes": [{"text": text, "depth": 1}], **changes}


def _plan(world: LinkWorld) -> tuple[LinkedCopy, ...]:
    copies = world.copies()
    for copy in copies:
        assert not leaks_links(copy.data.decode())
        assert len(copy.data) <= COPY_BYTES
    return copies


def _names(world: LinkWorld) -> list[str]:
    return [copy.name for copy in _plan(world)]


# --------------------------------------------------------------------------- #
# Which tasks get a file, and what it says
# --------------------------------------------------------------------------- #


def test_a_task_that_is_more_than_a_title_and_has_no_bead_is_copied(
    world: LinkWorld,
) -> None:
    _link(
        world,
        world.peer("bare"),
        world.peer("noted", **_said("Start with the roses.")),
        world.peer("pictured", images=["img/secret.png"]),
        world.peer("tracked", bead="sase-2", **_said("Its bead says this.")),
    )
    assert _names(world) == ["linked-noted.md", "linked-pictured.md"]


def test_a_copy_reads_as_the_tasks_own_bead_would(world: LinkWorld) -> None:
    far = world.vault.target(world.peer("far", bead="sase-9", path="far.md"))
    mystery = {"display": "it", "kind": "missing"}
    peer = world.peer("beds")
    peer.mirror = {
        "title_parts": [
            {"t": "text", "text": "Plan the beds after "},
            {"t": "link", "display": "far", "target": far},
        ],
        "rows": [
            {
                "id": f"r{n}",
                "role": role,
                "depth": 1,
                "parent": None,
                "parts": parts,
                **extra,
            }
            for n, (role, parts, extra) in enumerate(
                [
                    (
                        "req",
                        [{"t": "text", "text": "Leave room"}],
                        {"req_n": 1, "path": "1", "state": "pending"},
                    ),
                    (
                        "note",
                        [
                            {"t": "text", "text": "See "},
                            {"t": "embed", "attachment": 1},
                            {"t": "text", "text": " and "},
                            {"t": "embed", "attachment": 2},
                            {"t": "text", "text": ", not http:// or [["},
                        ],
                        {"stamp": None, "signer": None},
                    ),
                ],
                1,
            )
        ],
        "attachments": [
            {
                "n": n,
                "kind": kind,
                "ext": ext,
                "status": status,
                "path": path,
                "size_bytes": 9,
                "owners": ["r2"],
            }
            # Both would hold the task's own dispatch: a missing file, and a kind
            # that no bead can take.
            for n, kind, ext, status, path in [
                (1, "image", "png", "missing", None),
                (2, "file", "zip", "resolved", "file/secret.zip"),
            ]
        ],
        "metadata": {"tags": ["garden"]},
        "relations": [
            {"kind": "links", "origin": "authored", "targets": [far | mystery]}
        ],
    }
    _link(world, peer)
    (copy,) = _plan(world)
    assert copy.data.decode() == (
        f"{COPY_INTRO}\n"
        "\n"
        "Plan the beds after “The far task” (bead:sase-9)\n"
        "Task: peers.md#^beds · in peers\n"
        "Tags: garden\n"
        "\n"
        "Requirements:\n"
        "1. [ ] Leave room\n"
        "\n"
        "Notes:\n"
        "- See image-1.png (not copied) and file-1.zip (not copied), not http or [ [\n"
        "\nLinks:\n- mentions → “The far task”\n  ready · bead:sase-9\n"
    )
    assert COPY_INTRO == (
        "Context only. This is a copy of another task and may be out of date."
    )


@pytest.mark.parametrize("why", ["private project", "private note", "private bead"])
def test_a_public_bead_copies_no_private_task(world: LinkWorld, why: str) -> None:
    world.public.add(world.project)
    changes: dict[str, Any] = {}
    if why == "private project":
        changes = {"project": "dev"}
    elif why == "private bead":
        changes = {"bead": "sase-2"}
    else:
        world.block["private_sources"] = ["peers"]
    _link(world, world.peer("SECRET", **_said("Hush"), **changes))
    assert world.find().private == 1
    assert _plan(world) == ()


def test_an_unknown_bead_keeps_a_task_off_a_public_bead(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the agent notes nothing says that its bead is private."""

    def broken() -> Any:
        raise BobCommandError(["agents", "list"], 1, "", "boom")

    monkeypatch.setattr(world.vault, "list_agents", broken)
    _link(
        world,
        world.peer("claimed", bead="sase-2", **_said("Hush")),
        world.peer("free", **_said("Anyone may read this.")),
    )
    assert _names(world) == ["linked-claimed.md", "linked-free.md"]
    world.public.add(world.project)
    assert world.find().unreadable == 1
    assert _names(world) == ["linked-free.md"]


def test_a_private_note_is_not_named_inside_a_copy(world: LinkWorld) -> None:
    world.block["private_sources"] = ["journal"]
    peer = world.peer("beds", **_said("See [[journal]]"))
    _link(world, peer)
    (copy,) = _plan(world)
    assert "journal" not in copy.data.decode()


# --------------------------------------------------------------------------- #
# Names and limits
# --------------------------------------------------------------------------- #


def test_a_shared_block_id_gets_a_number(world: LinkWorld) -> None:
    ids = ["Beds", "beds", "beds-2", "beds", "a_b", "L" * 200]
    _link(
        world,
        *(
            world.peer(block_id, path=f"n{n}.md", **_said(f"More {n}."))
            for n, block_id in enumerate(ids)
        ),
    )
    assert _names(world) == [
        "linked-Beds.md",
        "linked-beds-2.md",
        "linked-beds-2-2.md",
        "linked-beds-3.md",
        "linked-a-b.md",
        f"linked-{'L' * 64}.md",
    ]


def test_past_a_limit_the_row_stays_and_says_so(world: LinkWorld) -> None:
    huge = world.peer("huge", notes=[{"text": BIG, "depth": 1}] * 4)
    small = [world.peer(f"p{n}", **_said("More.")) for n in range(COPY_LIMIT + 2)]
    _link(world, huge, *small)
    copies = _plan(world)
    # The one that is too long does not use up a place.
    assert [copy.name for copy in copies] == [
        f"linked-p{n}.md" for n in range(COPY_LIMIT)
    ]
    section = render_linked_tasks(
        world.find(), {copy.locator: copy.name for copy in copies}
    ).text
    assert section is not None
    assert "“The huge task”\n  ready · not copied" in section
    assert "“The p7 task”\n  ready · snapshot: linked-p7.md" in section
    assert "“The p8 task”\n  ready · not copied" in section
    assert section.count("not copied") == 3


@pytest.mark.parametrize("why", ["raw link", "broken text"])
def test_a_copy_that_cannot_be_made_costs_only_itself(
    world: LinkWorld, why: str
) -> None:
    # Two parts that are harmless apart read as one link together.
    text = "\ud800" if why == "broken text" else "[a"
    odd = world.peer("odd", **_said("x"))
    odd.mirror = {
        "title_parts": [{"t": "text", "text": "Odd"}],
        "rows": [
            {
                "id": "r1",
                "role": "note",
                "depth": 1,
                "parent": None,
                "stamp": None,
                "signer": None,
                "parts": [
                    {"t": "text", "text": text},
                    {
                        "t": "link",
                        "display": "](b)",
                        "target": {"kind": "note", "stem": "b", "path": "b.md"},
                    },
                ],
            }
        ],
        "attachments": [],
        "metadata": {"tags": []},
    }
    _link(world, odd, world.peer("fine", **_said("More.")))
    assert _names(world) == ["linked-fine.md"]
    section = render_linked_tasks(world.find()).text
    assert section is not None and "“Odd”\n  ready · not copied" in section


def test_a_copy_keeps_the_task_out_of_its_repr(world: LinkWorld) -> None:
    _link(world, world.peer("SECRET", **_said("Hush")))
    (copy,) = _plan(world)
    assert "SECRET" not in repr(copy) and "Hush" not in repr(copy)


# --------------------------------------------------------------------------- #
# Uploading, just before the bead is created
# --------------------------------------------------------------------------- #


class Uploads:
    """A draft whose three linked tasks ``a``, ``b`` and ``c`` each need a copy."""

    def __init__(self, world: LinkWorld) -> None:
        _link(world, *(world.peer(name, **_said(f"On {name}.")) for name in "abc"))
        self.linked = world.find()
        self.store = MemoryUploader()
        self.now = 0.0
        self.audience: Callable[[], str] = lambda: "private"
        self.uploader: Callable[[], Any] = lambda: self.store
        section = render_linked_tasks(self.linked).text
        assert section is not None and section.count("not copied") == 3
        self.draft = BeadDraft(
            title="T",
            description="D",
            external_ref="bob:req:abc123abc123",
            fields={"linked_tasks": section},
        )

    def run(self, draft: BeadDraft | None = None) -> BeadDraft:
        plan = CopyPlan(
            linked=self.linked,
            copies=plan_copies(self.linked),
            budget=TimeBudget(COPY_SECONDS, lambda: self.now),
            uploader=lambda: self.uploader(),
            audience=lambda: self.audience(),
        )
        prepared = PreparedMirror(self.draft, copy_plan=plan)
        return with_linked_copies(draft or self.draft, prepared)

    def named(self) -> list[str]:
        """The files the finished bead has, which are the ones its rows name."""
        made = self.run()
        section = made.fields["linked_tasks"]
        assert replace(made, fields=self.draft.fields, copies=()) == self.draft
        names = [str(wire["name"]) for wire in made.copies]
        rows = section.split("snapshot: ")[1:]
        assert [row.split("\n")[0] for row in rows] == names
        assert section.count("not copied") == 3 - len(names)
        return names


@pytest.fixture
def up(world: LinkWorld) -> Uploads:
    return Uploads(world)


ALL = ["linked-a.md", "linked-b.md", "linked-c.md"]


def test_rows_name_the_files_that_arrived(up: Uploads) -> None:
    assert up.named() == ALL
    assert up.store.uploads == 3
    # A retry finds the same bytes and sends nothing again.
    assert up.named() == ALL and up.store.uploads == 3


def test_a_failed_upload_leaves_only_that_file_out(up: Uploads) -> None:
    up.store.fail_uploads = 1
    assert up.named() == ["linked-b.md", "linked-c.md"]


def test_an_unconfirmed_file_is_never_named(up: Uploads) -> None:
    up.store.fail_verify_names = {"linked-b.md"}
    assert up.named() == ["linked-a.md", "linked-c.md"]
    up.store.fail_verify = True
    assert up.named() == []


def _raise(error: Exception) -> Any:
    raise error


@pytest.mark.parametrize(
    "error",
    [StoreError("image_refused", "refused"), ValueError("a bug"), OSError("no net")],
)
def test_no_refusal_reaches_the_dispatch(up: Uploads, error: Exception) -> None:
    kept = up.store.prepare

    def refuse(**kwargs: Any) -> Any:
        return _raise(error) if "-a." in kwargs["candidate_name"] else kept(**kwargs)

    up.store.prepare = refuse  # type: ignore[method-assign]
    assert up.named() == ["linked-b.md", "linked-c.md"]
    up.uploader = lambda: _raise(error)
    assert up.named() == []
    up.uploader, up.audience = lambda: up.store, lambda: _raise(error)
    assert up.named() == []


def test_a_descriptor_that_is_not_the_files_own_is_refused(up: Uploads) -> None:
    kept = up.store.prepare
    up.store.prepare = lambda **kwargs: {  # type: ignore[method-assign]
        **kept(**kwargs),
        "visibility": "public",
    }
    assert up.named() == []
    assert up.store.uploads == 0


@pytest.mark.parametrize("now", ["public", "unknown"])
def test_nothing_goes_up_once_the_audience_changed(up: Uploads, now: str) -> None:
    up.audience = lambda: now
    assert up.named() == []
    assert up.store.uploads == 0


def test_uploading_stops_when_the_pass_is_out_of_time(up: Uploads) -> None:
    kept = up.store.upload

    def slow(wire: Any) -> None:
        up.now += COPY_SECONDS / 2
        kept(wire)

    up.store.upload = slow  # type: ignore[method-assign]
    assert up.named() == ["linked-a.md", "linked-b.md"]


def test_a_bead_without_the_section_gets_no_files(up: Uploads) -> None:
    """An older sase quotes the rows in the description, which no file is named in."""
    plain = replace(up.draft, fields={})
    assert up.run(plain) == plain
    assert up.store.uploads == 0


def test_a_time_budget_counts_a_step_that_fails() -> None:
    ticks: Iterator[float] = iter([0.0, 4.0, 4.0, 11.0])
    budget = TimeBudget(10.0, lambda: next(ticks))
    with budget.step():
        assert not budget.spent
    with pytest.raises(ValueError), budget.step():
        raise ValueError
    assert budget.spent
