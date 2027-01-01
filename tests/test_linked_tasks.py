"""Which linked tasks a bead may show, and how each one reads."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bob_sase.errors import BobCommandError
from bob_sase.ledger import Ledger, Request
from bob_sase.ledger import LedgerState as S
from bob_sase.linked_reports import Authors
from bob_sase.linked_tasks import (
    GATHER_SECONDS,
    LINKED_TASK_LIMIT,
    LinkedTasks,
    LinkStrength,
    task_links,
)
from fakes.fake_vault import link_mirror, present_block
from fakes.linked_world import LinkWorld
from fakes.reservation import reserve


@pytest.fixture
def world() -> LinkWorld:
    return LinkWorld()


def _lists(world: LinkWorld) -> int:
    return world.vault.calls.count(("list",))


def _reads(world: LinkWorld) -> int:
    """Tasks read by locator, without the holder itself."""
    return sum(
        call[:2] == ("requests", "--task") and call[2] != "work.md#^ship"
        for call in world.vault.calls
    )


# --------------------------------------------------------------------------- #
# What a link says
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("kind", "extra", "label", "strength", "incoming"),
    [
        ("links", {"label": "tested by"}, "tested by", "labelled", False),
        ("linked-from", {"label": "tested by"}, "tested by", "labelled", True),
        ("links", {}, "links to", "plain", False),
        ("linked-from", {}, "links to", "plain", True),
        ("links", {"mention": True}, "mentions", "mention", False),
        ("linked-from", {"mention": True}, "mentions", "mention", True),
        ("depends-on", {}, "depends on", "dependency", False),
        ("blocks", {}, "depends on", "dependency", True),
        # What an older bob sends, and what no bob should.
        ("links", {"label": None, "mention": False}, "links to", "plain", False),
        ("links", {"label": 7, "mention": "yes"}, "links to", "plain", False),
    ],
)
def test_the_task_holding_the_link_is_on_the_left(
    world: LinkWorld,
    kind: str,
    extra: dict[str, Any],
    label: str,
    strength: str,
    incoming: bool,
) -> None:
    peer = world.peer()
    world.link((kind, world.vault.target(peer, **extra)))
    (link,) = task_links(world.request())
    assert (link.label, link.strength.name, link.incoming) == (
        label,
        strength,
        incoming,
    )


def test_the_strongest_link_speaks_for_a_pair(world: LinkWorld) -> None:
    target = world.vault.target(world.peer())
    labelled = {**target, "label": "tested by", "label_description": "It has tests."}
    every = [
        ("links", {**target, "mention": True}),
        ("linked-from", target),
        ("depends-on", target),
        ("links", labelled),
    ]
    for count, strength in enumerate(LinkStrength, 1):
        for order in (every[:count], every[:count][::-1]):
            world.link(*order, text=[target])
            (link,) = task_links(world.request())
            assert link.strength is strength
    assert (link.label, link.sentence) == ("tested by", "It has tests.")


def test_only_links_to_other_tasks_count(world: LinkWorld) -> None:
    peer = world.vault.target(world.peer())
    world.link(
        ("links", world.vault.target(world.holder)),
        ("links", {**peer, "kind": "note", "locator": None}),
        ("links", {**peer, "kind": "missing"}),
        text=[world.vault.target(world.holder)],
    )
    assert task_links(world.request()) == ()
    assert world.find() == LinkedTasks()
    assert _lists(world) == 0


def test_a_link_in_a_requirement_or_a_note_is_a_mention(world: LinkWorld) -> None:
    first = world.vault.target(world.peer("first"))
    second = world.vault.target(world.peer("second"))
    world.link()
    assert world.holder.mirror is not None
    world.holder.mirror["rows"] = [
        {
            "id": f"r{n}",
            "role": role,
            "depth": 1,
            "parent": None,
            "parts": [{"t": "link", "display": "it", "target": target}],
            **extra,
        }
        for n, (role, target, extra) in enumerate(
            [
                ("req", first, {"req_n": 1, "path": "1", "state": "pending"}),
                ("note", second, {"stamp": None, "signer": None}),
            ],
            1,
        )
    ]
    links = task_links(world.request())
    assert [link.target.locator for link in links] == [
        "peers.md#^first",
        "peers.md#^second",
    ]
    assert {link.label for link in links} == {"mentions"}


# --------------------------------------------------------------------------- #
# Whose bead it is
# --------------------------------------------------------------------------- #


def test_a_bead_claimed_on_any_machine_is_found(world: LinkWorld) -> None:
    """No ledger is asked: the peer's bead comes from its agent note."""
    world.link(("links", world.vault.target(world.peer(bead="sase-2"))))
    found = world.find()
    assert [task.bead_id for task in found.tasks] == ["sase-2"]
    assert found.tasks[0].request.snapshot.title == "The peer task"
    assert found.bound_beads == {"peers.md#^peer": "sase-2"}


def test_the_newest_generation_wins(world: LinkWorld) -> None:
    peer = world.peer(bead="sase-2")
    world.vault.claims["sase-2"]["next"] = "sase-3"
    world.vault.claimed_elsewhere("sase-3", "private")
    world.link(("links", world.vault.target(peer)))
    assert [task.bead_id for task in world.find().tasks] == ["sase-3"]

    # A loop of notes ends, and a note bob does not list ends the walk.
    world.vault.claims["sase-3"]["next"] = "sase-2"
    assert [task.bead_id for task in world.find().tasks] == ["sase-3"]
    world.vault.claims["sase-3"]["next"] = "sase-gone"
    assert [task.bead_id for task in world.find().tasks] == ["sase-3"]


def test_a_task_nobody_claimed_is_shown_without_a_bead(world: LinkWorld) -> None:
    peer = world.peer()
    peer.links.append("agents/2026/interactive")
    world.vault.listed.append({"stem": "interactive", "state": "running"})
    world.link(("links", world.vault.target(peer)))
    found = world.find()
    assert [task.bead_id for task in found.tasks] == [None]
    assert found.bound_beads == {} and world.bead_links() == ()


@pytest.mark.parametrize("listing", ["empty", "failing"])
def test_the_ledger_knows_a_bead_without_an_agent_note(
    world: LinkWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listing: str
) -> None:
    peer = world.peer()
    world.link(("links", world.vault.target(peer)))
    if listing == "failing":
        monkeypatch.setattr(world.vault, "list_agents", _broken)

    ledger = Ledger.connect(tmp_path / "ledger.sqlite")
    _drafted(ledger)
    try:
        found = world.find(world.finder(ledger=ledger))
    finally:
        ledger.close()
    assert found.bound_beads == {"peers.md#^peer": "sase-9"}


def _drafted(ledger: Ledger, bead: str = "sase-9") -> Request:
    """A run at the peer's address, which has its bead but no agent note yet."""
    run = reserve(ledger, "peers.md#^peer")
    return ledger.transition(
        run.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id=bead
    )


def _reused(world: LinkWorld, ledger: Ledger) -> None:
    """The peer's ID belonged to an archived task, whose run the ledger has here."""
    run = _drafted(ledger)
    old = world.peer("old", bead="sase-9", path="done/peers_done.md")
    at = world.vault.locator("done/peers_done.md", old)
    world.vault.claims["sase-9"] |= {"request": run.request_id, "task": at}


def test_a_new_task_has_no_bead_of_the_archived_one_whose_id_it_has(
    world: LinkWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.link(("links", world.vault.target(world.peer())))
    ledger = Ledger.connect(tmp_path / "ledger.sqlite")
    try:
        _reused(world, ledger)
        found = world.find(world.finder(ledger=ledger))
        assert found.bound_beads == {} and len(found.tasks) == 1

        # Nobody can tell whose run it is, so the link is only counted.
        def busy(_stem: str) -> Any:
            raise world.vault._error("show", "lock_busy", "busy", exit=1)

        monkeypatch.setattr(world.vault, "show_agent", busy)
        found = world.find(world.finder(ledger=ledger))
        assert found.tasks == () and found.unreadable == 1
    finally:
        ledger.close()


def test_a_preview_has_no_authors_of_the_archived_task(
    world: LinkWorld, tmp_path: Path
) -> None:
    peer, other = world.peer(), world.peer("other")
    link_mirror(peer, ("links", world.vault.target(other)))
    line = world.vault.request_for_task("peers.md#^peer")
    ledger = Ledger.connect(tmp_path / "ledger.sqlite")
    try:
        run = _drafted(ledger)
        finder = world.finder(ledger=ledger)
        assert finder.preview_authors(line) == Authors.for_request(run)
    finally:
        ledger.close()
    ledger = Ledger.connect(tmp_path / "other.sqlite")
    try:
        _reused(world, ledger)
        assert world.finder(ledger=ledger).preview_authors(line) == Authors()
    finally:
        ledger.close()


def test_ledger_fallback_looks_past_withdrawals(
    world: LinkWorld, tmp_path: Path
) -> None:
    peer = world.peer()
    world.link(("links", world.vault.target(peer)))
    ledger = Ledger.connect(tmp_path / "ledger.sqlite")
    try:
        anchor = "peers.md#^peer"
        for claimed in (False, True):
            if claimed:
                run = reserve(ledger, anchor)
                ledger.transition(
                    run.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id="sase-9"
                )
                ledger.transition(run.request_id, expect=S.DRAFTED, to=S.CLAIMED)
                ledger.transition(run.request_id, expect=S.CLAIMED, to=S.DROPPED)
            unused = reserve(ledger, anchor)
            ledger.withdraw(
                unused.request_id,
                expect=S.RESERVED,
                reason="tag removed",
                bead_id=f"unused-{unused.generation}",
                closed=True,
            )
            found = world.find(world.finder(ledger=ledger))
            assert found.bound_beads == ({anchor: "sase-9"} if claimed else {})
    finally:
        ledger.close()


def _broken(*_args: Any) -> Any:
    raise BobCommandError(["agents", "list"], 1, "", "boom [[Secret]]")


def test_one_pass_lists_the_agents_once(world: LinkWorld) -> None:
    for n in range(3):
        world.peer(f"p{n}", bead=f"sase-{n}")
    targets = [world.vault.target(task) for task in world.vault.notes["peers.md"]]
    world.link(*(("links", target) for target in targets))
    finder = world.finder()
    assert len(world.find(finder).tasks) == 3
    assert len(world.find(finder).tasks) == 3
    assert _lists(world) == 1


def test_a_failed_list_is_not_tried_again(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def broken() -> Any:
        calls.append(1)
        return _broken()

    monkeypatch.setattr(world.vault, "list_agents", broken)
    world.link(
        ("links", world.vault.target(world.peer("a", bead="sase-1"))),
        ("links", world.vault.target(world.peer("b", bead="sase-2"))),
    )
    found = world.find()
    # The tasks still show; only their beads are unknown.
    assert [task.bead_id for task in found.tasks] == [None, None]
    assert len(calls) == 1


# --------------------------------------------------------------------------- #
# Privacy
# --------------------------------------------------------------------------- #


def _public(world: LinkWorld) -> None:
    world.public.add(world.project)


def test_a_public_bead_shows_a_public_peer(world: LinkWorld) -> None:
    _public(world)
    world.link(
        ("links", world.vault.target(world.peer(bead="sase-2", audience="public")))
    )
    assert world.find().bound_beads == {"peers.md#^peer": "sase-2"}


@pytest.mark.parametrize(
    "why",
    [
        "private agent note",
        "agent note without a visibility",
        "private project",
        "private project in its own block",
        "no project",
        "private source",
        "email task",
        "public output off",
    ],
)
def test_a_public_bead_never_names_a_private_peer(world: LinkWorld, why: str) -> None:
    _public(world)
    kwargs: dict[str, Any] = {"audience": "public"}
    if why == "private agent note":
        kwargs["audience"] = "private"
    elif why == "private project":
        kwargs["project"] = "dev"
    elif why == "private project in its own block":
        kwargs["sase_block"] = present_block("+dev")
    elif why == "no project":
        kwargs["project"] = "nowhere"
    elif why == "private source":
        world.block["private_sources"] = ["peers"]
    elif why == "email task":
        kwargs["flags"] = {"gmail": True}
    elif why == "public output off":
        world.block["allow_public"] = False
    peer = world.peer(bead="sase-2", **kwargs)
    if why == "agent note without a visibility":
        del world.vault.claims["sase-2"]["visibility"]
    world.link(("links", world.vault.target(peer)), text=[world.vault.target(peer)])

    found = world.find()
    assert found == LinkedTasks(private=1)
    assert found.bound_beads == {} and world.bead_links() == ()
    assert "peer" not in repr(found)


@pytest.mark.parametrize("project", ["dev", "nowhere"])
def test_a_private_bead_shows_any_task(world: LinkWorld, project: str) -> None:
    world.block["private_sources"] = ["peers"]
    peer = world.peer(bead="dev-2", project=project)
    world.link(("links", world.vault.target(peer)))
    assert world.find().bound_beads == {"peers.md#^peer": "dev-2"}


def test_an_unknown_audience_shows_nothing(world: LinkWorld) -> None:
    world.link(("links", world.vault.target(world.peer(bead="sase-2"))))
    project = next(p for p in world.projects_list if p.name == "sase")
    for visibility in (None, "unknown", "elsewhere"):
        found = world.finder().find(
            world.request(), project=project, visibility=visibility
        )
        assert found == LinkedTasks(private=1)


def test_a_found_task_keeps_its_text_out_of_its_repr(world: LinkWorld) -> None:
    peer = world.vault.target(world.peer(), label="secretly", label_description="Hush.")
    world.link(("links", peer))
    found = world.find()
    assert len(found.tasks) == 1
    shown = repr(found) + repr(found.tasks[0]) + repr(found.tasks[0].link)
    for secret in ("peer", "secretly", "Hush"):
        assert secret not in shown


# --------------------------------------------------------------------------- #
# Never in the way
# --------------------------------------------------------------------------- #


def test_the_switch_reads_nothing(world: LinkWorld) -> None:
    world.block["linked_tasks"] = {"enabled": False}
    world.link(("links", world.vault.target(world.peer(bead="sase-2"))))
    assert world.find() == LinkedTasks()
    assert _reads(world) == _lists(world) == 0


def test_an_unknown_project_reads_nothing(world: LinkWorld) -> None:
    world.link(("links", world.vault.target(world.peer(bead="sase-2"))))
    found = world.finder().find(world.request(), project=None, visibility="private")
    assert found == LinkedTasks()
    assert _reads(world) == _lists(world) == 0


def test_a_task_that_cannot_be_read_is_only_counted(world: LinkWorld) -> None:
    gone = world.vault.target(world.peer("gone"))
    kept = world.vault.target(world.peer("kept", bead="sase-2"))
    del world.vault.notes["peers.md"][0]
    world.link(("links", gone), ("links", {**kept, "locator": None}), ("links", kept))
    found = world.find()
    assert found.unreadable == 2 and found.private == 0
    assert found.bound_beads == {"peers.md#^kept": "sase-2"}


@pytest.mark.parametrize(
    "extra",
    [
        {"label": "see [[Secret Note]]"},
        {"label": "tested by", "label_description": "Read [[Secret Note]] first."},
        {"label": "tested by", "label_description": "At obsidian://open?vault=bob."},
    ],
)
def test_words_with_raw_links_stay_off_the_bead(
    world: LinkWorld, extra: dict[str, Any]
) -> None:
    peer = world.peer(bead="sase-2")
    world.link(("links", world.vault.target(peer, **extra)))
    assert world.find() == LinkedTasks(unreadable=1)
    assert world.bead_links() == ()


def test_the_limit_counts_the_rest(world: LinkWorld) -> None:
    peers = [world.peer(f"p{n}") for n in range(LINKED_TASK_LIMIT + 3)]
    world.link(*(("links", world.vault.target(task)) for task in peers))
    found = world.find()
    assert len(found.tasks) == LINKED_TASK_LIMIT and found.over_limit == 3
    assert _reads(world) == LINKED_TASK_LIMIT


def test_one_pass_stops_reading_when_its_time_is_up(world: LinkWorld) -> None:
    """The dispatch tick holds the ledger lock, so a slow vault must not stall it."""
    peers = [world.peer(f"p{n}") for n in range(4)]
    world.link(*(("links", world.vault.target(task)) for task in peers))
    now = [0.0]

    def clock() -> float:
        now[0] += GATHER_SECONDS / 4
        return now[0]

    finder = world.finder(clock=clock)
    first = world.find(finder)
    assert len(first.tasks) + first.unreadable == 4
    second = world.find(finder)
    assert (len(second.tasks), second.unreadable) == (0, 4)


def test_a_withdrawn_draft_is_never_a_link_target(
    world: LinkWorld, tmp_path: Path
) -> None:
    from contextlib import closing

    peer = world.peer()
    world.link(("links", world.vault.target(peer)))
    with closing(Ledger.connect(tmp_path / "ledger.sqlite")) as ledger:
        req = reserve(ledger, "peers.md#^peer")
        ledger.transition(
            req.request_id, expect=S.RESERVED, to=S.DRAFTED, bead_id="sase-8"
        )
        ledger.withdraw(req.request_id, expect=S.DRAFTED, reason="gone")
        found = world.find(world.finder(ledger=ledger))
        assert [task.bead_id for task in found.tasks] == [None]


def test_public_routing_uses_discovery_only(world: LinkWorld) -> None:
    from bob_sase.sase_api import FakeSaseBlockAnalyzer

    _public(world)
    analyzer = FakeSaseBlockAnalyzer()
    peer = world.peer(sase_block=present_block("%model:small"))
    world.link(("links", world.vault.target(peer)))
    assert len(world.find(world.finder(analyzer=analyzer)).tasks) == 1
    assert [call.include_macros for call in analyzer.calls] == [False]


def test_the_record_is_cached_but_a_beads_permission_is_not(world: LinkWorld) -> None:
    peer = world.peer(bead="design-1")
    world.link(("links", world.vault.target(peer)))
    finder = world.finder()
    assert world.find(finder).bound_beads == {"peers.md#^peer": "design-1"}
    _public(world)
    assert world.find(finder) == LinkedTasks(private=1)
    assert _reads(world) == 1


def test_agent_links_are_taken_from_the_newer_task_record(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = world.peer()
    world.link(("links", world.vault.target(peer)))
    peer.links.append("agents/2026/design-1")
    world.vault.claimed_elsewhere("design-1", "private")
    assert world.find().bound_beads == {"peers.md#^peer": "design-1"}
    _public(world)
    assert world.find() == LinkedTasks(private=1)
    monkeypatch.setattr(world.vault, "list_agents", _broken)
    assert world.find() == LinkedTasks(unreadable=1)
