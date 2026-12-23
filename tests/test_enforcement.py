"""The return contract: mapping, feature-detect, and inert reasons."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from bob_sase.config import parse_config
from bob_sase.enforcement import (
    REASON_FINALIZER,
    REASON_NO_ANSWER,
    REASON_NO_RETURN,
    REASON_REPORT_NOT_REGISTERED,
    REASON_RUN_FAILED,
    EnforcedMapping,
    EnforcementSupport,
    Epic4Support,
    ModeCapabilities,
    PlanSupport,
    ResearchSupport,
    detect_enforcement_support,
    detect_epic4_support,
    detect_mode_capabilities,
    detect_research_support,
    inert_reason,
    is_canonical_research_label,
    is_explicit_artifact_ref,
    is_research_planner,
    map_enforced_note,
    map_question_note,
    map_research_note,
    research_clan_from_lead,
    research_clan_name,
    research_clan_slug,
    research_lead_name,
    research_planner_name,
    research_stage_clan,
)
from bob_sase.health import _modes_checks
from bob_sase.sase_api import (
    BeadRecord,
    BeadReturnFacts,
    HostCompletionRecord,
    ResearchClanRecord,
    ResearchReportFacts,
)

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


@pytest.mark.parametrize("outcome", ["done", "partial"])
@pytest.mark.parametrize("evidence", [(), ("abc1234",)])
def test_an_answered_question_is_review_even_without_evidence(
    outcome: str, evidence: tuple[str, ...]
) -> None:
    returned = BeadReturnFacts(
        outcome=outcome, summary="s", evidence=evidence, no_evidence="in Bob"
    )
    bead = _bead(recorded=returned)
    mapped = map_enforced_note(HostCompletionRecord(verdict="settled"), bead)
    judged = map_question_note(mapped, bead, answered=True)
    assert judged == EnforcedMapping("review", None, write_return=True)


def test_a_done_question_without_an_answer_is_failed() -> None:
    settled = HostCompletionRecord(verdict="settled")
    done = BeadReturnFacts(outcome="done", summary="s", evidence=("abc1234",))
    bead = _bead(recorded=done)
    mapped = map_enforced_note(settled, bead)
    judged = map_question_note(mapped, bead, answered=False)
    assert judged == EnforcedMapping("failed", REASON_NO_ANSWER, write_return=True)
    # An agent that says it found no answer keeps its ordinary Review.
    partial = _bead(
        recorded=BeadReturnFacts(outcome="partial", summary="s", no_evidence="none")
    )
    thin = map_enforced_note(settled, partial)
    assert thin.state == "review_thin"
    assert map_question_note(thin, partial, answered=False) == thin


@pytest.mark.parametrize("answered", [True, False, None])
def test_only_a_known_answer_changes_a_finished_question(
    answered: bool | None,
) -> None:
    done = BeadReturnFacts(outcome="done", summary="s", no_evidence="none")
    bead = _bead(recorded=done)
    for mapped in (
        EnforcedMapping("running", None),
        EnforcedMapping("needs_you", "waiting"),
        EnforcedMapping("declined", "out of scope", write_return=True),
        EnforcedMapping("failed", REASON_NO_RETURN),
        EnforcedMapping(None, None, checking=True),
    ):
        assert map_question_note(mapped, bead, answered=answered) == mapped
    thin = EnforcedMapping("review_thin", "none", write_return=True)
    assert map_question_note(thin, bead, answered=None) == thin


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


# --------------------------------------------------------------------------- #
# Research clan mapping and canonical report verification
# --------------------------------------------------------------------------- #


def _research_report(
    *,
    artifact_id: str = "rep1",
    ref: str | None = None,
    label: str = "research:202612/topic/topic.md",
    agent_name: str = "research.bob_cli_1.final",
) -> ResearchReportFacts:
    return ResearchReportFacts(
        artifact_id=artifact_id,
        ref=ref or f"file:explicit:{artifact_id}",
        label=label,
        agent_name=agent_name,
    )


def test_research_naming_and_canonical_label_helpers() -> None:
    assert research_clan_slug("sase-1yx.8.1") == "sase-1yx_8_1"
    assert research_clan_name("sase-1yx.8.1") == "research.sase-1yx_8_1"
    assert research_lead_name("sase-1yx.8.1") == "research.sase-1yx_8_1.final"
    assert (
        research_clan_from_lead("research.custom_slug.final", "sase-1")
        == "research.custom_slug"
    )
    assert research_planner_name("sase-1yx.8.1") == "research.sase-1yx_8_1.plan"
    assert (
        research_clan_from_lead("research.custom_slug.plan", "sase-1")
        == "research.custom_slug"
    )
    assert is_research_planner("research.custom_slug.plan")
    assert not is_research_planner("research.custom_slug.final")
    assert not is_research_planner("sase-1")
    assert research_clan_from_lead("research.plan", "sase-1") == "research.sase-1"
    assert research_clan_from_lead("research.final", "sase-1") == "research.sase-1"
    assert research_clan_from_lead("other", "sase-1") == "research.sase-1"

    assert is_canonical_research_label("research:202612/topic/topic.md") is True
    assert is_canonical_research_label("research:202612/topic/topic__final.md") is False
    assert is_canonical_research_label("research:202612/topic/topic__cdx.md") is False
    assert is_canonical_research_label("research:202612/topic/other.md") is False
    assert (
        is_canonical_research_label("research:202612/topic_assets/topic_assets.md")
        is False
    )
    assert is_canonical_research_label("research:202612/_assets/a.md") is False
    assert is_canonical_research_label("research:2026/topic/topic.md") is False
    assert is_canonical_research_label(None) is False

    assert is_explicit_artifact_ref("file:explicit:abc123") is True
    assert is_explicit_artifact_ref("explicit:abc123") is False
    assert is_explicit_artifact_ref("file:explicit:") is False
    assert is_explicit_artifact_ref(None) is False


def test_detect_research_support_uses_injected_probes() -> None:
    partial = detect_research_support(
        has_lookup_clan=lambda: True, has_lookup_report=lambda: False
    )
    assert partial == ResearchSupport(lookup_clan=True, lookup_report=False)
    assert partial.ready is False
    ready = detect_research_support(
        has_lookup_clan=lambda: True, has_lookup_report=lambda: True
    )
    assert ready.ready is True
    # Live probe against installed source sase succeeds.
    assert detect_research_support().ready is True


def test_epic4_support_checks_all_opt_in_apis() -> None:
    complete = detect_epic4_support(
        has_delegated_parent_close=lambda: True,
        has_lookup_research_clan=lambda: True,
        has_lookup_research_report=lambda: True,
        has_research_swarm_macro=lambda: True,
    )
    assert complete == Epic4Support(True, True, True, True)
    assert complete.ready

    missing_macro = Epic4Support(True, True, True, False)
    checks = _modes_checks(
        parse_config(
            {"enforcement": {"enabled": True}, "modes": {"plan": True}},
            source="test",
        ),
        enforcement_support=EnforcementSupport(True, True),
        epic4_support=missing_macro,
    )
    plan = next(check for check in checks if check.id == "modes.plan")
    assert plan.status == "ok"
    research = next(check for check in checks if check.id == "modes.research")
    assert research.status == "ok"
    assert research.summary == "research mode is off"


def test_mode_capability_probe_only_reads_enabled_mode_dependencies(
    monkeypatch,
) -> None:
    import bob_sase.enforcement as enforcement

    calls: list[str] = []

    def enforcement_probe() -> EnforcementSupport:
        calls.append("enforcement")
        return EnforcementSupport(True, True)

    def plan_probe() -> PlanSupport:
        calls.append("plan")
        return PlanSupport(False)

    def unused_probe() -> object:
        raise AssertionError("disabled mode dependency was probed")

    monkeypatch.setattr(enforcement, "detect_enforcement_support", enforcement_probe)
    monkeypatch.setattr(enforcement, "detect_plan_support", plan_probe)
    monkeypatch.setattr(enforcement, "detect_research_support", unused_probe)
    monkeypatch.setattr(enforcement, "detect_research_swarm_macro", unused_probe)

    found = detect_mode_capabilities(plan_enabled=True, research_enabled=False)

    assert calls == ["enforcement", "plan"]
    assert found == ModeCapabilities(
        enforcement=EnforcementSupport(True, True), plan=PlanSupport(False)
    )


def test_disabled_modes_checks_do_not_probe_installed_sase(monkeypatch) -> None:
    import bob_sase.health as health

    def unexpected_probe() -> object:
        raise AssertionError("disabled mode dependency was probed")

    monkeypatch.setattr(health, "detect_enforcement_support", unexpected_probe)
    monkeypatch.setattr(health, "detect_plan_support", unexpected_probe)
    monkeypatch.setattr(health, "detect_research_support", unexpected_probe)
    monkeypatch.setattr(health, "detect_research_swarm_macro", unexpected_probe)

    checks = _modes_checks(parse_config({}, source="test"))

    assert [(check.id, check.status) for check in checks] == [("modes.research", "ok")]


def test_map_research_note_active_waiting_and_needs_you() -> None:
    assert map_research_note(None, _bead()).checking is True

    # Pending gate on a researcher -> Needs you.
    needs_researcher = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="unknown", waiting=True),
        researchers={
            "research.bob_cli_1.cdx": HostCompletionRecord(verdict="needs_you"),
            "research.bob_cli_1.cld": HostCompletionRecord(verdict="running"),
        },
    )
    mapped = map_research_note(needs_researcher, _bead(closed=False))
    assert mapped.state == "needs_you" and mapped.reason == "waiting"

    # Lead waiting while researchers run -> Running.
    running_clan = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="unknown", waiting=True),
        researchers={
            "research.bob_cli_1.cdx": HostCompletionRecord(verdict="running"),
            "research.bob_cli_1.cld": HostCompletionRecord(verdict="settled"),
        },
    )
    running = map_research_note(running_clan, _bead(closed=False))
    assert running.state == "running" and running.reason is None

    # Bare waiting lead with no running member -> Checking.
    bare_wait = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="unknown", waiting=True),
        researchers={
            "research.bob_cli_1.cdx": HostCompletionRecord(verdict="settled"),
        },
    )
    assert map_research_note(bare_wait, _bead(closed=False)).checking is True


def test_map_research_note_failures() -> None:
    # Publisher finalizer failed.
    fin_fail = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="finalizer_failed"),
    )
    res = map_research_note(fin_fail, _bead())
    assert res.state == "failed" and res.reason == REASON_FINALIZER

    # Publisher failed with outcome.
    pub_fail = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="failed", outcome="timeout"),
    )
    res2 = map_research_note(pub_fail, _bead())
    assert res2.state == "failed" and res2.reason == "timeout"

    # Awaited researcher failed while lead never started.
    peer_fail = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="unknown", waiting=True),
        researchers={
            "research.bob_cli_1.cdx": HostCompletionRecord(verdict="failed"),
            "research.bob_cli_1.cld": HostCompletionRecord(verdict="settled"),
        },
    )
    res3 = map_research_note(peer_fail, _bead(closed=False))
    assert res3.state == "failed" and res3.reason == REASON_RUN_FAILED

    # Linker path: lead failed before linker settled.
    lead_fail_linker = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="failed", outcome="killed"),
        linker_name="research.bob_cli_1.linker",
        linker=HostCompletionRecord(verdict="unknown", waiting=True),
    )
    res4 = map_research_note(
        lead_fail_linker, _bead(closed=False), linker_expected=True
    )
    assert res4.state == "failed" and res4.reason == "killed"


def test_map_research_note_default_path_requires_canonical_explicit_registration() -> (
    None
):
    report = _research_report(
        artifact_id="rep1", agent_name="research.bob_cli_1.final--2"
    )
    clan = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=report,
    )
    ret = BeadReturnFacts(
        outcome="done",
        summary="Consolidated report published",
        verify="Checked sources",
        evidence=("file:explicit:rep1", "research:202612/topic/topic.md"),
    )
    ok = map_research_note(clan, _bead(recorded=ret))
    assert ok.state == "review"
    assert ok.reason is None
    assert ok.write_return is True
    assert ok.report_artifact == "file:explicit:rep1"

    # Declined return maps to declined.
    dec = map_research_note(clan, _bead(recorded=DECLINED))
    assert dec.state == "declined" and dec.write_return is True

    # Open bead or missing return -> Failed · ended without a return.
    no_ret = map_research_note(clan, _bead(closed=True, recorded=None))
    assert no_ret.state == "failed" and no_ret.reason == REASON_NO_RETURN

    # Missing canonical registration (no_evidence) -> Failed · report not registered.
    no_reg = map_research_note(
        ResearchClanRecord(
            clan="research.bob_cli_1",
            lead_name="research.bob_cli_1.final",
            lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        ),
        _bead(recorded=THIN),
    )
    assert no_reg.state == "failed"
    assert no_reg.reason == REASON_REPORT_NOT_REGISTERED
    assert no_reg.report_artifact is None

    # Registered ref absent from return_record.evidence -> report not registered.
    uncited = map_research_note(clan, _bead(recorded=DONE))
    assert uncited.state == "failed"
    assert uncited.reason == REASON_REPORT_NOT_REGISTERED

    # Non-canonical draft label (__final.md) -> Failed · report not registered.
    draft_report = _research_report(
        artifact_id="draft1",
        label="research:202612/topic/topic__final.md",
        agent_name="research.bob_cli_1.final",
    )
    draft_clan = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=draft_report,
    )
    draft_ret = BeadReturnFacts(
        outcome="done",
        summary="Draft only",
        evidence=("file:explicit:draft1",),
    )
    bad_label = map_research_note(draft_clan, _bead(recorded=draft_ret))
    assert bad_label.state == "failed"
    assert bad_label.reason == REASON_REPORT_NOT_REGISTERED


def test_map_research_note_linker_path_requires_linker_owned_artifact() -> None:
    lead_report = _research_report(
        artifact_id="leadrep",
        label="research:202612/topic/topic.md",
        agent_name="research.bob_cli_1.final",
    )
    linker_report = _research_report(
        artifact_id="linkrep",
        label="research:202612/topic/topic.md",
        agent_name="research.bob_cli_1.linker",
    )
    clan = ResearchClanRecord(
        clan="research.bob_cli_1",
        lead_name="research.bob_cli_1.final",
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        linker_name="research.bob_cli_1.linker",
        linker=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=None,
    )
    # Trying to cite .final's artifact when linker is the publisher fails closed!
    wrong_owner_ret = BeadReturnFacts(
        outcome="done",
        summary="Cited lead",
        evidence=("file:explicit:leadrep", "research:202612/topic/topic.md"),
    )
    wrong = map_research_note(
        clan,
        _bead(recorded=wrong_owner_ret),
        reports=(lead_report,),
        linker_expected=True,
    )
    assert wrong.state == "failed"
    assert wrong.reason == REASON_REPORT_NOT_REGISTERED

    # Linker's own canonical explicit registration succeeds via reports fallback.
    right_ret = BeadReturnFacts(
        outcome="done",
        summary="Linker published",
        evidence=("file:explicit:linkrep", "research:202612/topic/topic.md"),
    )
    right = map_research_note(
        clan,
        _bead(recorded=right_ret),
        reports=(linker_report,),
        linker_expected=True,
    )
    assert right.state == "review"
    assert right.report_artifact == "file:explicit:linkrep"


def test_research_stage_keeps_only_the_lead_and_the_researchers() -> None:
    """A planning swarm's companions never speak for its research."""

    def verdict(name: str) -> HostCompletionRecord:
        return HostCompletionRecord(verdict=name)

    clan = ResearchClanRecord(
        clan="research.s1",
        lead_name="research.s1.final",
        lead=HostCompletionRecord(verdict="unknown", waiting=True),
        linker_name="research.s1.linker",
        linker=verdict("needs_you"),
        researchers={
            "research.s1.cdx": verdict("settled"),
            "research.s1.plan": verdict("needs_you"),
            "research.s1.image": verdict("failed"),
            "research.s1.audio": verdict("running"),
        },
        canonical_report=ResearchReportFacts(
            artifact_id="r1",
            ref="file:explicit:r1",
            label="research:202612/a/a.md",
            agent_name="research.s1.linker",
        ),
    )
    stage = research_stage_clan(clan)
    assert set(stage.researchers) == {"research.s1.cdx"}
    assert stage.lead is clan.lead
    assert stage.linker is None and stage.linker_name is None
    assert stage.canonical_report is None
    # Unfiltered, a companion decided the note; filtered, the lead is pending.
    assert map_research_note(clan, None).state == "needs_you"
    assert map_research_note(stage, None).checking
