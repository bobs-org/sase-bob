"""Report rows from Bob link targets, including the public-bead boundary."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from bob_sase.draft import prepare_bead_projection
from bob_sase.linked_reports import Authors
from bob_sase.linked_section import render_linked_tasks
from bob_sase.linked_tasks import LINKED_TASK_LIMIT, LinkedTasks, TimeBudget, task_links
from bob_sase.mirror import PRIVATE_LINK
from bob_sase.models import NoteInstructions
from bob_sase.sase_client import SaseClient
from fakes.fake_bob import FakeCli
from fakes.fake_vault import link_mirror
from fakes.linked_world import LinkWorld
from fakes.reports import FACTS, PATH, TITLE, linked, note, repo, report, resolver


@pytest.fixture
def world() -> LinkWorld:
    return LinkWorld()


def text(found: LinkedTasks) -> str:
    return render_linked_tasks(found).text or ""


def test_one_batch_separates_projects_and_keeps_stronger_label(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = resolver(monkeypatch, world, repo(), repo("dale", "private"))
    peer = world.vault.target(world.peer(bead="app-8"), report=report())
    world.link(
        ("linked-from", {**note(), "label": "tested by"}), text=[peer, note("dale")]
    )
    finder = world.finder()
    result = text(world.find(finder))
    assert f"“The peer task” — tested by → this task\n  {FACTS} · bead:app-8" in result
    assert (
        f"this task — mentions → “{TITLE}”\n  report in dale · research:{PATH}"
        in result
    )
    assert result.count("research:") == 2 and "0123abc" not in result
    assert text(world.find(finder)) == result
    assert calls == [[f"atlas research:{PATH}", f"dale research:{PATH}"]]


def test_notes_share_the_limit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world)
    notes = [
        note(repo={**report()["repo"], "path": f"202612/{i}.md"}) for i in range(21)
    ]
    world.link(text=notes)
    found = world.find()
    assert len(found.notes) == LINKED_TASK_LIMIT and found.over_limit == 1
    assert text(found).count("report in atlas") == LINKED_TASK_LIMIT


@pytest.mark.parametrize(
    "agent",
    [
        "atlas-264",
        "atlas-264.final",
        "host.atlas-264--code",
        "research.atlas-264.final",
        "helper",
        "group--review",
    ],
)
def test_own_report_has_no_row_or_count(world: LinkWorld, agent: str) -> None:
    world.link(("links", note(agent=agent)))
    who = Authors(frozenset({"atlas-264", "helper", "group"}))
    assert not task_links(world.request(), authors=who)


@pytest.mark.parametrize("agent", ["atlas-26", "atlas-2641", "other-atlas-264"])
def test_a_similar_name_is_not_ours(world: LinkWorld, agent: str) -> None:
    world.link(("links", note(agent=agent)))
    assert task_links(world.request(), authors=Authors(frozenset({"atlas-264"})))


@pytest.mark.parametrize(
    ("kind", "label", "stamp", "hidden"),
    [
        ("linked-from", None, "2026-11-14T09:12-0500", True),
        ("linked-from", None, "2026-11-14T09:00-0500", False),
        ("linked-from", "cites", "2026-11-14T09:12-0500", False),
        ("links", None, "2026-11-14T09:12-0500", False),
        ("linked-from", None, "bad", False),
    ],
)
def test_authorless_incoming_link(
    world: LinkWorld,
    kind: str,
    label: str | None,
    stamp: str,
    hidden: bool,
) -> None:
    world.link((kind, {**note(agent=None, captured=stamp), "label": label}))
    who = Authors(frozenset({"atlas-2"}), datetime(2026, 11, 14, 14, tzinfo=UTC))
    assert bool(task_links(world.request(), authors=who)) != hidden
    assert task_links(world.request())


@pytest.mark.parametrize(
    ("default", "agent", "stamp", "hidden"),
    [
        (True, None, "2026-11-14T09:12-0500", True),
        (True, None, "2026-11-14T09:00-0500", False),
        (True, "dale-7", "2026-11-14T09:12-0500", False),
        # A bob that does not send the field yet.
        (None, None, "2026-11-14T09:12-0500", False),
    ],
)
def test_a_label_bob_chose_itself_counts_as_none(
    world: LinkWorld, default: bool | None, agent: str | None, stamp: str, hidden: bool
) -> None:
    link = {**note(agent=agent, captured=stamp), "label": "closed after"}
    if default is not None:
        link["default_label"] = default
    world.link(("linked-from", link))
    who = Authors(frozenset({"atlas-2"}), datetime(2026, 11, 14, 14, tzinfo=UTC))
    shown = task_links(world.request(), authors=who)
    assert bool(shown) != hidden
    assert all(item.label == "closed after" for item in shown)


def test_preview_uses_the_latest_note(world: LinkWorld) -> None:
    world.holder.links.append("agents/2026/atlas-41")
    world.vault.claimed_elsewhere("atlas-41", "private")
    world.vault.claims["atlas-41"]["next"] = "atlas-42"
    world.vault.claimed_elsewhere("atlas-42", "private")
    world.link(text=[note()])
    line = world.request()
    assert not task_links(line, authors=world.finder().preview_authors(line))


@pytest.mark.parametrize("reason", ["private", "unknown", "reading task"])
def test_public_bead_hides_even_an_alias(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, fake_gh: FakeCli, reason: str
) -> None:
    world.public.add(world.project)
    fake_gh.respond(["repo", "view"], exit=1, stderr=TITLE)
    calls = resolver(
        monkeypatch,
        world,
        repo(
            visibility={
                "private": "private",
                "unknown": None,
                "reading task": "public",
            }[reason]
        ),
    )
    peer = world.peer(bead="app-7" if reason == "reading task" else None)
    target = world.vault.target(peer, display=TITLE, report=report())
    world.link(("links", note()), text=[target, {**note(), "display": TITLE}])
    found = world.find()
    assert found.private == 1 and not calls
    worker = prepare_bead_projection(world.request(), linked=found).worker
    assert PRIVATE_LINK in worker.text
    for secret in (TITLE, PATH, "atlas", "app-7"):
        assert secret not in text(found) + worker.text + repr(found)


def test_a_rename_uses_the_visibility_answer_even_on_a_later_pass(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, fake_gh: FakeCli
) -> None:
    world.public.add(world.project)
    fake_gh.respond(
        [
            "repo",
            "view",
            "example/former--research",
            "--json",
            "visibility,nameWithOwner",
        ],
        json_data={"nameWithOwner": "Example/ATLAS--research", "visibility": "PUBLIC"},
    )
    world.link(text=[note("former")])
    for _ in range(2):
        resolver(monkeypatch, world)
        assert FACTS in text(world.find())
    assert len(fake_gh.argvs()) == 1


@pytest.mark.parametrize(
    "failure",
    [
        "old reader",
        "unavailable",
        "linked_other",
        "project",
        "ref",
        "error",
        "ambiguous",
    ],
)
def test_failure_keeps_the_lane(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    copies = (
        [repo(), replace(repo(), project_key="another")]
        if failure == "ambiguous"
        else [repo()]
    )
    resolver(monkeypatch, world, *copies)
    called = []

    def resolve(self: SaseClient, key: str, items: list[str], **kwargs: Any) -> Any:
        called.append(items)
        if failure == "error":
            raise RuntimeError(TITLE)
        if failure == "unavailable":
            return None
        answer = linked(items)
        if failure == "linked_other":
            answer["items"][0]["status"] = failure
        else:
            answer["items"][0][failure] = "wrong"
        return answer

    monkeypatch.setattr(SaseClient, "resolve_evidence", resolve)
    if failure == "old reader":
        monkeypatch.setattr("bob_sase.enforcement.detect_project_read", lambda: False)
    world.link(text=[world.vault.target(world.peer(), report=report())])
    output = text(world.find())
    assert output.endswith("“The peer task”\n  ready")
    assert bool(called) == (failure not in ("old reader", "ambiguous"))


def test_lookup_shares_the_budget(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world)
    clock = [0.0]
    timeouts = []

    def slow(*args: Any, timeout: float) -> None:
        timeouts.append(timeout)
        clock[0] += timeout
        raise TimeoutError

    monkeypatch.setattr(SaseClient, "resolve_evidence", slow)
    budget = TimeBudget(3, lambda: clock[0])
    world.link(text=[world.vault.target(world.peer(), report=report())])
    assert text(world.find(world.finder(gathering=budget))).endswith("ready")
    assert timeouts == [3] and budget.spent


def test_unaddressed_old_and_disabled(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.public.add(world.project)
    calls = resolver(monkeypatch, world)
    world.link(text=[world.vault.target(world.peer(), report=report(repo=None))])
    assert text(world.find()).endswith("ready")
    world.link(text=[world.vault.target(world.peer("article"))])
    assert text(world.find()).endswith("ready")
    world.block["linked_tasks"] = {"enabled": False}
    world.link(text=[{**note(), "display": TITLE}])
    found = world.find()
    assert found == LinkedTasks() and not calls
    worker = prepare_bead_projection(world.request(), linked=found).worker
    assert TITLE not in worker.text and PRIVATE_LINK in worker.text


def test_copy_names_a_report_but_never_follows_it(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = resolver(monkeypatch, world, repo(), repo("dale"))
    root = world.peer("first")
    reading = world.peer("reading")
    link_mirror(reading, ("links", world.vault.target(world.peer("beyond"))))
    link_mirror(root, ("links", world.vault.target(reading, report=report())))
    world.link(("links", world.vault.target(root)), text=[note("dale")])
    (copy,) = world.copies()
    assert FACTS in copy.data.decode()
    assert ("requests", "--task", "peers.md#^beyond") not in world.vault.calls
    assert calls == [[f"dale research:{PATH}", f"atlas research:{PATH}"]]


def test_unaddressed_inline_note_uses_its_title(world: LinkWorld) -> None:
    world.link(text=[note(repo=None)])
    row = text(world.find())
    assert TITLE in row and "report in" not in row


def test_preview_omits_own_reports_reached_only_through_a_copy(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = resolver(monkeypatch, world)
    world.holder.links.append("agents/2026/atlas-42")
    world.vault.claimed_elsewhere("atlas-42", "private")
    root = world.peer("first")
    link_mirror(root, ("links", note()))
    world.link(("links", world.vault.target(root)))
    line = world.request()
    finder = world.finder()
    found = finder.find(
        line,
        project=world.projects_list[0],
        visibility="private",
        authors=finder.preview_authors(line),
        copies=True,
    )
    assert found.tasks and not found.copies and not calls


def test_public_copy_redacts_a_private_report_alias(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.public.add(world.project)
    calls = resolver(monkeypatch, world, repo(visibility="private"))
    root = world.peer("first")
    link_mirror(
        root,
        ("links", world.vault.target(world.peer("second"))),
        text=[{**note(), "display": TITLE}],
    )
    world.link(("links", world.vault.target(root)))
    (copy,) = world.copies()
    content = copy.data.decode()
    assert not calls and TITLE not in content and PATH not in content
    assert PRIVATE_LINK in content


def test_report_note_on_a_nested_title_only_task(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world)
    root = world.peer("first")
    middle = world.peer("second")
    link_mirror(middle, ("links", note()))
    link_mirror(root, ("links", world.vault.target(middle)))
    world.link(("links", world.vault.target(root)))
    (copy,) = world.copies()
    assert FACTS in copy.data.decode()


# --------------------------------------------------------------------------- #
# The same words inside the task's text
# --------------------------------------------------------------------------- #


def _worker(world: LinkWorld) -> str:
    return prepare_bead_projection(world.request(), linked=world.find()).worker.text


def test_the_text_and_the_row_say_the_same(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world, repo(), repo("dale"))
    task = world.vault.target(world.peer(bead="app-8"), report=report())
    bare = {**note("dale"), "display": "cache"}
    world.link(text=[bare, note("dale"), task, {**task, "display": "the task"}])
    dale = f"report in dale · research:{PATH}"
    assert _worker(world).split("\n")[0] == (
        f"Ship the notes “{TITLE}” ({dale})the study ({dale})"
        f"“The peer task” ({FACTS}) (bead:app-8)the task ({FACTS}) (bead:app-8)"
    )


def test_a_note_beside_its_reading_task_keeps_the_reports_title(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world)
    task = world.vault.target(world.peer(), report=report())
    world.link(("links", task), text=[{**note(), "display": "cache"}])
    assert len(world.find().items) == 1
    assert _worker(world).startswith(f"Ship the notes “{TITLE}” ({FACTS})\n")


@pytest.mark.parametrize("reason", ["own", "no address", "not found", "past the limit"])
def test_a_report_without_a_report_row_reads_as_before(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    resolver(monkeypatch, world)
    link = {**note(), "display": "cache"}
    before: list[Any] = []
    if reason == "own":
        world.holder.links.append("agents/2026/atlas-42")
        world.vault.claimed_elsewhere("atlas-42", "private")
    elif reason == "no address":
        link["report"] = report(repo=None)
    elif reason == "not found":
        monkeypatch.setattr(SaseClient, "resolve_evidence", lambda *a, **k: None)
    else:
        before = [
            note(repo={**report()["repo"], "path": f"202612/{i}.md"})
            for i in range(LINKED_TASK_LIMIT)
        ]
    world.link(text=[*before, link])
    line, finder = world.request(), world.finder()
    found = finder.find(
        line,
        project=world.projects_list[0],
        visibility="private",
        authors=finder.preview_authors(line),
    )
    text = prepare_bead_projection(line, linked=found).worker.text.split("\n")[0]
    assert text.endswith("cache") and TITLE not in text and PATH not in text


def test_an_unsafe_report_title_keeps_the_notes_name(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world)
    world.link(text=[{**note(title="See [x](y.md)"), "display": "cache"}])
    assert _worker(world).startswith(f"Ship the notes cache ({FACTS})\n")
    assert FACTS in text(world.find()) and "y.md" not in text(world.find())


def test_inherited_instructions_keep_their_links(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver(monkeypatch, world)
    world.link(text=[note()])
    line = world.request()
    link = line.snapshot.title_parts[-1]  # type: ignore[index]
    held = replace(
        line.parent_chain[0],
        instructions=NoteInstructions(items=((link,),)),
    )
    line = replace(line, parent_chain=(held, *line.parent_chain[1:]))
    projection = prepare_bead_projection(line, linked=world.find())
    assert FACTS in projection.worker.text
    assert projection.instructions is not None
    assert projection.instructions.endswith("- the study")
