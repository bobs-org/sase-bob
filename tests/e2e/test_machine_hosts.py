"""A machine that bob knows by a hostname in its ``hosts``, with a real ``bob``."""

from __future__ import annotations

import pytest

from bob_sase.ledger import LedgerState
from e2e.harness import (
    MAC,
    MAC_HOSTNAME,
    MAC_HOSTS,
    PROJECT_KEY,
    SETTLE,
    WRITER,
    Suite,
)

pytestmark = pytest.mark.e2e

S = LedgerState
TASK = """- [ ] #task Water the ferns #agent ^water
  ```sase @mac
  ```"""


def _fields(e2e: Suite, bead_id: str) -> dict[str, str]:
    """The frontmatter of the agent note, as text."""
    head = e2e.agent_note_text(bead_id).split("---\n")[1]
    pairs = (line.partition(": ") for line in head.splitlines())
    return {key: value.strip("\"'") for key, _, value in pairs}


def test_a_task_for_the_mac_runs_on_a_computer_with_another_hostname(
    e2e: Suite,
) -> None:
    e2e.set_machines(WRITER, MAC, hosts={MAC: MAC_HOSTS})
    e2e.write_tasks(TASK)
    for _ in range(2):
        seen = e2e.tick()
        assert seen.errors == ()
        assert seen.counts["foreign"] == 1
        e2e.advance(SETTLE)
    assert e2e.requests() == ()

    e2e.set_host(MAC_HOSTNAME)
    e2e.tick()
    e2e.advance(SETTLE)
    claimed = e2e.tick()
    assert claimed.errors == ()
    assert (claimed.counts["claimed"], claimed.counts["gated"]) == (1, 1)
    bead_id = e2e.request().bead_id
    assert bead_id is not None
    note = _fields(e2e, bead_id)
    assert (note["state"], note["dispatch_host"]) == ("needs_you", MAC)
    assert "host" not in note

    e2e.answer_launch()
    assert e2e.launcher.submits == [(PROJECT_KEY, bead_id)]
    e2e.start_worker(bead_id)
    e2e.advance(60)
    assert e2e.tick().errors == ()
    assert e2e.request().state is S.LAUNCHED
    note = _fields(e2e, bead_id)
    assert note["state"] == "running"
    assert (note["dispatch_host"], note["host"]) == (MAC, MAC_HOSTNAME)

    e2e.start_worker(bead_id, done=True)
    e2e.advance(60)
    assert e2e.tick().errors == ()
    assert e2e.request().state is S.REVIEW
    note = _fields(e2e, bead_id)
    assert note["state"] == "review"
    assert (note["dispatch_host"], note["host"]) == (MAC, MAC_HOSTNAME)
