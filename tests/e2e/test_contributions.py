"""A real ``bob`` shows what the other agents of a swarm did, next to the return."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from bob_sase import harvest
from bob_sase.gateway import bob_supports_contributions
from bob_sase.ledger import LedgerState
from bob_sase.sase_api import FollowerRecord
from e2e.harness import SETTLE, Suite

pytestmark = pytest.mark.e2e

TASK = "- [ ] #task Water the ferns #agent ^water"
START = "2026-12-24T12:00:00-05:00"


@pytest.fixture(autouse=True)
def _knows_contributions(e2e: Suite, monkeypatch: pytest.MonkeyPatch) -> None:
    if not bob_supports_contributions(e2e.bob()):
        pytest.skip("this bob shows no contributions")
    monkeypatch.setattr(harvest, "contributions_available", lambda: True)


def _agent(name: str, state: str = "done", **facts: Any) -> FollowerRecord:
    ended = "2026-12-24T12:06:00-05:00" if state != "working" else None
    return FollowerRecord(
        name, state, model="gpt", started_at=START, finished_at=ended, **facts
    )


def _shown(e2e: Suite, bead_id: str) -> dict[str, Any]:
    proc = e2e.bob()._run(("agents", "show", "--agent", bead_id, "-f", "json"))
    note: dict[str, Any] = json.loads(proc.stdout)["agent_note"]
    return note


def test_the_card_gets_them_with_the_return_and_once_more(e2e: Suite) -> None:
    e2e.write_tasks(TASK)
    e2e.tick()
    e2e.advance(SETTLE)
    e2e.tick()
    bead_id = e2e.request().bead_id
    assert bead_id is not None
    e2e.answer_launch()
    e2e.start_worker(bead_id)
    first = _agent(
        f"{bead_id}.cdx",
        summary="Order by date #task [[x",
        refs=("research:202612/demo__cdx.md", "stitch:abc1234"),
    )
    other = f"{bead_id}.gem"
    e2e.beads.team[bead_id] = (_agent(first.name), _agent(other, "working"))
    e2e.advance(60)
    e2e.tick()
    assert _shown(e2e, bead_id)["contributions"] == []

    e2e.start_worker(bead_id, done=True)
    e2e.advance(60)
    assert e2e.tick().errors == ()
    assert e2e.request().state is LedgerState.REVIEW
    note = _shown(e2e, bead_id)
    evidence = note["evidence"]
    assert note["agent_count"] == 3
    assert [entry["name"] for entry in note["contributions"]] == ["cdx"]

    e2e.beads.team[bead_id] = (first, _agent(other, "failed", tries=2))
    e2e.advance(60)
    assert e2e.tick().errors == ()
    note = _shown(e2e, bead_id)
    assert note["state"] == "review" and note["evidence"] == evidence
    cdx, gem = note["contributions"]
    assert [ref["text"] for ref in cdx["refs"]] == list(first.refs)
    # A sentence with a link into the vault stays out.
    assert cdx["summary"] is None and cdx["duration"] == "6m"
    assert (gem["outcome"], gem["tries"]) == ("failed", 2)
    text = e2e.agent_note_text(bead_id)
    assert re.search(r"^> \[!abstract\]- Contributions \(2\)$", text, re.MULTILINE)

    e2e.advance(60)
    assert e2e.tick().errors == ()
    # Apart from that, no tick writes the note again.
    assert e2e.agent_note_text(bead_id) == text
