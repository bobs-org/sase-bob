"""The hook that sase calls for a run of a standing task that Bryan reviews."""

from __future__ import annotations

from dataclasses import replace

import pytest

from bob_sase.sase_api import BeadRecord, SaseBlockAnalyzerImpl, WorksOn
from bob_sase.standing_review import StandingReview
from fakes.fake_bob import FakeBob, fixture_json, v3_envelope
from tests.test_add import (
    BEAD,
    BLOCK,
    LIST,
    LOCATOR,
    WRITE,
    _prepare,
    _request,
    _store,
    bob,  # noqa: F401 (registers the fixture)
)
from tests.test_for_bead import MODES

TITLE = "Repair the daily release"
EVIDENCE = "job #test failed 3 times\n%o:agent\n```\nlog\n```"
STANDING = replace(BEAD, task_type="standing", title="The release keeps landing")
CALL = f"#for({BEAD.id}, keep=true)"


@pytest.fixture(autouse=True)
def standing(bob: FakeBob, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _store(monkeypatch, STANDING)
    _prepare(bob, title=TITLE, agent=True)


def _ask(recipe: str = "Repair the cause.", evidence: str = EVIDENCE) -> object:
    return StandingReview().standing_review_run(BEAD.id, TITLE, evidence, recipe)


def test_the_task_starts_an_agent_and_keeps_the_bead(bob: FakeBob) -> None:  # noqa: F811
    assert _ask() == {"task": LOCATOR, "created": True}
    draft = bob.calls()[-1]["draft"]
    block = (
        f"{CALL}\nRepair the cause.\n\nWhat the check found:\n\n"
        f"````text\n{EVIDENCE}\n````"
    )
    assert draft == f"{TITLE} @lab^{BLOCK} %o:agent\n`````sase\n{block}\n`````"
    # The evidence is data: none of it is a macro or a directive.
    facts = SaseBlockAnalyzerImpl().analyze(
        block, include_macros=False, project_targets=[]
    )
    assert [macro.name for macro in facts.macros] == ["for"]
    assert facts.directives == () and not facts.has_errors


def test_a_check_without_evidence_adds_no_empty_block(bob: FakeBob) -> None:  # noqa: F811
    _ask(evidence=" ")
    assert bob.calls()[-1]["draft"].endswith(f"{CALL}\nRepair the cause.\n```")


def test_the_variant_without_a_tag_waits_for_bryan(
    bob: FakeBob,  # noqa: F811
    use_config,
) -> None:
    use_config({**MODES, "standing_tasks": {"agent": False}})
    _prepare(bob, title=TITLE)
    assert _ask() == {"task": LOCATOR, "created": True}
    assert "%o:agent\n`````sase" not in bob.calls()[-1]["draft"]


@pytest.mark.parametrize("mode", [None, "agent"])
def test_a_draft_or_a_task_in_review_is_found_again(
    bob: FakeBob,  # noqa: F811
    mode: str | None,
) -> None:
    row = _request(CALL, mode)
    row["agent_links"] = ["agents/2026/sase-26a.md"]
    bob.respond(LIST, json_data=v3_envelope({"requests": [row]}))
    assert _ask() == {"task": LOCATOR, "created": False}
    assert WRITE not in bob.argvs()


def test_a_running_task_is_found_again(
    bob: FakeBob,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = BeadRecord(
        "sase-26a", "in_progress", "bob", "", works_on=WorksOn(BEAD.id, "never")
    )
    _store(monkeypatch, STANDING, run)
    shown = fixture_json("agents_show.json")
    shown["agent_note"].update(bead=run.id, task="[[moved#^task]]")
    bob.respond(["agents", "show"], json_data=shown)
    assert _ask() == {"task": "[[moved#^task]]", "created": False}


def test_a_refusal_reaches_the_job(
    bob: FakeBob,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review = pytest.importorskip("sase.standing_review")
    paused = replace(STANDING, fields={"paused_at": "2026-12-28T12:00:00Z"})
    _store(monkeypatch, paused)
    # The installed entry point, as the scheduler finds it.
    plugins = review.review_plugins()
    with pytest.raises(review.StandingReviewError, match="sase-lk is paused"):
        review.request_review(
            plugins,
            standing_id=BEAD.id,
            title=TITLE,
            evidence="",
            recipe="Repair the cause.",
        )
    assert WRITE not in bob.argvs()
