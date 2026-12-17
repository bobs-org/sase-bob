"""The return contract: mapping, feature-detect, and inert reasons."""

from __future__ import annotations

from types import SimpleNamespace

from bob_sase.enforcement import (
    REASON_FINALIZER,
    REASON_NO_RETURN,
    REASON_RUN_FAILED,
    EnforcementSupport,
    detect_enforcement_support,
    inert_reason,
    map_enforced_note,
)
from bob_sase.sase_api import BeadRecord, BeadReturnFacts, HostCompletionRecord

DONE = BeadReturnFacts(
    outcome="done",
    summary="Pictures copy into img/",
    verify="Run bob gkeep pull",
    evidence=("abc1234",),
)
THIN = BeadReturnFacts(
    outcome="done",
    summary="Nothing to point at",
    verify="Look at the note",
    no_evidence="no commit; the vault already had the file",
)
DECLINED = BeadReturnFacts(
    outcome="declined",
    summary="out of scope for this request",
    no_evidence="out of scope",
)


def _bead(
    *,
    closed: bool = True,
    resolution: str | None = "done",
    recorded: BeadReturnFacts | None = None,
) -> BeadRecord:
    return BeadRecord(
        id="bob-cli-1",
        status="closed" if closed else "in_progress",
        task_type="bob",
        external_ref="bob:req:abc",
        resolution=resolution,
        return_record=recorded,
    )


def test_running_and_needs_you_ignore_the_bead() -> None:
    bead = _bead(recorded=DONE)
    running = map_enforced_note(HostCompletionRecord(verdict="running"), bead)
    assert running.state == "running" and running.reason is None
    waiting = map_enforced_note(HostCompletionRecord(verdict="needs_you"), bead)
    assert waiting.state == "needs_you" and waiting.reason == "waiting"


def test_settled_closed_done_with_evidence_is_review() -> None:
    mapped = map_enforced_note(
        HostCompletionRecord(verdict="settled"), _bead(recorded=DONE)
    )
    assert mapped.state == "review"
    assert mapped.reason is None
    assert mapped.write_return is True


def test_partial_with_evidence_is_still_review() -> None:
    partial = BeadReturnFacts(
        outcome="partial", summary="most of it", evidence=("abc1234",)
    )
    mapped = map_enforced_note(
        HostCompletionRecord(verdict="settled"), _bead(recorded=partial)
    )
    assert mapped.state == "review"
    assert mapped.write_return is True


def test_settled_closed_done_without_evidence_is_review_thin() -> None:
    mapped = map_enforced_note(
        HostCompletionRecord(verdict="settled"), _bead(recorded=THIN)
    )
    assert mapped.state == "review_thin"
    assert mapped.reason == "no commit; the vault already had the file"
    assert mapped.write_return is True


def test_thin_reason_is_inert_and_capped() -> None:
    long = BeadReturnFacts(
        outcome="done",
        no_evidence="See https://example.com/x and [[secret]] " + "x" * 80,
    )
    mapped = map_enforced_note(
        HostCompletionRecord(verdict="settled"), _bead(recorded=long)
    )
    assert mapped.state == "review_thin"
    assert mapped.reason is not None
    assert len(mapped.reason) <= 60
    assert "https://" not in mapped.reason
    assert "[[" not in mapped.reason


def test_declined_wins_over_a_closed_done_return() -> None:
    mapped = map_enforced_note(
        HostCompletionRecord(verdict="settled"), _bead(recorded=DECLINED)
    )
    assert mapped.state == "declined"
    assert mapped.reason == "out of scope for this request"
    assert mapped.write_return is True


def test_settled_without_a_return_or_close_is_failed() -> None:
    no_return = map_enforced_note(HostCompletionRecord(verdict="settled"), _bead())
    assert no_return.state == "failed" and no_return.reason == REASON_NO_RETURN
    open_bead = map_enforced_note(
        HostCompletionRecord(verdict="settled"),
        _bead(closed=False, recorded=DONE),
    )
    assert open_bead.state == "failed" and open_bead.reason == REASON_NO_RETURN
    missing = map_enforced_note(HostCompletionRecord(verdict="settled"), None)
    assert missing.state == "failed" and missing.reason == REASON_NO_RETURN


def test_finalizer_failed_and_failed_use_inert_reasons() -> None:
    finalizer = map_enforced_note(
        HostCompletionRecord(verdict="finalizer_failed"), _bead(recorded=DONE)
    )
    assert finalizer.state == "failed" and finalizer.reason == REASON_FINALIZER
    generic = map_enforced_note(HostCompletionRecord(verdict="failed"), None)
    assert generic.state == "failed" and generic.reason == REASON_RUN_FAILED
    named = map_enforced_note(
        HostCompletionRecord(verdict="failed", outcome="timeout"), None
    )
    assert named.state == "failed" and named.reason == "timeout"


def test_unknown_or_missing_lookup_is_checking() -> None:
    assert map_enforced_note(None, _bead(recorded=DONE)).checking
    assert map_enforced_note(
        HostCompletionRecord(verdict="unknown"), _bead(recorded=DONE)
    ).checking
    assert map_enforced_note(
        HostCompletionRecord(verdict=""), _bead(recorded=DONE)
    ).checking
    assert map_enforced_note(HostCompletionRecord(verdict="surprise"), None).checking


def test_detect_enforcement_support_uses_the_injected_probes() -> None:
    found = detect_enforcement_support(
        has_bead_return=lambda: True, has_host_completion=lambda: False
    )
    assert found == EnforcementSupport(bead_return=True, host_completion=False)
    assert found.ready is False
    ready = detect_enforcement_support(
        has_bead_return=lambda: True, has_host_completion=lambda: True
    )
    assert ready.ready is True


def test_inert_reason_strips_links_and_caps() -> None:
    assert inert_reason(None) is None
    assert inert_reason("  ") is None
    assert inert_reason("See [[note]] please") == "See please"
    assert inert_reason("x" * 80) == "x" * 59 + "…"


def test_host_completion_record_matches_the_sase_shape() -> None:
    sase = SimpleNamespace(
        verdict="settled",
        outcome="completed",
        finalizer_status="ok",
        commits=("abc",),
        artifacts=("done.json",),
        host="athena",
        model="opus",
        launched_at="2026-12-14T18:33:00+00:00",
        ended_at=1_766_000_000.0,
        latest_turn="sase-x",
    )
    record = HostCompletionRecord(
        verdict=sase.verdict,
        outcome=sase.outcome,
        finalizer_status=sase.finalizer_status,
        commits=sase.commits,
        artifacts=sase.artifacts,
        host=sase.host,
        model=sase.model,
        launched_at=sase.launched_at,
        ended_at=sase.ended_at,
        latest_turn=sase.latest_turn,
    )
    for field in (
        "verdict",
        "outcome",
        "finalizer_status",
        "commits",
        "artifacts",
        "host",
        "model",
        "launched_at",
        "ended_at",
        "latest_turn",
    ):
        assert getattr(record, field) == getattr(sase, field)
