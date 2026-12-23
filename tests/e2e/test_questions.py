"""A question task from dispatch to Review, against a real debug ``bob``."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from typing import Any

import pytest

from bob_sase.answer import AnswerReport, answer_bead
from bob_sase.bob_client import BobClient
from bob_sase.errors import BobCommandError
from bob_sase.ledger import LedgerState, Request
from bob_sase.sase_api import BeadReturnFacts
from e2e.harness import NOTE, SETTLE, Suite
from fakes.fake_host_completion import FakeHostCompletion

pytestmark = pytest.mark.e2e

S = LedgerState
CONFIG = """agent:
  name_env: [SASE_AGENT_NAME]
types:
  QUESTION: {}
questions:
  type: QUESTION
  album: question
"""
TASK = "- [ ] #task How do I pair the gateway? #agent [type:: QUESTION] ^pair"
ANSWER = "Run the pair command on athena."
DETAIL = "Pairing is per device."


class Returns:
    """``sase bead return`` on the suite's fake bead store."""

    def __init__(self, suite: Suite) -> None:
        self.suite = suite

    def record_return(
        self,
        bead_id: str,
        *,
        summary: str,
        verify: str,
        evidence: Sequence[str] = (),
        no_evidence: str = "",
        answer_digest: str | None = None,
    ) -> None:
        self.suite.beads.get(bead_id).return_record = BeadReturnFacts(
            outcome="done",
            summary=summary,
            verify=verify,
            evidence=tuple(evidence),
            no_evidence=no_evidence,
            answer_digest=answer_digest,
        )


@pytest.fixture
def world(e2e: Suite, bob_e2e_bin: Any) -> Suite:
    """A started question worker, or a skip when this bob has no questions."""
    probe = subprocess.run(
        [str(bob_e2e_bin), "questions", "--help"], capture_output=True, check=False
    )
    if probe.returncode != 0:
        pytest.skip("this debug bob predates `bob questions`")
    e2e.bob_config = CONFIG
    e2e.set_writer("athena")
    e2e.host_completion = FakeHostCompletion()
    e2e.write_tasks(TASK)
    e2e.tick()
    e2e.advance(SETTLE)
    e2e.tick()
    _start(e2e)
    return e2e


def _start(e2e: Suite) -> Request:
    e2e.answer_launch()
    request = _current(e2e)
    assert request.bead_id is not None
    e2e.start_worker(request.bead_id)
    assert e2e.host_completion is not None
    e2e.host_completion.seed(request.bead_id, "running")
    e2e.tick()
    assert _current(e2e).state is S.LAUNCHED
    return request


def _current(e2e: Suite) -> Request:
    return max(e2e.requests(), key=lambda request: request.generation)


def _bead(e2e: Suite) -> str:
    bead_id = _current(e2e).bead_id
    assert bead_id is not None
    return bead_id


def _answer(
    e2e: Suite, text: str, *notes: str, agent: str = "k3", **kw: Any
) -> AnswerReport:
    """What the worker's own ``sase bob answer`` does."""
    bob = BobClient(str(e2e.bob_bin), env={**e2e.env, "SASE_AGENT_NAME": agent})
    return answer_bead(_bead(e2e), text, bob=bob, sase=Returns(e2e), notes=notes, **kw)


def _finish(e2e: Suite, *, refused: bool = False) -> dict[str, Any]:
    """Close the bead ``done``, harvest it, and read its agent note.

    With ``refused``, sase requires an answer and keeps the bead open.
    """
    bead_id = _bead(e2e)
    recorded = e2e.beads.get(bead_id).return_record
    if refused:
        assert recorded is not None and recorded.answer_digest is None
        e2e.beads.hold_for_answer(bead_id, return_record=recorded)
    else:
        e2e.beads.close_done(bead_id, return_record=recorded)
    assert e2e.host_completion is not None
    e2e.host_completion.seed(bead_id, "settled")
    e2e.advance(60)
    e2e.tick()
    note = e2e.bob().show_agent(bead_id)
    return dict(note.raw)


def test_an_answered_question_reaches_review_and_a_redo_replaces_it(
    world: Suite,
) -> None:
    first = _bead(world)
    assert world.beads.get(first).fields["question"] == "true"
    assert "sase bob answer <this-bead-id>" in world.beads.get(first).description

    report = _answer(world, ANSWER, DETAIL)
    assert report.result.action == "answered"
    digest = report.result.question.digest
    assert digest is not None
    recorded = world.beads.get(first).return_record
    assert recorded is not None and recorded.answer_digest == digest
    before = world.note_bytes()
    assert _answer(world, ANSWER, DETAIL).result.action == "unchanged"
    assert world.note_bytes() == before
    assert "🤖 athena.k3* — Run the pair command on athena." in world.read_note()

    note = _finish(world)
    assert (note["state"], note["reason"]) == ("review", None)
    assert note["summary"] == "Answered in Bob"

    redo = subprocess.run(
        [str(world.bob_bin), *("agents", "redo", "-a", first, "-F", "-")],
        input="Name the port too.",
        capture_output=True,
        text=True,
        env=world.env,
        check=False,
    )
    assert redo.returncode == 0, redo.stderr
    world.advance(60)
    world.tick()
    assert _bead(world) != first
    world.tick()
    _start(world)
    second = world.beads.get(_bead(world))
    assert second.fields["question"] == "true"

    # The earlier answer stays until the new worker passes its digest.
    with pytest.raises(BobCommandError) as refused:
        _answer(world, "Pair on port 7.", agent="k4")
    assert refused.value.error_code == "answer_exists"
    assert second.return_record is None
    replaced = _answer(world, "Pair on port 7.", agent="k4", replace=digest[:19])
    assert replaced.result.action == "replaced"
    assert ANSWER not in world.read_note() and DETAIL not in world.read_note()
    assert _finish(world)["state"] == "review"

    for bead in world.beads.all():
        stored = json.dumps([bead.title, bead.description, bead.fields])
        assert not any(text in stored for text in (ANSWER, DETAIL, "port 7", digest))


@pytest.mark.parametrize("refused", [False, True])
def test_a_question_closed_without_an_answer_fails_then_recovers(
    world: Suite, refused: bool
) -> None:
    Returns(world).record_return(
        _bead(world), summary="Answered it", verify="Look", evidence=("abc1234",)
    )
    note = _finish(world, refused=refused)
    assert (note["state"], note["reason"]) == ("failed", "no answer")
    assert _current(world).state is S.FAILED

    # Bryan answers it, so there is nothing left to redo.
    bob = BobClient(str(world.bob_bin), env=world.env)
    bob.answer_question(task=f"{NOTE}#^pair", text=ANSWER)
    world.advance(60)
    world.tick()
    assert _current(world).state is S.REVIEW


def test_a_question_that_moved_is_still_answered(world: Suite) -> None:
    text = world.read_note()
    start = text.index("- [/] #task How do I pair")
    block = text[start:]
    world.replace_note(text[:start])
    other = world.vault / "areas" / "other.md"
    other.write_text(f'---\ntype: "[[project]]"\n---\n\n## Tasks\n\n{block}')
    note = world.vault / "agents"
    (path,) = [p for p in note.rglob("*.md") if p.stem == _bead(world)]
    path.write_text(path.read_text().replace("garden-lab#^pair", "other#^pair"))

    assert _answer(world, ANSWER).result.locator == "areas/other.md#^pair"
    assert ANSWER in other.read_text()
    assert _finish(world)["state"] == "review"
