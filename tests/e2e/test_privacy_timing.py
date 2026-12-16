"""Privacy sentinels, worker-read contracts, and tag-to-link timing."""

from __future__ import annotations

import pytest

from bob_sase.draft import SNAPSHOT_REQ_CHARS, SNAPSHOT_REQ_LIMIT, VAULT_INSTRUCTIONS
from bob_sase.returns import FENCE_INFO
from e2e.harness import (
    BLOCK,
    LINK_RE,
    PROJECT_KEY,
    PROJECT_NAME,
    SENTINEL_MAIL,
    SENTINELS,
    SETTLE,
    CrashInjected,
    Suite,
)

pytestmark = pytest.mark.e2e


def test_sentinels_stay_in_the_vault(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    e2e.assert_sentinels_in_vault()
    e2e.tick()
    e2e.scan_outputs()
    e2e.advance(SETTLE)
    result = e2e.tick()
    assert result.counts.get("claimed", 0) == 1
    e2e.scan_outputs()
    req = e2e.request()
    e2e.assert_joined(req)
    shown = " ".join(e2e.gates.presentation(req.gate_request_id or ""))
    assert PROJECT_NAME in shown
    assert PROJECT_KEY not in shown
    e2e.crash_before_launch_ack()
    with pytest.raises(CrashInjected):
        e2e.answer_launch()
    held = e2e.tick()
    assert held.counts.get("unproven", 0) == 1
    assert e2e.notifier.posts
    e2e.scan_outputs()
    e2e.tick()
    assert len(e2e.notifier.posts) == 1


def test_worker_read_is_the_cleaned_snapshot(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    e2e.tick()
    e2e.advance(SETTLE)
    e2e.tick()
    draft = e2e.worker_draft()
    assert draft.title == "Water the ferns"
    assert SENTINEL_MAIL not in draft.description
    for sentinel in SENTINELS:
        assert sentinel not in draft.title
        assert sentinel not in draft.description
    quoted = [
        line[2:] for line in draft.description.splitlines() if line.startswith("- ")
    ]
    assert "Attach the signed copy today" in quoted
    assert len(quoted) <= SNAPSHOT_REQ_LIMIT
    assert all(len(req) <= SNAPSHOT_REQ_CHARS for req in quoted)
    rendered = e2e.render_worker_read(draft)
    e2e.scan_outputs(rendered)
    compact = " ".join(rendered.split())
    assert "Water the ferns" in compact
    assert "Attach the signed copy today" in compact
    assert " ".join(VAULT_INSTRUCTIONS.split()) in compact
    assert f"```{FENCE_INFO}" in rendered
    for key in ("outcome:", "summary:", "verify:", "evidence:", "no_evidence:"):
        assert key in rendered
    assert PROJECT_NAME in " ".join(
        e2e.gates.presentation(e2e.request().gate_request_id or "")
    )
    for sentinel in SENTINELS:
        assert sentinel not in rendered


def test_tag_to_link_within_two_minutes(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    first = e2e.tick()
    observed_at = e2e.clock.now
    assert first.counts.get("claimed", 0) == 0
    assert LINK_RE.search(e2e.read_note()) is None
    assert "#agent" in e2e.tagged_line()
    linked_at = None
    for _ in range(2):
        e2e.advance(SETTLE)
        e2e.tick()
        if LINK_RE.search(e2e.read_note()):
            linked_at = e2e.clock.now
            break
    assert linked_at is not None, e2e.read_note()
    elapsed = (linked_at - observed_at).total_seconds()
    assert elapsed <= 120
    req = e2e.request()
    assert req.gate_request_id
    assert e2e.launcher.submits == []
    e2e.assert_claimed_markdown(req)
    e2e.assert_joined(req)
    e2e.assert_control_untouched()
    assert f"^{BLOCK}" in e2e.tagged_line()
