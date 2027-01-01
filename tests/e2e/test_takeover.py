"""A new agent goes on with a run that ended, on a card that a real ``bob`` guards."""

from __future__ import annotations

import contextlib
import json
from dataclasses import replace

import pytest

from bob_sase.gateway import bob_supports_coderless_resume
from bob_sase.ledger import Ledger, LedgerState
from e2e.harness import SETTLE, CrashInjected, Suite
from fakes.fake_host_completion import FakeHostCompletion
from test_harvest import DONE_RETURN

pytestmark = pytest.mark.e2e

S = LedgerState
TASK = "- [ ] #task Water the ferns #agent ^water"


@pytest.fixture(autouse=True)
def _can_resume(e2e: Suite) -> None:
    if "--resume" not in (e2e.bob().agents_update_help() or ""):
        pytest.skip("this bob cannot resume a failed run")


def _state(e2e: Suite, bead_id: str) -> str:
    head = e2e.agent_note_text(bead_id).split("---\n")[1]
    pairs = (line.partition(": ") for line in head.splitlines())
    return {key: value.strip("\"'") for key, _, value in pairs}["state"]


def _tick(e2e: Suite) -> None:
    e2e.advance(60)
    assert e2e.tick().errors == ()


def _end(e2e: Suite, name: str, verdict: str) -> None:
    assert e2e.host_completion is not None
    seen = e2e.agents.by_name[name].agent
    assert seen is not None
    e2e.agents.seed(
        name, is_done=verdict == "settled", artifacts_dir=seen.artifacts_dir
    )
    e2e.host_completion.seed(
        name, verdict, recovery="none", ended_at=e2e.clock.now.timestamp()
    )


def _running(e2e: Suite) -> str:
    """The first agent works on the task."""
    e2e.host_completion = FakeHostCompletion()
    e2e.write_tasks(TASK)
    e2e.tick()
    e2e.advance(SETTLE)
    e2e.tick()
    bead_id = e2e.request().bead_id
    assert bead_id is not None
    e2e.answer_launch()
    e2e.start_worker(bead_id)
    e2e.host_completion.seed(bead_id, "running")
    _tick(e2e)
    assert _state(e2e, bead_id) == "running"
    return bead_id


def _failed(e2e: Suite) -> str:
    """The first agent's run fails."""
    bead_id = _running(e2e)
    _end(e2e, bead_id, "failed")
    _tick(e2e)
    assert _state(e2e, bead_id) == "failed"
    assert e2e.request().state is S.FAILED
    return bead_id


def _take_over(e2e: Suite, bead_id: str, name: str) -> None:
    """``name`` claims the bead and runs."""
    assert e2e.host_completion is not None
    arts = e2e.tmp / "runs" / name
    arts.mkdir(parents=True)
    meta = {"bead_id": bead_id, "started_at": e2e.clock.now.isoformat()}
    (arts / "agent_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    e2e.beads.set_status(bead_id, "in_progress", assignee=name)
    e2e.agents.seed(name, is_live=True, artifacts_dir=arts)
    e2e.host_completion.seed(name, "running")


def _alerts(e2e: Suite) -> int:
    keys = [str(post["key"]) for post in e2e.notifier.posts]
    return sum(key.startswith("launch_failed:") for key in keys)


def test_the_card_goes_from_failed_to_running_to_review(e2e: Suite) -> None:
    bead_id = _failed(e2e)
    _take_over(e2e, bead_id, "coder-2")
    _tick(e2e)
    assert _state(e2e, bead_id) == "running"
    assert e2e.request().state is S.LAUNCHED
    assert "resumed by coder-2" in e2e.agent_note_text(bead_id)
    _tick(e2e)
    assert _state(e2e, bead_id) == "running"

    recorded = replace(DONE_RETURN, recorded_by="coder-2", run="20261229110000")
    e2e.beads.close_done(bead_id, return_record=recorded)
    _tick(e2e)
    assert _state(e2e, bead_id) == "running"
    _end(e2e, "coder-2", "settled")
    _tick(e2e)
    assert _state(e2e, bead_id) == "review"
    assert DONE_RETURN.summary in e2e.agent_note_text(bead_id)
    assert _alerts(e2e) == 1


def test_a_replacement_that_fails_alerts_again(e2e: Suite) -> None:
    bead_id = _failed(e2e)
    for count, name in enumerate(("coder-2", "coder-3"), start=2):
        _take_over(e2e, bead_id, name)
        _tick(e2e)
        assert _state(e2e, bead_id) == "running"
        _end(e2e, name, "failed")
        _tick(e2e)
        _tick(e2e)
        assert _state(e2e, bead_id) == "failed"
        assert _alerts(e2e) == count


@pytest.mark.parametrize("log", [False, True])
def test_a_dropped_or_logged_card_stays_as_it_is(e2e: Suite, log: bool) -> None:
    bead_id = _failed(e2e)
    (path,) = [note for note in e2e.agent_notes() if note.stem == bead_id]
    start, head, rest = path.read_text().split("---\n", 2)
    if log:
        head += f"logged_at: {e2e.clock.now.isoformat()}\nlogged_state: failed\n"
    else:
        head = head.replace("state: failed\n", "state: dropped\n", 1)
    path.write_text(f"{start}---\n{head}---\n{rest}")
    _take_over(e2e, bead_id, "coder-2")
    for _ in range(2):
        _tick(e2e)
    assert _state(e2e, bead_id) == "dropped"
    assert "resumed by" not in e2e.agent_note_text(bead_id)
    assert e2e.request().state is not S.LAUNCHED


def test_a_tick_that_stops_after_the_card_is_finished_by_the_next(
    e2e: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    bead_id = _failed(e2e)
    _take_over(e2e, bead_id, "coder-2")
    with monkeypatch.context() as patch:

        def crash(*_args: object, **_kwargs: object) -> None:
            raise CrashInjected("after the card")

        patch.setattr(Ledger, "take_over", crash)
        e2e.advance(60)
        with contextlib.suppress(CrashInjected):
            e2e.tick()
    assert _state(e2e, bead_id) == "running"
    assert e2e.request().state is S.FAILED
    _tick(e2e)
    assert e2e.request().state is S.LAUNCHED
    assert e2e.agent_note_text(bead_id).count("resumed by coder-2") == 1


@pytest.mark.parametrize("seen", [True, False])
def test_a_coder_started_later_moves_a_declined_card_to_review(
    e2e: Suite, seen: bool
) -> None:
    if not bob_supports_coderless_resume(e2e.bob()):
        pytest.skip("this bob resumes failed runs only")
    bead_id = _running(e2e)
    assert e2e.host_completion is not None
    _end(e2e, bead_id, "unknown")
    e2e.host_completion.seed(bead_id, "unknown", outcome="plan_committed")
    _tick(e2e)
    assert _state(e2e, bead_id) == "declined"

    _take_over(e2e, bead_id, "coder-2")
    if seen:
        _tick(e2e)
        assert _state(e2e, bead_id) == "running"
        assert e2e.request().state is S.LAUNCHED
        assert "resumed by coder-2" in e2e.agent_note_text(bead_id)
    recorded = replace(DONE_RETURN, recorded_by="coder-2", run="coder-2")
    e2e.beads.close_done(bead_id, return_record=recorded)
    _end(e2e, "coder-2", "settled")
    _tick(e2e)
    assert _state(e2e, bead_id) == "review"
    assert e2e.request().state is S.REVIEW
    assert DONE_RETURN.summary in e2e.agent_note_text(bead_id)
    assert _alerts(e2e) == 0


def test_a_running_card_follows_the_agent_that_took_its_bead(e2e: Suite) -> None:
    bead_id = _running(e2e)
    _end(e2e, bead_id, "unknown")
    _take_over(e2e, bead_id, "coder-2")
    _tick(e2e)
    assert _state(e2e, bead_id) == "running"
    assert e2e.request().worker_agent == "coder-2"
    assert "resumed by" not in e2e.agent_note_text(bead_id)
