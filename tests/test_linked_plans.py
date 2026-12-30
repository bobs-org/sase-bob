"""Approved plans belong only to visible, direct Linked Tasks rows."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bob_sase import sase_api
from bob_sase.draft import _draft_links, prepare_bead_projection
from bob_sase.linked_section import render_linked_tasks, task_facts
from bob_sase.linked_tasks import LinkedTaskFinder, TimeBudget
from bob_sase.sase_client import SaseProject
from bob_sase.visibility import StoreVisibility, VisibilityResolver
from fakes.fake_vault import link_mirror
from fakes.linked_world import LinkWorld

SASE = "gh_sase-org__sase"
DEV = "gh_bbugyi200__dev"
PLAN = "plan:202612/garden.md"


def _world(*beads: str) -> LinkWorld:
    world = LinkWorld()
    world.link(
        *(
            (
                "links",
                world.vault.target(world.peer(f"p{i}", bead=bead, audience="public")),
            )
            for i, bead in enumerate(beads)
        )
    )
    return world


def _text(world: LinkWorld, finder: LinkedTaskFinder | None = None) -> str:
    return render_linked_tasks(world.find(finder)).text or ""


@pytest.mark.contract
@pytest.mark.parametrize("preflight", [True, False])
def test_only_the_exact_task_links_count_and_one_store_open_serves_the_pass(
    monkeypatch: pytest.MonkeyPatch, preflight: bool
) -> None:
    from sase.bead.model import BeadLink, Issue, IssueType

    world = _world("sase-1", "sase-2", "sase-3", "sase-4", "sase-5")
    link = BeadLink(PLAN, "implements", "approved plan for this task", "derived", "in")
    older = replace(link, target_ref="plan:202611/soil.md")
    others = [
        replace(older, origin="manual"),
        replace(older, description="plan for its own bead"),
        replace(older, relation="related"),
        replace(older, direction="out"),
        replace(older, target_ref="research:202612/other.md"),
        replace(older, target_ref="plan:202612/[[other]].md"),
        replace(older, target_ref="plan:202612/../other.md"),
        replace(older, target_ref="plan:202612/other\n.md"),
    ]
    many = [
        replace(link, target_ref=f"plan:202612/{name}.md")
        for name in ("z", "b", "a", "z", "d", "c")
    ]
    issues = [
        Issue("sase-1", "One", issue_type=IssueType.TASK, links=[link, *others]),
        Issue("sase-2", "Many", issue_type=IssueType.TASK, links=many),
        Issue("sase-3", "None", issue_type=IssueType.TASK, links=others),
        Issue("sase-4", "Epic", issue_type=IssueType.PLAN, links=[link]),
        Issue("sase-5", "Phase", issue_type=IssueType.PHASE, links=[link]),
    ]
    opened = []

    def store(key: str) -> Any:
        opened.append(key)
        return nullcontext((Path(key), Path(key), None))

    monkeypatch.setattr(sase_api, "all_issues_in_store", lambda checkout: issues)
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda bead: {SASE})
    beads = sase_api.SaseBeads(open_store=store).for_run(sase_api.RunReads())
    finder = world.finder(beads=beads)
    if preflight:
        beads.draft(SASE, "bob:req:example", None)
    text = _text(world, finder)
    assert f"ready · bead:sase-1 · approved {PLAN}\n" in text
    assert (
        "ready · bead:sase-2 · approved plan:202612/a.md, plan:202612/b.md, "
        "plan:202612/c.md, +2 more\n" in text
    )
    assert text.count("approved") == 2 and text.count("ready · bead:") == 5
    assert "other" not in text and "soil" not in text
    assert _text(world, finder) == text
    assert opened == [SASE]


def test_an_optional_read_failure_does_not_fail_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = []

    def store(key: str) -> Any:
        opened.append(key)
        if len(opened) == 1:
            raise OSError(PLAN)
        return nullcontext((Path(key), Path(key), None))

    monkeypatch.setattr(sase_api, "bead_project_keys", lambda bead: {SASE})
    monkeypatch.setattr(sase_api, "all_issues_in_store", lambda checkout: [])
    beads = sase_api.SaseBeads(open_store=store).for_run(sase_api.RunReads())
    world = _world("sase-1", "sase-2")
    assert _text(world, world.finder(beads=beads)).count("ready · bead:") == 2
    assert opened == [SASE]
    assert not beads.draft(SASE, "bob:req:example", None).matches
    assert opened == [SASE, SASE]


@pytest.mark.parametrize("failure", ["none", "ambiguous", "unknown", "read", "timeout"])
def test_failed_lookup_keeps_the_row(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    world = _world("sase-1")
    opened = []
    keys = {"none": set(), "ambiguous": {DEV, SASE}, "unknown": {"missing"}}
    monkeypatch.setattr(
        sase_api, "bead_project_keys", lambda bead: keys.get(failure, {SASE})
    )

    def broken(key: str) -> Any:
        opened.append(key)
        raise (TimeoutError if failure == "timeout" else OSError)(PLAN)

    monkeypatch.setattr(sase_api, "machine_store", broken)
    assert _text(world).endswith("ready · bead:sase-1")
    assert opened == ([SASE] if failure in {"read", "timeout"} else [])
    assert PLAN not in caplog.text


@pytest.mark.parametrize("expires", ["direct", "project", "store"])
def test_direct_rows_have_priority_and_no_lookup_starts_out_of_time(
    monkeypatch: pytest.MonkeyPatch, expires: str
) -> None:
    world = _world("sase-1", "sase-2")
    now = 0.0
    steps = []
    read = world.vault.request_for_task

    def step(name: str) -> None:
        nonlocal now
        steps.append(name)
        if name == expires:
            now += 1.0

    def direct(locator: str) -> Any:
        if locator.endswith("#^p1"):
            step("direct")
        return read(locator)

    def keys(bead: str) -> set[str]:
        step("project")
        return {SASE}

    def plans(*args: Any) -> tuple[str, ...]:
        step("store")
        return (PLAN,)

    monkeypatch.setattr(world.vault, "request_for_task", direct)
    monkeypatch.setattr(sase_api, "bead_project_keys", keys)
    monkeypatch.setattr(sase_api.RunReads, "approved_plan_refs", plans)
    finder = world.finder(gathering=TimeBudget(1, lambda: now))
    text = _text(world, finder)
    assert text.count("ready · bead:") == 2 and PLAN not in text
    order = ["direct", "project", "store"]
    assert steps == order[: order.index(expires) + 1]


@pytest.mark.parametrize("visibility", ["private", "unknown", "public"])
def test_public_destination_checks_the_beads_project_even_after_a_private_read(
    monkeypatch: pytest.MonkeyPatch, visibility: str
) -> None:
    # The task routes to sase today. Its actual bead belongs to dev.
    world = _world("dev-1", "dev-2")
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda bead: {DEV})
    monkeypatch.setattr(sase_api.RunReads, "approved_plan_refs", lambda *args: (PLAN,))
    stores = VisibilityResolver(())
    checks = []

    def check(
        owner: SaseProject, store: str, *, fresh: bool, timeout: float
    ) -> StoreVisibility:
        checks.append((owner.key, store, fresh, timeout))
        return StoreVisibility(None, visibility, "metadata")

    monkeypatch.setattr(world, "report_stores", lambda: stores, raising=False)
    monkeypatch.setattr(stores, "for_store", check)
    finder = world.finder(gathering=TimeBudget(2, lambda: 0))
    private = _text(world, finder)
    assert private.count(f" · approved plan in dev · {PLAN}") == 2
    assert DEV not in private and not checks
    world.public.add("sase")
    for _ in range(2):
        text = _text(world, finder)
        assert text.count("ready · bead:dev-") == 2
        assert (PLAN in text) == (visibility == "public")
        assert ("approved" in text) == (visibility == "public")
    assert checks == [(DEV, "plans", True, 2)]
    _text(world)
    assert len(checks) == 2


def test_only_the_direct_row_changes_and_copies_never_name_a_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = LinkWorld()
    root = world.peer("root")
    guide = world.peer("guide", bead="sase-1")
    far = world.peer("far", bead="sase-2")
    target = world.vault.target(guide)
    link_mirror(root, ("links", target), ("links", world.vault.target(far)))
    world.link(("links", world.vault.target(root)), text=[target])
    destination = next(p for p in world.projects() if p.key == SASE)
    line = world.request()

    def gather() -> Any:
        return world.finder().find(
            line, project=destination, visibility="private", copies=True
        )

    monkeypatch.setattr(sase_api, "bead_project_keys", lambda bead: set())
    before = gather()
    checked = []

    def keys(bead: str) -> set[str]:
        checked.append(bead)
        return {SASE}

    monkeypatch.setattr(sase_api, "bead_project_keys", keys)
    monkeypatch.setattr(sase_api.RunReads, "approved_plan_refs", lambda *args: (PLAN,))
    after = gather()
    assert checked == ["sase-1"]
    assert PLAN in (render_linked_tasks(after).text or "")
    assert task_facts(after.tasks[1]) == "ready · bead:sase-1"
    assert before.copies == after.copies and len(after.copies) == 1
    copy = after.copies[0].data.decode()
    assert "bead:sase-1" in copy and "bead:sase-2" in copy and PLAN not in copy
    assert _draft_links(before) == _draft_links(after)
    original = prepare_bead_projection(line, linked=before)
    current = prepare_bead_projection(line, linked=after)
    assert original.digest() == current.digest()
    assert (
        original.worker.text == current.worker.text and PLAN not in current.worker.text
    )
