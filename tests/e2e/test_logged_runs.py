"""The owner settles a logged run, with a real ``bob`` that checks who may do that."""

from __future__ import annotations

import pytest

from bob_sase import sase_api
from bob_sase.cancel import FINISHED
from bob_sase.harvest import dispatch_status
from bob_sase.ledger import LedgerState, ledger_path
from bob_sase.logged_runs import LOG_REASON
from e2e.harness import NOTE, OTHER_HOST, PROJECT_KEY, SETTLE, WRITER, Suite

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
    other_note = next(n for n in e2e.bob().list_agents().agents if n.stem == bead_id)
    if other_note.owned is not None:
        assert (other_note.owner, other_note.owned) == (WRITER, False)
    e2e.advance(60)
    assert e2e.tick().errors == ()
    assert e2e.agent_note_text(bead_id) == text
    assert e2e.cancels.cancels == []

    e2e.set_host(WRITER)
    owner_note = next(n for n in e2e.bob().list_agents().agents if n.stem == bead_id)
    if owner_note.owned is not None:
        assert (owner_note.owner, owner_note.owned) == (WRITER, True)
    e2e.advance(60)
    assert e2e.tick().errors == ()
    assert e2e.cancels.cancels == [(bead_id, LOG_REASON)]
    note = _fields(e2e, bead_id)
    assert note["state"] == "dropped" and note["log_settled_at"]


def _file(e2e: Suite, bead_id: str) -> None:
    """The rest of ``bob agents drop --log``: the link leaves the line for the log."""
    link = f"[[agents/{e2e.clock.now.year}/{bead_id}"
    lines = []
    for line in e2e.read_note().splitlines():
        if line.startswith("- [") and link in line:
            start, _, rest = line.partition(link)
            line = f"{start.rstrip()} {rest.partition(']]')[2].lstrip()}"
            lines += [
                line,
                "\t- 🤖 **AGENT LOG**",
                f"\t\t- *2026-12-28 14:25* — ✓ Done · {link}|{bead_id}]] · Watered",
            ]
        else:
            lines.append(line)
    e2e.replace_note("\n".join(lines) + "\n")


def _tag(e2e: Suite) -> None:
    (line,) = [line for line in e2e.task_lines() if "^water" in line]
    e2e.replace_note(e2e.read_note().replace(line, line.replace(" ^", " #agent ^")))


def test_the_next_run_waits_for_the_logged_one_and_quotes_it(e2e: Suite) -> None:
    first = _returned(e2e)
    e2e.beads.close_done(first)
    _log(e2e, first)
    _file(e2e, first)
    line = e2e.bob().request_for_task(f"{NOTE}#^water")
    if not line.logged_runs:
        pytest.skip("this bob names no logged runs")
    (run,) = line.logged_runs
    assert (run.stem, run.owner, run.is_settled) == (first, WRITER, False)

    # Its owner is off, so nobody settles the run, and the tag stays.
    path = next(note for note in e2e.agent_notes() if note.stem == first)
    owned = path.read_text()
    assert f"dispatch_host: {WRITER}" in owned
    path.write_text(owned.replace(f"host: {WRITER}", f"host: {OTHER_HOST}"))
    _tag(e2e)
    for _ in range(3):
        e2e.advance(SETTLE)
        assert e2e.tick().errors == ()
    assert len(e2e.requests()) == 1
    assert "#agent" in e2e.read_note() and "⚠️" not in e2e.read_note()
    status = dispatch_status(e2e.config(), env=e2e.env)
    assert status.stopping == ((first, OTHER_HOST),)

    # The owner is back. One tick settles the run and lets the tag go on.
    path.write_text(owned)
    e2e.advance(SETTLE)
    assert e2e.tick().counts["log_settled"] == 1
    e2e.advance(SETTLE)
    assert e2e.tick().errors == ()
    second = max(e2e.requests(), key=lambda row: row.generation)
    assert second.generation == 2 and second.bead_id not in (None, first)
    bead = e2e.beads.get(second.bead_id)
    assert bead.derives_from == first
    # A sase without section fields has the quote in the description.
    quote = bead.fields.get("previous_run", bead.description)
    assert f"Bead: {first}\nOutcome: done\nSummary: Watered" in quote
    note = e2e.read_note()
    assert f"|🤖 {second.bead_id}]]" in note and "#agent" not in note
    assert note.count("**AGENT LOG**") == 1
