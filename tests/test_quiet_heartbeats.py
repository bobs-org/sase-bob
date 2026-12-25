"""Harvest writes ``observed_at`` with news, or when the last one is old enough.

Every write to an agent note is a vault commit, and the ticks run once a minute.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from bob_sase.ledger import LedgerState as S
from bob_sase.ledger import Request
from test_harvest import Harness, _enforced, _meta
from test_harvest import _host as _host
from test_harvest import h as h

#: How old a note may be before Obsidian shows its agent as Checking.
CHECKING_AFTER = timedelta(minutes=25)


def _running(h: Harness, run: Path, **meta: str) -> Request:
    """A launched request whose live agent the first tick has already reported."""
    request = h.to_launching(h.claim("Water")[0], acked=True)
    h.agents.seed(request.bead_id, is_live=True, artifacts_dir=_meta(run, **meta))
    h.harvest()
    assert h.vault.note(request.bead_id) == ("running", "")
    return h._req(request.request_id)


def _seen(h: Harness, request: Request) -> datetime:
    return datetime.fromisoformat(h.vault.facts(request.bead_id)["observed_at"])


def _tick(h: Harness, seconds: float = 60) -> int:
    """One tick later: how many times harvest wrote to the vault."""
    before = len(h.vault.writes())
    h.clock.advance(seconds=seconds)
    h.harvest()
    return len(h.vault.writes()) - before


def test_a_quiet_agent_is_written_every_ten_minutes(h: Harness, tmp_path: Path) -> None:
    request = _running(h, tmp_path / "run")
    start = _seen(h, request)
    writes = []
    for minute in range(1, 61):
        if _tick(h):
            writes.append(minute)
            assert _seen(h, request) == h.clock.now
        assert h.clock.now - _seen(h, request) < CHECKING_AFTER
        # The ledger saw the agent on this tick, whatever the note says.
        assert h._req(request.request_id).updated_at == h.clock.now
    assert writes == [10, 20, 30, 40, 50, 60]
    assert _seen(h, request) - start == timedelta(hours=1)


def test_zero_writes_on_every_tick(h: Harness, tmp_path: Path) -> None:
    request = _running(h, tmp_path / "run")
    h.block["dispatch"]["heartbeat_seconds"] = 0
    assert [_tick(h) for _ in range(5)] == [1] * 5
    assert _seen(h, request) == h.clock.now


def test_news_is_written_at_once_with_the_sighting(h: Harness, tmp_path: Path) -> None:
    run = tmp_path / "run"
    request = _running(h, run)
    assert _tick(h) == 0

    _meta(run, model="sonnet")
    assert _tick(h) == 1
    assert h.vault.facts(request.bead_id)["model"] == "sonnet"
    assert _seen(h, request) == h.clock.now
    # That sighting starts the ten minutes again.
    assert [_tick(h) for _ in range(10)] == [0] * 9 + [1]


def test_a_new_state_is_written_at_once_with_the_sighting(h: Harness) -> None:
    request = _enforced(h)
    h.host_completion.seed(request.bead_id, "running", host="athena")
    h.harvest()
    assert _tick(h) == 0

    h.host_completion.seed(request.bead_id, "needs_you")
    assert _tick(h) == 1
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert _seen(h, request) == h.clock.now
    # A question that waits for Bryan is no more news than a running agent.
    assert [_tick(h) for _ in range(10)] == [0] * 9 + [1]

    h.host_completion.seed(request.bead_id, "running", host="athena")
    assert _tick(h) == 1
    assert h.vault.note(request.bead_id) == ("running", "")


def test_a_lost_agent_is_noticed_on_the_next_tick(h: Harness, tmp_path: Path) -> None:
    request = _running(h, tmp_path / "run")
    assert _tick(h) == 0
    h.agents.seed(request.bead_id, live_count=0, is_live=False, is_done=False)
    h.beads.get(request.bead_id).status = "open"
    h.host_completion.miss(request.bead_id)
    _tick(h)
    lost = h._req(request.request_id)
    assert lost.state is not S.LAUNCHED
    assert h.vault.note(request.bead_id)[0] == lost.state.value


def test_a_sighting_that_was_not_written_is_tried_again(
    h: Harness, tmp_path: Path
) -> None:
    request = _running(h, tmp_path / "run")
    seen = _seen(h, request)
    h.vault.fail_next["update"] = "transient"
    _tick(h, 600)
    assert _seen(h, request) == seen
    assert _tick(h) == 1
    assert _seen(h, request) == h.clock.now


@pytest.mark.parametrize("facts_known", [False, True])
def test_a_note_without_a_recorded_sighting_gets_one(
    h: Harness, tmp_path: Path, facts_known: bool
) -> None:
    """As after the upgrade to v17, which starts with nothing on record."""
    request = _running(h, tmp_path / "run")
    h.ledger.annotate(
        request.request_id,
        expect=S.LAUNCHED,
        note_observed_at=None,
        note_facts=request.note_facts if facts_known else None,
    )
    assert [_tick(h) for _ in range(3)] == [1, 0, 0]


def test_a_clock_set_back_does_not_silence_an_agent(h: Harness, tmp_path: Path) -> None:
    request = _running(h, tmp_path / "run")
    assert _tick(h, -7200) == 1
    assert _seen(h, request) == h.clock.now


@pytest.mark.parametrize("late", [599, 600, 601])
def test_the_interval_is_a_floor(h: Harness, tmp_path: Path, late: int) -> None:
    _running(h, tmp_path / "run")
    assert _tick(h, late) == (late >= 600)
