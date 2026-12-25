"""A quiet agent leaves the vault alone between heartbeats, with a real ``bob``."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from bob_sase.ledger import LedgerState
from e2e.harness import SETTLE, Suite

pytestmark = pytest.mark.e2e

S = LedgerState


def _files(e2e: Suite) -> dict[str, bytes]:
    """Every file that a vault commit could hold."""
    return {
        str(path.relative_to(e2e.vault)): path.read_bytes()
        for path in e2e.vault.rglob("*.md")
    }


def _observed_at(e2e: Suite, bead_id: str) -> datetime:
    (line,) = [
        line
        for line in e2e.agent_note_text(bead_id).splitlines()
        if line.startswith("observed_at:")
    ]
    return datetime.fromisoformat(line.partition(":")[2].strip().strip("\"'"))


def test_a_quiet_agent_changes_the_vault_every_ten_minutes(e2e: Suite) -> None:
    e2e.write_tasks("- [ ] #task Water the ferns #agent ^water")
    e2e.tick()
    e2e.advance(SETTLE)
    e2e.tick()
    e2e.answer_launch()
    bead_id = e2e.request().bead_id
    assert bead_id is not None
    e2e.start_worker(bead_id)
    e2e.advance(60)
    e2e.tick()
    assert e2e.request().state is S.LAUNCHED
    assert _observed_at(e2e, bead_id) == e2e.clock.now

    before, changed = _files(e2e), {}
    for minute in range(1, 26):
        e2e.advance(60)
        assert e2e.tick().errors == ()
        after = _files(e2e)
        if after != before:
            changed[minute] = [name for name in after if after[name] != before[name]]
            assert _observed_at(e2e, bead_id) == e2e.clock.now
        before = after
        assert e2e.clock.now - _observed_at(e2e, bead_id) < timedelta(minutes=25)
    assert sorted(changed) == [10, 20]
    assert all(len(names) == 1 and bead_id in names[0] for names in changed.values())
