"""Privacy sentinels, worker-read contracts, and tag-to-link timing."""

from __future__ import annotations

import pytest

from bob_sase.draft import (
    VAULT_INSTRUCTIONS,
    bead_redo_description,
)
from bob_sase.mirror import MirrorRender
from bob_sase.returns import FENCE_INFO
from bob_sase.sase_api import BeadReturnFacts
from e2e.harness import (
    BLOCK,
    LINK_RE,
    PROJECT_KEY,
    PROJECT_NAME,
    SENTINEL_ANCESTOR,
    SENTINEL_EMBEDDED,
    SENTINEL_IMAGE,
    SENTINEL_MAIL,
    SENTINEL_NOTE,
    SENTINELS,
    SETTLE,
    TASK_HEADER,
    VETTED_URL,
    CrashInjected,
    Suite,
)
from e2e.privacy import (
    FEEDBACK_MARKER,
    PRIVACY_FEEDBACK,
    SNAPSHOT_MARKER,
    MarkerHit,
    format_hits,
    inject_marker,
    scan_text,
    split_description,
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
    assert draft.title == "Water the ferns secret"
    assert TASK_HEADER in draft.description.splitlines()
    assert f"<{VETTED_URL}>" in draft.description
    assert SENTINEL_MAIL not in draft.description
    assert SENTINEL_NOTE in draft.description
    assert "Notes:" in draft.description
    for sentinel in SENTINELS:
        assert sentinel not in draft.title
        if sentinel not in {SENTINEL_NOTE, SENTINEL_ANCESTOR, SENTINEL_EMBEDDED}:
            assert sentinel not in draft.description
    assert "Requirements:" in draft.description
    assert "Retired requirements:\n1. [met] Check pot sizes" in draft.description
    assert "Inspect seedlings" in draft.description
    assert (
        f"[ ] Attach the signed copy [private link] {SNAPSHOT_MARKER} today"
        in draft.description
    )
    assert len(draft.attachments) == 1
    assert draft.initial_note is not None
    assert "@attachment:image-1.png" in draft.initial_note
    assert SENTINEL_IMAGE not in draft.initial_note
    assert draft.attachments[0]["visibility"] == "private"
    assert e2e.image_uploader.verify(draft.attachments[0])
    rendered = e2e.render_worker_read(draft)
    e2e.scan_outputs(rendered)
    compact = " ".join(rendered.split())
    assert "Water the ferns secret" in compact
    assert f"Attach the signed copy [private link] {SNAPSHOT_MARKER} today" in compact
    assert "image-1.png" in rendered
    assert " ".join(VAULT_INSTRUCTIONS.split()) in compact
    assert f"```{FENCE_INFO}" in rendered
    for key in ("outcome:", "summary:", "verify:", "evidence:", "no_evidence:"):
        assert key in rendered
    assert PROJECT_NAME in " ".join(
        e2e.gates.presentation(e2e.request().gate_request_id or "")
    )
    for sentinel in SENTINELS:
        if sentinel in {SENTINEL_NOTE, SENTINEL_ANCESTOR, SENTINEL_EMBEDDED}:
            assert sentinel in rendered
            continue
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


def test_scanner_negative_control_names_surface_and_marker(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    e2e.assert_sentinels_in_vault()
    e2e.tick()
    e2e.scan_outputs()
    hits = scan_text("negative.control", inject_marker("captured-ok", SENTINEL_NOTE))
    assert format_hits(hits) == [str(MarkerHit("negative.control", SENTINEL_NOTE))]


def test_snapshot_and_redo_feedback_stay_in_their_sections(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    e2e.tick()
    e2e.advance(SETTLE)
    e2e.tick()
    draft = e2e.worker_draft()
    assert SNAPSHOT_MARKER in draft.description
    for sentinel in SENTINELS:
        if sentinel in {SENTINEL_NOTE, SENTINEL_ANCESTOR, SENTINEL_EMBEDDED}:
            assert sentinel in draft.description
            continue
        assert sentinel not in draft.description
    redo = bead_redo_description(
        MirrorRender(
            f"{draft.title}\n\nRequirements:\n1. [ ] Attach the signed copy "
            f"{SNAPSHOT_MARKER} today"
        ),
        PRIVACY_FEEDBACK,
    )
    head, tail = split_description(redo)
    assert SNAPSHOT_MARKER in head
    assert tail is not None and FEEDBACK_MARKER in tail
    assert FEEDBACK_MARKER not in head
    e2e.scan_outputs(redo)
    leak_hits = scan_text(
        "bead.payload.description", draft.description + PRIVACY_FEEDBACK
    )
    assert any(hit.marker == FEEDBACK_MARKER for hit in leak_hits)
    req = e2e.request()
    assert req.bead_id
    e2e.beads.close_done(
        req.bead_id,
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Watered",
            verify="look",
            evidence=("abcdef1",),
        ),
    )
    e2e.scan_outputs()
    shown = " ".join(e2e.gates.presentation(req.gate_request_id or ""))
    assert PROJECT_NAME in shown
    assert PROJECT_KEY not in shown
    assert SNAPSHOT_MARKER not in shown
    assert FEEDBACK_MARKER not in shown


def test_private_ancestor_suppresses_task_header(e2e: Suite) -> None:
    e2e.private_sources = [SENTINEL_ANCESTOR]
    assert e2e.observe_and_settle().counts["claimed"] == 1
    draft = e2e.worker_draft()
    assert "Task:" not in draft.description
    assert SENTINEL_ANCESTOR not in draft.description
    e2e.scan_outputs()


def test_unvetted_url_is_withheld(e2e: Suite) -> None:
    e2e.write_note(tagged=True)
    e2e.replace_note(e2e.read_note().replace(VETTED_URL, VETTED_URL + "?token=private"))
    e2e.tick()
    e2e.advance(SETTLE)
    assert e2e.tick().counts["claimed"] == 1
    draft = e2e.worker_draft()
    assert f"{SENTINEL_NOTE} see [link withheld]" in draft.description
    assert SENTINEL_EMBEDDED not in draft.description
    assert "token=private" not in draft.description
    e2e.scan_outputs()


def test_surgical_exceptions_are_exact(e2e: Suite) -> None:
    e2e.observe_and_settle()
    draft = e2e.worker_draft()
    assert not scan_text("bead.payload.description", draft.description)
    assert scan_text("gate.description", draft.description)
    for value in (SENTINEL_ANCESTOR, f"<{VETTED_URL}>"):
        assert scan_text("gate.body", value)
        assert scan_text("bead.payload.title", value)
        assert scan_text("bead.payload.description", draft.description + value)
        assert scan_text(
            "bead.payload.description",
            draft.description + "Requested changes\n" + value,
        )
    for extra in (SENTINEL_ANCESTOR, f"<{VETTED_URL}?token=private>"):
        leak = draft.description.replace("Notes:", "Notes: " + extra)
        assert scan_text("bead.payload.description", leak)


def test_video_only_note_drafts_with_video_attachment(e2e: Suite) -> None:
    (e2e.vault / "vid").mkdir(exist_ok=True)
    (e2e.vault / "vid/private.mp4").write_bytes(b"synthetic video")
    e2e.write_tasks(
        "- [ ] #task Fix main deck flicker! #agent ^flicker",
        "  - ![[vid/private.mp4|400]]",
    )
    e2e.tick()
    e2e.advance(SETTLE)
    result = e2e.tick()
    assert result.counts["claimed"] == 1
    draft = e2e.worker_draft()
    assert "Notes:\n- video-1.mp4" in draft.description
    assert "\n- ·" not in draft.description
    assert "private.mp4" not in draft.description
    assert draft.initial_note and "@attachment:video-1.mp4" in draft.initial_note
    assert [item["name"] for item in draft.attachments] == ["video-1.mp4"]
    assert e2e.image_uploader.uploads == 1
    assert e2e.image_uploader.verify(draft.attachments[0])
    assert "private.mp4" not in str(e2e.dump_ledger())
