"""The owner settles a logged run, with a real ``bob`` that checks who may do that."""

from __future__ import annotations

import pytest

from bob_sase import sase_api
from bob_sase.cancel import FINISHED
from bob_sase.ledger import LedgerState, ledger_path
from bob_sase.logged_runs import LOG_REASON
from e2e.harness import OTHER_HOST, PROJECT_KEY, SETTLE, WRITER, Suite

pytestmark = pytest.mark.e2e

S = LedgerState
TASK = "- [ ] #task Water the ferns #agent ^water"


@pytest.fixture(autouse=True)
def _knows_logged_runs(e2e: Suite) -> None:
    if "--log-settled" not in (e2e.bob().agents_update_help() or ""):
        pytest.skip("this bob logs no runs")


def _fields(e2e: Suite, bead_id: str) -> dict[str, str]:
    """The frontmatter of the agent note, as text."""
    head = e2e.agent_note_text(bead_id).split("---\n")[1]
    pairs = (line.partition(": ") for line in head.splitlines())
    return {key: value.strip("\"'") for key, _, value in pairs}


def _returned(e2e: Suite) -> str:
    """A run that returned and waits for review."""
    e2e.set_machines(WRITER, OTHER_HOST)
    e2e.write_tasks(TASK)
    e2e.tick()
    e2e.advance(SETTLE)
    e2e.tick()
    bead_id = e2e.request().bead_id
    assert bead_id is not None
    e2e.answer_launch()
    e2e.start_worker(bead_id)
    e2e.advance(60)
    e2e.tick()
    e2e.start_worker(bead_id, done=True)
    e2e.advance(60)
    assert e2e.tick().errors == ()
    assert e2e.request().state is S.REVIEW
    return bead_id


def _log(e2e: Suite, bead_id: str) -> None:
    """Stamp the note as ``bob agents drop --log`` does, which refuses agents.

    The run also gets a return, which has to outlive the settling.
    """
    (path,) = [note for note in e2e.agent_notes() if note.stem == bead_id]
    start, head, rest = path.read_text().split("---\n", 2)
    stamps = f"logged_at: {e2e.clock.now.isoformat()}\nlogged_state: review\n"
    head = head.replace("outcome:\n", "outcome: done\n", 1)
    head = head.replace("summary:\n", "summary: Watered\n", 1)
    path.write_text(f"{start}---\n{head}{stamps}---\n{rest}")


@pytest.mark.parametrize("bead", ["open", "done"])
def test_a_logged_run_is_settled_once(e2e: Suite, bead: str) -> None:
    bead_id = _returned(e2e)
    if bead == "done":
        e2e.beads.close_done(bead_id)
    _log(e2e, bead_id)
    before = _fields(e2e, bead_id)
    e2e.advance(60)
    settled = e2e.tick()
    assert settled.errors == () and settled.counts["log_settled"] == 1
    note = _fields(e2e, bead_id)
    assert note["state"] == "dropped" and note["log_settled_at"]
    assert (note["outcome"], note["summary"]) == ("done", "Watered")
    changed = {"state", "state_since", "log_settled_at"}
    assert {key: note[key] for key in note.keys() - changed} == {
        key: before[key] for key in before.keys() - changed
    }
    request = e2e.request()
    assert request.state is S.DROPPED
    closed = e2e.beads.get(bead_id)
    if bead == "done":
        assert request.bead_settled == FINISHED and closed.resolution == "done"
    else:
        assert request.bead_settled == "closed" and closed.close_reason == LOG_REASON

    text = e2e.agent_note_text(bead_id)
    e2e.advance(60)
    assert "log_settled" not in e2e.tick().counts
    assert e2e.agent_note_text(bead_id) == text


def test_only_the_owner_settles_a_run_that_no_ledger_knows(
    e2e: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    bead_id = _returned(e2e)
    keys = frozenset({PROJECT_KEY})
    monkeypatch.setattr(sase_api, "bead_project_keys", lambda _bead: keys)
    _log(e2e, bead_id)
    text = e2e.agent_note_text(bead_id)
    ledger_path(e2e.env).unlink()

    e2e.set_host(OTHER_HOST)
    e2e.advance(60)
    assert e2e.tick().errors == ()
    assert e2e.agent_note_text(bead_id) == text
    assert e2e.cancels.cancels == []

    e2e.set_host(WRITER)
    e2e.advance(60)
    assert e2e.tick().errors == ()
    assert e2e.cancels.cancels == [(bead_id, LOG_REASON)]
    note = _fields(e2e, bead_id)
    assert note["state"] == "dropped" and note["log_settled_at"]
