"""Harvest: truthful notes every tick, trips, notifications, pause/resume."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.draft import run_claim, run_draft
from bob_sase.enforcement import (
    REASON_FINALIZER,
    REASON_NO_ANSWER,
    REASON_NO_RETURN,
    REASON_REPORT_NOT_REGISTERED,
    EnforcementSupport,
    PlanSupport,
    ResearchSupport,
)
from bob_sase.errors import BobCommandError
from bob_sase.gateway import GatewaySupport
from bob_sase.harvest import (
    LAST_TICK_KEY,
    LOCK_BACK_SECONDS,
    PAUSED,
    TRIP_DUPLICATE,
    TRIP_FALSE_REVIEW,
    TRIP_PRIVACY,
    TRIP_SETTLEMENT,
    TURN_KEY,
    UNPROVEN,
    WAITING_REASON,
    Harvest,
    _artifact_count,
    _completion_facts,
    _rfc3339,
    _verified_skill_linker_report,
    _worker_agent_for,
    agent_matches_generation,
    dispatch_status,
    load_last_tick,
    pause_dispatch,
    resume_dispatch,
    run_harvest,
)
from bob_sase.intake import NotWriterError, run_intake
from bob_sase.late_links import Deadline
from bob_sase.launch_gate import GateMember, gate_spec
from bob_sase.ledger import (
    IllegalTransitionError,
    Ledger,
    LedgerBusyError,
    LedgerError,
    LedgerState,
    Request,
    ledger_path,
    open_ledger,
)
from bob_sase.sase_api import (
    BeadReturnFacts,
    FakeAdmission,
    FakeResearchClan,
    FakeTaskSwarms,
    HostCompletionRecord,
    NamedAgentRecord,
    ResearchReportFacts,
    RunReads,
    SaseApiError,
)
from bob_sase.sase_client import SaseProject
from bob_sase.task_types import PROSE_FIELDS
from bob_sase.tick import run_tick
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads, StoredBead
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_host_completion import FakeHostCompletion
from fakes.fake_vault import (
    UNANSWERED,
    FakeVault,
    Task,
    answered,
    present_block,
    tagged,
)
from fakes.sase_data import PROJECTS, write_done

S = LedgerState
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")
PUBLIC = StoreVisibility("o/r", "public", "gh")
READY = EnforcementSupport(bead_return=True, host_completion=True)
PLAN_READY = PlanSupport(delegated_parent_close=True)
RESEARCH_READY = ResearchSupport(lookup_clan=True, lookup_report=True)
GATEWAY_READY = GatewaySupport(bob_gate_id=True, pending_gate=True)
DONE_RETURN = BeadReturnFacts(
    outcome="done",
    summary="Pictures copy into img/",
    verify="Run bob gkeep pull",
    evidence=("abc1234",),
)
THIN_RETURN = BeadReturnFacts(
    outcome="done",
    summary="Nothing to point at",
    verify="Look at the note",
    no_evidence="no commit this time",
)
DECLINED_RETURN = BeadReturnFacts(
    outcome="declined", summary="out of scope", no_evidence="out of scope"
)
RETURN = (
    "Fixed it.\n\n```bob-return\noutcome: done\nsummary: Pictures copy into img/\n"
    "verify: Run bob gkeep pull\nevidence:\n  - abc1234\n```\n"
)


class Clock:
    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class Directory:
    def __init__(self) -> None:
        self.projects_list = [
            SaseProject.from_json(row, f"p[{i}]") for i, row in enumerate(PROJECTS)
        ]

    def projects(self) -> list[SaseProject]:
        return self.projects_list

    def visibility(self, project: SaseProject) -> StoreVisibility:
        return PRIVATE


class Harness:
    def __init__(self, path: Path, clock: Clock) -> None:
        self.clock = clock
        self.vault = FakeVault()
        self.beads = FakeBeads()
        self.gates = FakeGates()
        self.launcher = FakeLauncher()
        self.agents = FakeAgents()
        self.notifier = FakeNotifier()
        self.host_completion = FakeHostCompletion()
        self.research_clan = FakeResearchClan()
        self.task_swarms = FakeTaskSwarms()
        self.admission = FakeAdmission()
        self.support = READY
        self.plan_support = PLAN_READY
        self.research_support = RESEARCH_READY
        self.gateway_support = GATEWAY_READY
        self.directory = Directory()
        self.block: dict[str, Any] = {
            "dispatch": {"enabled": True, "settle_seconds": 60},
        }
        self.ledger = Ledger.connect(path, clock=clock, synchronous="OFF")

    @property
    def config(self) -> BobSaseConfig:
        return parse_config(self.block, source="test")

    def intake(self, *, advance: float = 60) -> None:
        self.clock.advance(seconds=advance)
        run_intake(
            ledger=self.ledger,
            bob=self.vault,
            directory=self.directory,
            config=self.config,
        )

    def draft_and_claim(self) -> None:
        kw: dict[str, Any] = {
            "ledger": self.ledger,
            "bob": self.vault,
            "directory": self.directory,
            "config": self.config,
            "beads": self.beads,
        }
        run_draft(**kw)
        run_claim(**kw)

    def claim(
        self, *titles: str, path: str = "bob.md", question: Any = None
    ) -> list[Request]:
        self.intake(advance=0)
        self.vault.add(path, *(tagged(title, question=question) for title in titles))
        self.intake()
        self.intake()
        self.draft_and_claim()
        claimed = self.ledger.requests(S.CLAIMED)
        assert len(claimed) == len(titles)
        return list(claimed)

    def claim_plan(
        self, title: str = "Plan the work", *, question: Any = None
    ) -> Request:
        self.block.update({"enforcement": {"enabled": True}, "modes": {"plan": True}})
        self.intake(advance=0)
        block = present_block("#plan\n")
        self.vault.add("bob.md", tagged(title, sase_block=block, question=question))
        self.intake()
        self.intake()
        self.draft_and_claim()
        (request,) = self.ledger.requests(S.CLAIMED)
        assert request.mode == "plan" and request.enforced
        assert request.bead_id is not None
        assert self.beads.get(request.bead_id).size == "large"
        return request

    def to_launching(self, request: Request, *, acked: bool = False) -> Request:
        rid = request.request_id
        found = request
        if found.state is S.CLAIMED:
            self.ledger.transition(
                rid,
                expect=S.CLAIMED,
                to=S.GATED,
                gate_request_id=f"bob-launch-{found.bead_id}",
            )
            found = self._req(rid)
        if found.state is S.GATED:
            self.ledger.transition(rid, expect=S.GATED, to=S.LAUNCHING)
            found = self._req(rid)
        self.ledger.annotate(
            rid, expect=S.LAUNCHING, launch_submitted_at=self.clock.now
        )
        if acked:
            self.ledger.annotate(
                rid,
                expect=S.LAUNCHING,
                launch_proc_id="proc-1",
                launch_acked_at=self.clock.now,
            )
            self.ledger.transition(rid, expect=S.LAUNCHING, to=S.LAUNCHED)
        return self._req(rid)

    def harvest(
        self, deadline: Deadline | None = None, reads: RunReads | None = None
    ) -> Counter[str]:
        return Counter(
            run_harvest(
                ledger=self.ledger,
                bob=self.vault,
                config=self.config,
                beads=self.beads,
                gates=self.gates,
                agents=self.agents,
                notifier=self.notifier,
                host_completion=self.host_completion,
                research_clan=self.research_clan,
                task_swarms=self.task_swarms,
                support=self.support,
                research_support=self.research_support,
                plan_support=self.plan_support,
                gateway_support=self.gateway_support,
                admission=self.admission,
                directory=self.directory,
                launcher=self.launcher,
                deadline=deadline,
                reads=reads,
            )
        )

    def request(self, bead_id: str = "bob-cli-1") -> Request:
        found = self.ledger.request_for_bead(bead_id)
        assert found is not None
        return found

    def _req(self, request_id: str) -> Request:
        found = self.ledger.request(request_id)
        assert found is not None
        return found


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTNAME", "athena")


@pytest.fixture
def h() -> Iterator[Harness]:
    harness = Harness(ledger_path(), Clock())
    yield harness
    harness.ledger.close()


def _meta(path: Path, **fields: Any) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    payload = {
        "hostname": "athena",
        "started_at": "2026-12-14T18:33:00+00:00",
        "model": "opus",
        **fields,
    }
    (path / "agent_meta.json").write_text(json.dumps(payload), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Unproven launches
# --------------------------------------------------------------------------- #


def test_an_unproven_launch_is_held_and_never_relaunched(
    h: Harness, tmp_path: Path
) -> None:
    req = h.to_launching(h.claim("Water")[0])
    counts = h.harvest()
    held = h._req(req.request_id)
    assert held.state is S.HELD
    assert held.reason == UNPROVEN
    assert held.held_from is S.LAUNCHING
    assert counts["unproven"] == 1
    assert h.vault.note(req.bead_id) == ("held", UNPROVEN)
    assert any(
        post["key"] == f"launch_unproven:{req.request_id}" for post in h.notifier.posts
    )
    assert h.launcher.submits == []


def test_a_live_agent_proves_a_launching_request(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0])
    arts = _meta(tmp_path / "run")
    h.agents.seed(req.bead_id, is_live=True, artifacts_dir=arts)
    counts = h.harvest()
    launched = h._req(req.request_id)
    assert launched.state is S.LAUNCHED
    assert launched.acknowledged
    assert counts["acked"] == 1
    assert h.vault.note(req.bead_id) == ("running", "")
    facts = h.vault.facts(req.bead_id)
    assert facts["host"] == "athena"
    assert facts["model"] == "opus"
    assert facts["launched_at"] == "2026-12-14T18:33:00+00:00"
    assert facts["observed_at"]


def test_an_in_progress_bead_proves_a_launch(h: Harness) -> None:
    req = h.to_launching(h.claim("Water")[0])
    h.beads.get(req.bead_id).status = "in_progress"
    counts = h.harvest()
    launched = h._req(req.request_id)
    assert launched.state is S.LAUNCHED
    assert launched.acknowledged
    assert counts["acked"] == 1
    assert counts["unproven"] == 0


def test_lookup_unavailable_writes_nothing(h: Harness) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.agents.unavailable = True
    before = h.vault.note(req.bead_id)
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == before
    assert h.notifier.posts == []


# --------------------------------------------------------------------------- #
# Closed tasks
# --------------------------------------------------------------------------- #


def test_a_closed_task_before_launch_is_dropped(h: Harness) -> None:
    req = h.claim("Water")[0]
    h.vault.task("bob.md").closed = True
    counts = h.harvest()
    dropped = h._req(req.request_id)
    assert dropped.state is S.DROPPED
    assert dropped.reason == "task closed"
    assert counts["closed_tasks"] == 1
    assert h.vault.note(req.bead_id) == ("dropped", "task closed")


def test_a_closed_task_mid_run_is_left_to_finish(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.vault.task("bob.md").closed = True
    h.agents.seed(req.bead_id, is_live=True, artifacts_dir=_meta(tmp_path / "run"))
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")


def test_unproven_wins_over_a_closed_task(h: Harness) -> None:
    req = h.to_launching(h.claim("Water")[0])
    h.vault.task("bob.md").closed = True
    h.harvest()
    held = h._req(req.request_id)
    assert held.state is S.HELD
    assert held.reason == UNPROVEN


# --------------------------------------------------------------------------- #
# Note mapping
# --------------------------------------------------------------------------- #


def test_a_live_agent_writes_running_with_host_facts(
    h: Harness, tmp_path: Path
) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    arts = _meta(tmp_path / "run")
    h.agents.seed(req.bead_id, is_live=True, artifacts_dir=arts)
    counts = h.harvest()
    assert counts["harvested"] == 1
    assert h.vault.note(req.bead_id) == ("running", "")
    assert h.vault.facts(req.bead_id)["model"] == "opus"


def test_waiting_is_needs_you_even_when_live(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.agents.seed(
        req.bead_id,
        is_live=True,
        pending_gate=True,
        artifacts_dir=_meta(tmp_path / "run"),
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert h._req(req.request_id).state is S.LAUNCHED


def test_pending_question_json_is_needs_you(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    arts = _meta(tmp_path / "run")
    (arts / "pending_question.json").write_text("{}", encoding="utf-8")
    h.agents.seed(req.bead_id, is_live=True, artifacts_dir=arts)
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert h._req(req.request_id).state is S.LAUNCHED


def test_done_json_settles_review_with_end_facts(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    arts = _meta(tmp_path / "run")
    write_done(arts, response=RETURN, commits=3)
    (arts / "report.md").write_text("ok", encoding="utf-8")
    h.agents.seed(req.bead_id, is_done=True, outcome="DONE", artifacts_dir=arts)
    counts = h.harvest()
    settled = h._req(req.request_id)
    assert settled.state is S.REVIEW
    assert counts["harvested"] == 1
    assert h.vault.note(req.bead_id)[0] == "review"
    facts = h.vault.facts(req.bead_id)
    assert facts["host_outcome"] == "completed"
    assert facts["host_commits"] == "3"
    assert facts["host_artifacts"] == "3"
    assert facts["ended_at"]
    assert facts["model"] == "opus"
    assert facts["launched_at"] == "2026-12-14T18:33:00+00:00"


def test_a_failed_run_without_an_end_is_failed(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.agents.seed(req.bead_id, artifacts_dir=tmp_path / "gone")
    counts = h.harvest()
    failed = h._req(req.request_id)
    assert failed.state is S.FAILED
    assert counts["harvested"] == 1
    assert h.vault.note(req.bead_id)[0] == "failed"
    assert any(
        post["key"] == f"launch_failed:{req.request_id}" for post in h.notifier.posts
    )
    assert (
        h.notifier.posts[0]["title"]
        == f"{req.bead_id} failed: run ended without a return"
    )
    assert h.notifier.posts[0]["notes"] == [f"Agent Card: {req.bead_id}"]


def test_enforced_strand_recovery_holds_then_harvests_a_return(h: Harness) -> None:
    req = _enforced(h)
    ended_at = h.clock.now.timestamp()
    h.host_completion.seed(
        req.bead_id,
        "settled",
        outcome="completed",
        ended_at=ended_at,
        recovery="pending",
    )

    h.harvest()

    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("queued", "")
    assert h.notifier.posts == []

    h.host_completion.seed(req.bead_id, "running")
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")

    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.notifier.posts == []


def test_strand_recovery_hold_expires_after_30_minutes(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id,
        "settled",
        ended_at=h.clock.now.timestamp() - 30 * 60 - 1,
        recovery="pending",
    )
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(req.bead_id) == ("failed", REASON_NO_RETURN)
    assert len(h.notifier.posts) == 1


def test_finalizer_failure_is_never_held_for_strand_recovery(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    h.host_completion.seed(
        request.bead_id,
        "finalizer_failed",
        ended_at=h.clock.now.timestamp(),
        recovery="pending",
    )
    h.harvest()
    assert h._req(request.request_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "finalizer failed")
    assert h.notifier.posts[0]["title"] == (
        f"{request.bead_id} failed: finalizer failed"
    )


def test_late_failed_card_correction_is_silent(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    assert len(h.notifier.posts) == 1

    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.harvest()

    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")
    assert len(h.notifier.posts) == 1


def test_late_failed_card_correction_skips_ineligible_rows(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.harvest()
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    original = h.vault.note(req.bead_id)

    h.clock.advance(days=8)
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(req.bead_id) == original


def test_late_failed_card_correction_skips_a_dropped_note(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.harvest()
    h.ledger.annotate(req.request_id, expect=S.FAILED, note_state="dropped")
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)

    h.harvest()

    assert h._req(req.request_id).state is S.FAILED
    assert h.notifier.posts


def test_late_failed_card_correction_leaves_an_open_bead_alone(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.harvest()
    h.beads.get(req.bead_id).return_record = DONE_RETURN

    h.harvest()

    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(req.bead_id) == ("failed", REASON_NO_RETURN)


def test_late_failed_card_correction_leaves_a_superseded_generation_alone(
    h: Harness,
) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.harvest()
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.ledger.reserve_attached(
        anchor=req.anchor,
        block_id=req.block_id,
        residence=req.residence,
        intent_digest=req.intent_digest,
        destination=req.destination,
        visibility=req.visibility,
        claim_source="cli",
        worker_agent="new-worker",
        worker_run="new-run",
        supersedes=req.request_id,
    )

    h.harvest()

    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(req.bead_id) == ("failed", REASON_NO_RETURN)


def test_late_failed_card_correction_accepts_a_declined_return(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.harvest()
    h.beads.get(req.bead_id).return_record = DECLINED_RETURN

    h.harvest()

    assert h._req(req.request_id).state is S.DECLINED
    assert h.vault.note(req.bead_id) == ("declined", "out of scope")


def test_a_revoked_live_agent_moves_to_launched_then_running(
    h: Harness, tmp_path: Path
) -> None:
    req = h.claim("Water")[0]
    h.ledger.transition(
        req.request_id,
        expect=S.CLAIMED,
        to=S.GATED,
        gate_request_id=f"bob-launch-{req.bead_id}",
    )
    h.ledger.transition(
        req.request_id, expect=S.GATED, to=S.REVOKED, reason="handed to triage"
    )
    h.agents.seed(req.bead_id, is_live=True, artifacts_dir=_meta(tmp_path / "run"))
    h.harvest()
    launched = h._req(req.request_id)
    assert launched.state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")
    assert any(post["key"] == f"revoked:{req.request_id}" for post in h.notifier.posts)


# --------------------------------------------------------------------------- #
# Enforcement mapping
# --------------------------------------------------------------------------- #


def _enforced(h: Harness, *, question: Any = None) -> Request:
    h.block["enforcement"] = {"enabled": True}
    req = h.to_launching(h.claim("Water", question=question)[0], acked=True)
    assert req.enforced
    assert req.bead_id is not None
    return req


def _stamp_attached(
    h: Harness,
    request: Request,
    *,
    agent: str,
    run: str,
    source: str = "cli",
) -> Request:
    h.ledger._conn.execute(
        "UPDATE requests SET worker_agent = ?, worker_run = ?, claim_source = ? "
        "WHERE request_id = ?",
        (agent, run, source, request.request_id),
    )
    return h._req(request.request_id)


def test_enforcement_off_is_byte_identical_to_epic_2(
    h: Harness, tmp_path: Path
) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    arts = _meta(tmp_path / "run")
    write_done(arts, response=RETURN, commits=3)
    h.agents.seed(req.bead_id, is_done=True, outcome="DONE", artifacts_dir=arts)
    h.host_completion.seed(req.bead_id, "failed", outcome="timeout")
    h.harvest()
    settled = h._req(req.request_id)
    assert settled.state is S.REVIEW
    assert h.vault.note(req.bead_id)[0] == "review"
    assert h.vault.recorded(req.bead_id) == {}


def test_an_in_flight_non_enforced_generation_stays_best_effort_after_the_switch(
    h: Harness, tmp_path: Path
) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    assert req.enforced is False
    h.block["enforcement"] = {"enabled": True}
    arts = _meta(tmp_path / "run")
    write_done(arts, response=RETURN, commits=1)
    h.agents.seed(req.bead_id, is_done=True, outcome="DONE", artifacts_dir=arts)
    h.host_completion.seed(req.bead_id, "settled")
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id)[0] == "review"


def test_enforced_running_writes_run_facts(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id,
        "running",
        host="athena",
        model="opus",
        launched_at="2026-12-14T18:33:00+00:00",
    )
    counts = h.harvest()
    assert counts["harvested"] == 1
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")
    facts = h.vault.facts(req.bead_id)
    assert facts["host"] == "athena"
    assert facts["model"] == "opus"
    assert facts["observed_at"]


def test_enforced_needs_you(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "needs_you")
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert h._req(req.request_id).state is S.LAUNCHED


def test_enforced_settled_with_evidence_is_review(h: Harness) -> None:
    req = _enforced(h)
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed(
        req.bead_id,
        "settled",
        outcome="completed",
        ended_at=1_766_000_000.0,
        commits=("abc1234",),
        artifacts=("done.json",),
    )
    counts = h.harvest()
    settled = h._req(req.request_id)
    assert settled.state is S.REVIEW
    assert counts["harvested"] == 1
    assert h.vault.note(req.bead_id) == ("review", "")
    recorded = h.vault.recorded(req.bead_id)
    assert recorded["outcome"] == "done"
    assert recorded["summary"] == "Pictures copy into img/"
    assert recorded["verify"] == "Run bob gkeep pull"
    assert recorded["evidence"] == ["abc1234"]
    facts = h.vault.facts(req.bead_id)
    assert facts["host_outcome"] == "completed"
    assert facts["host_commits"] == "1"
    assert facts["ended_at"]


def test_enforced_settled_without_evidence_is_review_thin(h: Harness) -> None:
    req = _enforced(h)
    h.beads.close_done(req.bead_id, return_record=THIN_RETURN)
    h.host_completion.seed(req.bead_id, "settled")
    h.harvest()
    settled = h._req(req.request_id)
    assert settled.state is S.REVIEW_THIN
    assert h.vault.note(req.bead_id) == ("review_thin", "no commit this time")
    assert h.vault.recorded(req.bead_id)["evidence"] == {
        "no_evidence": "no commit this time"
    }


def _finish_question(
    h: Harness, mode: str, *, held: bool = False
) -> tuple[Request, Task]:
    """A question bead whose worker recorded a done return and closed it.

    ``mode`` is every way a question can be delivered. Nobody has answered yet.
    With ``held``, sase refused that close, so the bead is still open.
    """
    returned = THIN_RETURN
    if mode == "direct":
        req = _enforced(h, question=UNANSWERED)
        h.host_completion.seed(req.bead_id, "settled")
    elif mode in ("tale", "epic"):
        req = h.to_launching(h.claim_plan(question=UNANSWERED), acked=True)
        h.host_completion.seed(req.bead_id, "settled")
        if mode == "epic":
            epic = _seed_plan_epic(h, req, status="closed", resolution="done")
            _seed_plan_phase(h, req, epic, status="closed", resolution="done")
            h.host_completion.seed(f"{epic.id}.land", "settled")
    else:
        linker = mode == "research linker"
        req, clan, lead = _launch_research(h, linker=linker, question=UNANSWERED)
        publisher = f"{clan}.linker" if linker else lead
        report = ResearchReportFacts(
            artifact_id="rep001",
            ref="file:explicit:rep001",
            label="research:202612/cache/cache.md",
            agent_name=publisher,
        )
        settled = HostCompletionRecord(verdict="settled", outcome="completed")
        h.research_clan.seed_clan(
            clan,
            lead_name=lead,
            lead=settled,
            linker_name=publisher if linker else None,
            linker=settled if linker else None,
            canonical_report=report,
        )
        h.research_clan.seed_report(publisher, report)
        returned = replace(DONE_RETURN, evidence=(report.ref, report.label))
    assert req.bead_id is not None
    assert h.beads.get(req.bead_id).fields["question"] == "true"
    if held:
        h.beads.hold_for_answer(req.bead_id, return_record=returned)
    else:
        h.beads.close_done(req.bead_id, return_record=returned)
    _path, task = h.vault.resolve(req.anchor)
    return req, task


QUESTION_MODES = ("direct", "tale", "epic", "research", "research linker")
#: Harvest reads a refused close the same as one an older sase let through.
REFUSED_CLOSE = pytest.mark.parametrize("held", [False, True], ids=["closed", "held"])


@REFUSED_CLOSE
@pytest.mark.parametrize("mode", QUESTION_MODES)
def test_a_done_question_without_an_answer_fails_until_someone_answers(
    h: Harness, mode: str, held: bool
) -> None:
    req, task = _finish_question(h, mode, held=held)
    h.harvest()
    failed = h._req(req.request_id)
    assert (failed.state, failed.reason) == (S.FAILED, REASON_NO_ANSWER)
    assert h.vault.note(req.bead_id) == ("failed", "no answer")
    assert h.vault.recorded(req.bead_id)["outcome"] == "done"
    assert len(h.notifier.posts) == 1
    assert "no answer" in str(h.notifier.posts[0])

    h.harvest()  # Nothing changed, so nothing is written or posted again.
    assert h._req(req.request_id).state is S.FAILED
    assert len(h.notifier.posts) == 1

    task.question = answered()
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")
    assert len(h.notifier.posts) == 1
    assert h.ledger.active_trip() is None


@pytest.mark.parametrize("mode", QUESTION_MODES)
@pytest.mark.parametrize(
    "facts",
    [
        answered(),
        answered(None),
        answered(state="filed"),
        {"state": "duplicate_answer"},
    ],
    ids=["agent", "bryan", "filed", "duplicate"],
)
def test_an_answered_question_is_review_without_other_evidence(
    h: Harness, mode: str, facts: Any
) -> None:
    req, task = _finish_question(h, mode)
    task.question = facts
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.vault.recorded(req.bead_id)["outcome"] == "done"
    assert h.notifier.posts == []


@REFUSED_CLOSE
@pytest.mark.parametrize("mode", QUESTION_MODES)
def test_a_bob_that_stops_reporting_questions_keeps_the_ordinary_mapping(
    h: Harness, mode: str, held: bool
) -> None:
    """An older bob, a switched-off config, and a retyped task all say nothing."""
    req, task = _finish_question(h, mode, held=held)
    task.question = None
    h.harvest()
    expected = (
        ("review", "")
        if mode.startswith("research")
        else ("review_thin", "no commit this time")
    )
    assert h.vault.note(req.bead_id) == expected
    assert h.notifier.posts == []


def test_a_wrong_wait_label_never_reads_as_a_task_that_is_gone(h: Harness) -> None:
    """bob answers about no task at all until somebody mends its config."""
    req, _task = _finish_question(h, "direct")
    ask = h.vault.request_for_task

    def broken(locator: str) -> Any:
        raise BobCommandError(
            "no such label",
            argv=("agents", "requests", "--task", locator),
            returncode=2,
            stderr="",
            payload={"ok": False, "error": {"code": "agent_wait_labels_invalid"}},
        )

    h.vault.request_for_task = broken  # type: ignore[method-assign]
    before = h.vault.note(req.bead_id)
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == before and h.notifier.posts == []

    h.vault.request_for_task = ask  # type: ignore[method-assign]
    h.harvest()
    assert h.vault.note(req.bead_id) == ("failed", "no answer")


def test_an_ordinary_bead_never_asks_bob_about_an_answer(h: Harness) -> None:
    req = _enforced(h)
    _path, task = h.vault.resolve(req.anchor)
    task.question = UNANSWERED  # Retyped after its bead was drafted.
    assert "question" not in h.beads.get(req.bead_id).fields
    h.beads.close_done(req.bead_id, return_record=THIN_RETURN)
    h.host_completion.seed(req.bead_id, "settled")
    # The check for later links reads every task, whatever its type.
    h.block["linked_tasks"] = {"enabled": False}
    before = len(h.vault.calls)
    h.harvest()
    assert h.vault.note(req.bead_id) == ("review_thin", "no commit this time")
    asked = [call for call in h.vault.calls[before:] if req.anchor in call]
    assert asked == []


@pytest.mark.parametrize("facts", [UNANSWERED, answered()])
def test_a_question_whose_worker_found_no_answer_reads_as_it_said(
    h: Harness, facts: Any
) -> None:
    req, task = _finish_question(h, "direct")
    task.question = facts
    h.beads.close_done(req.bead_id, return_record=DECLINED_RETURN)
    h.harvest()
    assert h.vault.note(req.bead_id) == ("declined", "out of scope")


def test_a_partial_question_without_an_answer_is_a_thin_review(h: Harness) -> None:
    req, _task = _finish_question(h, "direct")
    partial = replace(THIN_RETURN, outcome="partial", no_evidence="nothing in the docs")
    h.beads.close_done(req.bead_id, return_record=partial)
    h.harvest()
    assert h.vault.note(req.bead_id) == ("review_thin", "nothing in the docs")


def test_a_research_question_still_needs_its_report(h: Harness) -> None:
    req, task = _finish_question(h, "research")
    task.question = answered()
    h.beads.close_done(req.bead_id, return_record=THIN_RETURN)
    h.harvest()
    assert h.vault.note(req.bead_id) == ("failed", "report not registered")


def test_bob_trouble_never_guesses_about_an_answer(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    req, task = _finish_question(h, "direct")
    task.question = answered()
    read = h.vault.request_for_task

    def stalled(locator: str) -> Any:
        raise BobCommandError("timed out", argv=("agents",), returncode=None)

    monkeypatch.setattr(h.vault, "request_for_task", stalled)
    note = h.vault.note(req.bead_id)
    assert h.harvest()["deferred"] == 1
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == note

    monkeypatch.setattr(h.vault, "request_for_task", read)
    h.harvest()
    assert h.vault.note(req.bead_id) == ("review", "")


@pytest.mark.parametrize("facts", [UNANSWERED, answered()])
def test_a_question_that_moved_is_found_through_its_agent_note(
    h: Harness, facts: Any
) -> None:
    req, task = _finish_question(h, "direct")
    task.question = facts
    h.vault.notes["bob.md"].remove(task)
    h.vault.add("garden.md", task)
    assert req.bead_id is not None
    h.vault.claims[req.bead_id]["task"] = h.vault.locator("garden.md", task)
    h.harvest()
    expected = (
        ("review", "") if facts["state"] == "answered" else ("failed", "no answer")
    )
    assert h.vault.note(req.bead_id) == expected


@pytest.mark.parametrize("answered_here", [True, False])
def test_a_moved_question_is_not_judged_by_the_task_that_has_its_old_id(
    h: Harness, answered_here: bool
) -> None:
    req, task = _finish_question(h, "direct")
    task.question = UNANSWERED if answered_here else answered()
    h.vault.notes["bob.md"].remove(task)
    h.vault.add("garden.md", task)
    assert req.bead_id is not None
    h.vault.claims[req.bead_id]["task"] = h.vault.locator("garden.md", task)
    other = tagged("Another question", mode=None, block_id=task.block_id)
    other.question = answered() if answered_here else UNANSWERED
    h.vault.add("bob.md", other)
    assert h.vault.locator("bob.md", other) == req.anchor
    h.harvest()
    expected = ("failed", "no answer") if answered_here else ("review", "")
    assert h.vault.note(req.bead_id) == expected


def test_a_deleted_question_keeps_the_ordinary_mapping(h: Harness) -> None:
    req, task = _finish_question(h, "direct")
    h.vault.notes["bob.md"].remove(task)
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW_THIN


def test_enforced_declined_return(h: Harness) -> None:
    req = _enforced(h)
    h.beads.close_done(req.bead_id, return_record=DECLINED_RETURN)
    h.host_completion.seed(req.bead_id, "settled")
    h.harvest()
    settled = h._req(req.request_id)
    assert settled.state is S.DECLINED
    assert h.vault.note(req.bead_id) == ("declined", "out of scope")
    assert h.vault.recorded(req.bead_id)["outcome"] == "declined"


def test_enforced_settled_without_a_return_is_failed(h: Harness) -> None:
    req = _enforced(h)
    h.beads.close_done(req.bead_id)
    h.host_completion.seed(req.bead_id, "settled")
    counts = h.harvest()
    failed = h._req(req.request_id)
    assert failed.state is S.FAILED
    assert h.vault.note(req.bead_id) == ("failed", REASON_NO_RETURN)
    assert counts["notified"] >= 1


def test_enforced_finalizer_failed(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "finalizer_failed")
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(req.bead_id) == ("failed", REASON_FINALIZER)


def test_enforced_failed_uses_the_host_reason(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "failed", outcome="timeout")
    h.harvest()
    assert h.vault.note(req.bead_id) == ("failed", "plan timed out")
    assert h.vault.facts(req.bead_id)["host_outcome"] == "failed"


@pytest.mark.parametrize(
    ("verdict", "outcome", "expected"),
    [
        ("failed", "plan_rejected", "failed"),
        ("failed", "rejected", "failed"),
        ("failed", "killed", "failed"),
        ("failed", "timeout", "failed"),
        ("failed", "lost", "failed"),
        ("finalizer_failed", "completed", "failed"),
        ("settled", "completed", "completed"),
        ("unknown", "custom", "unknown"),
        ("running", None, None),
    ],
)
def test_completion_facts_normalizes_host_outcome_for_bob_cli(
    verdict: str, outcome: str | None, expected: str | None
) -> None:
    facts = _completion_facts(
        HostCompletionRecord(verdict=verdict, outcome=outcome),
        None,
        host="athena",
        now="2026-12-18T00:00:00+00:00",
    )
    assert facts["host_outcome"] == expected


def test_enforced_unknown_or_missing_lookup_preserves_stale_observation(
    h: Harness,
) -> None:
    req = _enforced(h)
    before = h.vault.note(req.bead_id)
    h.host_completion.miss(req.bead_id)
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == before
    h.host_completion.seed(req.bead_id, "unknown")
    h.harvest()
    assert h.vault.note(req.bead_id) == before
    assert h.vault.facts(req.bead_id) == {}


def _stopped_dispatch(h: Harness, mode: str) -> Request:
    """Harvest real Running facts, then stop the worker without a final verdict."""
    if mode == "plan":
        req = h.claim_plan()
        h.ledger.annotate(req.request_id, expect=S.CLAIMED, grant_state="granted")
        h.admission.seed_grant(
            project=req.destination.key, request_id=req.request_id, bead_id=req.bead_id
        )
        h.admission.seed_reservation(
            project=req.destination.key,
            request_id=req.request_id,
            bead_id=req.bead_id,
            state="launched",
            proc_id="proc-plan",
        )
    else:
        req = _enforced(h)
    h.agents.seed(req.bead_id, is_live=True)
    h.host_completion.seed(req.bead_id, "running", host="athena")
    h.harvest()
    launched = h.request(req.bead_id)
    assert launched.state is S.LAUNCHED and launched.acknowledged
    assert h.vault.note(req.bead_id) == ("running", "")
    assert h.vault.facts(req.bead_id)["observed_at"]

    h.agents.seed(req.bead_id, live_count=0, is_live=False, is_done=False)
    h.host_completion.seed(req.bead_id, "unknown")
    return launched


@pytest.mark.parametrize("mode", ["plan", "direct"])
@pytest.mark.parametrize("completion", ["unknown", "missing"])
def test_canceled_sponsor_retires_stopped_dispatch_once(
    h: Harness, mode: str, completion: str
) -> None:
    req = _stopped_dispatch(h, mode)
    task = deepcopy(h.vault.task("bob.md"))
    facts = h.vault.facts(req.bead_id)
    if completion == "missing":
        h.host_completion.miss(req.bead_id)
    else:
        h.clock.advance(hours=2, minutes=40)
        h.harvest()
        assert h.vault.note(req.bead_id) == ("running", "")
        assert h.vault.facts(req.bead_id) == facts
    h.beads.close_done(req.bead_id, resolution="canceled")
    before = h.vault.writes()

    counts = h.harvest()

    assert h.vault.note(req.bead_id) == ("dropped", "bead canceled")
    dropped = h.request(req.bead_id)
    assert dropped.state is S.DROPPED and dropped.bead_settled == "closed"
    assert dropped.note_state == "dropped"
    assert dropped.note_reason == dropped.reason == "bead canceled"
    assert counts["harvested"] == 1
    assert h.vault.facts(req.bead_id) == facts
    assert h.vault.recorded(req.bead_id) == {}

    assert _next_dispatch_tick(h)["harvested"] == 0
    assert h.vault.writes() == [
        *before,
        ("update", req.bead_id, req.request_id, "dropped", "bead canceled"),
    ]
    assert h.vault.task("bob.md") == task
    assert not any(op == "close" for op, *_ in h.beads.ops)
    assert not any(op == "revoke" for op, *_ in h.admission.calls)
    assert not h.gates.cancels and not h.launcher.submits and not h.notifier.posts


def _next_dispatch_tick(h: Harness) -> Counter[str]:
    """Include launch-gate follow-through and card reactions before harvest."""
    result = run_tick(
        h.config,
        clock=h.clock,
        bob=h.vault,
        directory=h.directory,
        beads=h.beads,
        gates=h.gates,
        launcher=h.launcher,
        agents=h.agents,
        notifier=h.notifier,
        host_completion=h.host_completion,
        admission=h.admission,
    )
    assert result.outcome in {"ok", "no_op"}
    return Counter(result.counts)


def test_reactions_recover_an_interrupted_canceled_sponsor_drop(h: Harness) -> None:
    req = _stopped_dispatch(h, "plan")
    h.beads.close_done(req.bead_id, resolution="canceled")
    with patch.object(
        h.ledger, "transition", side_effect=IllegalTransitionError("interrupted")
    ):
        assert h.harvest()["deferred"] == 1
    assert h.vault.note(req.bead_id) == ("dropped", "bead canceled")
    pending = h.request(req.bead_id)
    assert pending.state is S.LAUNCHED and pending.bead_settled == "closed"
    before = h.vault.writes()

    assert _next_dispatch_tick(h)["dropped"] == 1
    assert h.request(req.bead_id).state is S.DROPPED
    assert h.vault.writes() == before
    assert not any(op == "close" for op, *_ in h.beads.ops)
    assert not any(op == "revoke" for op, *_ in h.admission.calls)


def test_missing_note_stays_absent_on_canceled_sponsor_drop(h: Harness) -> None:
    req = _stopped_dispatch(h, "direct")
    h.beads.close_done(req.bead_id, resolution="canceled")
    del h.vault.claims[req.bead_id]
    h.harvest()
    found = h.request(req.bead_id)
    assert found.state is S.DROPPED and not found.has_note
    assert req.bead_id not in h.vault.claims


@pytest.mark.parametrize("failure", ["transient", "stale_run"])
def test_canceled_sponsor_retries_a_refused_note_update(
    h: Harness, failure: str
) -> None:
    req = _stopped_dispatch(h, "plan")
    h.beads.close_done(req.bead_id, resolution="canceled")
    if failure == "stale_run":
        h.vault.claims[req.bead_id]["request"] = "other-generation"
    else:
        h.vault.fail_next["update"] = failure

    counts = h.harvest()
    assert counts["deferred"] == 1 and counts["harvested"] == 0
    pending = h.request(req.bead_id)
    assert pending.state is S.LAUNCHED and pending.bead_settled is None
    assert h.vault.note(req.bead_id) == ("running", "")

    h.vault.claims[req.bead_id]["request"] = req.request_id
    assert h.harvest()["harvested"] == 1
    assert h.request(req.bead_id).state is S.DROPPED
    assert h.vault.note(req.bead_id) == ("dropped", "bead canceled")


def test_canceled_sponsor_on_definite_miss_clears_spent_gate(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "needs_you", pending_notification_id="n-old")
    h.harvest()
    note = h.vault.claims[req.bead_id]
    assert note["gate_id"] == "n-old"
    note["progress"] = "Epic · 1/2"
    h.beads.close_done(req.bead_id, resolution="canceled")
    h.host_completion.miss(req.bead_id)
    h.harvest()
    assert h.vault.note(req.bead_id) == ("dropped", "bead canceled")
    assert "gate_id" not in note and "progress" not in note


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", "in_progress"),
        ("resolution", "done"),
        ("resolution", "superseded"),
        ("task_type", "bug"),
        ("external_ref", "bob:req:other"),
    ],
)
def test_only_this_requests_canceled_bob_bead_qualifies(
    h: Harness, field: str, value: str
) -> None:
    req = _stopped_dispatch(h, "direct")
    sponsor = h.beads.close_done(req.bead_id, resolution="canceled")
    setattr(sponsor, field, value)
    h.harvest()
    assert h.request(req.bead_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")
    assert not any(op == "tree" for op, *_ in h.beads.ops)


@pytest.mark.parametrize(
    "lookup",
    [
        {"unavailable": True},
        {"is_live": True, "live_count": 0},
        {"live_count": 1},
        {"pending_gate": True},
    ],
)
def test_canceled_sponsor_requires_a_confirmed_stop(
    h: Harness, lookup: dict[str, Any]
) -> None:
    req = _stopped_dispatch(h, "direct")
    h.beads.close_done(req.bead_id, resolution="canceled")
    h.agents.seed(req.bead_id, **lookup)
    before = h.vault.writes()
    h.harvest()
    assert h.request(req.bead_id).state is S.LAUNCHED
    assert h.vault.writes() == before
    assert not any(op == "tree" for op, *_ in h.beads.ops)


@pytest.mark.parametrize("marker", ["waiting.json", "pending_question.json"])
def test_canceled_sponsor_respects_worker_markers(
    h: Harness, tmp_path: Path, marker: str
) -> None:
    req = _stopped_dispatch(h, "plan")
    h.beads.close_done(req.bead_id, resolution="canceled")
    (tmp_path / marker).write_text("{}")
    h.agents.seed(req.bead_id, artifacts_dir=tmp_path)
    h.harvest()
    assert h.request(req.bead_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")


@pytest.mark.parametrize(
    "verdict,fields,state",
    [
        ("unknown", {"waiting": True}, "queued"),
        ("unknown", {"outcome": "monitored"}, "running"),
        ("unknown", {"latest_turn": "worker--monitor"}, "running"),
        ("needs_you", {"pending_gate_kind": "plan"}, "needs_you"),
        ("failed", {"outcome": "stopped"}, "failed"),
    ],
)
def test_session_evidence_takes_precedence_over_canceled_sponsor(
    h: Harness, verdict: str, fields: dict[str, Any], state: str
) -> None:
    req = _stopped_dispatch(h, "direct")
    h.beads.close_done(req.bead_id, resolution="canceled")
    h.host_completion.seed(req.bead_id, verdict, **fields)
    h.harvest()
    assert h.vault.note(req.bead_id)[0] == state
    assert h.request(req.bead_id).state is not S.DROPPED
    assert sum(op == "tree" for op, *_ in h.beads.ops) == 1


@pytest.mark.parametrize("mode", ["direct", "plan"])
def test_canceled_sponsor_defers_until_tree_is_known(h: Harness, mode: str) -> None:
    req = _stopped_dispatch(h, mode)
    h.beads.close_done(req.bead_id, resolution="canceled")
    h.beads.fail_list.add(req.destination.key)
    before = h.vault.writes()
    h.harvest()
    h.beads.fail_list.clear()
    with patch.object(h.beads, "issue_tree", return_value=[]):
        h.harvest()
    malformed = {
        "id": "child",
        "issue_type": None,
        "parent_id": req.bead_id,
        "status": "open",
    }
    with patch.object(h.beads, "issue_tree", return_value=[malformed]):
        h.harvest()
    assert h.request(req.bead_id).state is S.LAUNCHED
    assert h.vault.writes() == before
    h.harvest()
    assert h.request(req.bead_id).state is S.DROPPED


@pytest.mark.parametrize("mode", ["direct", "plan"])
def test_child_work_survives_canceled_sponsor(h: Harness, mode: str) -> None:
    req = _stopped_dispatch(h, mode)
    h.beads.close_done(req.bead_id, resolution="canceled")
    epic = _seed_plan_epic(h, req)
    phase = _seed_plan_phase(h, req, epic)
    if mode == "direct":
        # Even if plan escalation is disabled, a child vetoes the Drop.
        h.harvest()
        assert h.request(req.bead_id).state is S.LAUNCHED
        h.block["modes"] = {"plan": True}
    h.host_completion.miss(req.bead_id)
    h.host_completion.seed(phase.id, "running")
    h.beads.ops.clear()
    h.harvest()
    found = h.request(req.bead_id)
    assert found.mode == "plan" and found.state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")
    assert found.note_progress == "Epic · 0/1"
    assert sum(op == "tree" for op, *_ in h.beads.ops) == 1


def test_enforced_without_sase_support_preserves_stale_observation(h: Harness) -> None:
    req = _enforced(h)
    h.support = EnforcementSupport(bead_return=False, host_completion=True)
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed(req.bead_id, "settled")
    before = h.vault.note(req.bead_id)
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == before
    assert h.vault.facts(req.bead_id) == {}


# --------------------------------------------------------------------------- #
# Trips and notifications
# --------------------------------------------------------------------------- #


def test_a_false_review_trips_intake(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.agents.seed(
        req.bead_id, is_done=True, outcome="DONE", artifacts_dir=tmp_path / "x"
    )
    counts = h.harvest()
    assert counts["tripped"] == 1
    trip = h.ledger.active_trip()
    assert trip is not None and trip.reason == TRIP_FALSE_REVIEW
    assert any(post["icon"] == "🚨" for post in h.notifier.posts)


def test_duplicate_live_agents_trip(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.agents.seed(
        req.bead_id,
        is_live=True,
        live_count=2,
        artifacts_dir=_meta(tmp_path / "run"),
    )
    counts = h.harvest()
    assert counts["tripped"] == 1
    assert h.ledger.active_trip() is not None
    assert h.ledger.active_trip().reason == TRIP_DUPLICATE


def test_a_privacy_leak_on_the_bead_trips(h: Harness) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.beads.get(req.bead_id).description = "see [[secret-note]]"
    counts = h.harvest()
    assert counts["tripped"] == 1
    assert h.ledger.active_trip().reason == TRIP_PRIVACY


@pytest.mark.parametrize("field", PROSE_FIELDS)
def test_a_privacy_leak_in_a_prose_field_trips(h: Harness, field: str) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.beads.get(req.bead_id).fields[field] = "Water\n\nsee [[secret-note]]"
    counts = h.harvest()
    assert counts["tripped"] == 1
    assert h.ledger.active_trip().reason == TRIP_PRIVACY


def test_macro_syntax_in_a_stored_sase_block_does_not_trip(h: Harness) -> None:
    """`[[…]]` is how a recipe passes text; a trip here would stop all intake."""
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.beads.get(req.bead_id).fields["sase_block"] = "#review([[be strict]])\n"
    counts = h.harvest()
    assert counts["tripped"] == 0
    assert h.ledger.active_trip() is None


def test_a_surgical_bead_description_does_not_trip_harvest(h: Harness) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.beads.get(req.bead_id).description = (
        "See [private link] for details web <https://example.com/x>\n"
        "Task: bob.md#^item · in bob\n"
        "Prepare (bead:k3)\n"
        "see tmp/not-an-image.png\n"
    )
    counts = h.harvest()
    assert counts["tripped"] == 0
    assert h.ledger.active_trip() is None


def test_cmdsub_preview_text_does_not_trip_harvest_privacy(h: Harness) -> None:
    request = h.claim("Shell task")[0]
    assert request.bead_id is not None
    private_text = "echo [[private-vault-note]] $(echo hi)\n"
    gated = h.ledger.stage_gate(
        request.request_id,
        expect=S.CLAIMED,
        gate_request_id="bob-launch-cmdsub",
    )
    spec = gate_spec(
        "bob-launch-cmdsub",
        [
            GateMember(
                bead_id=request.bead_id,
                project=request.destination.name,
                visibility=request.visibility,
                size=request.effective_size,
                requires_cmdsub_gate=True,
                sase_block_text=private_text,
                sase_block_digest="sha256:" + "a" * 64,
                block_digest="sha256:" + "b" * 64,
            )
        ],
        command_script=str,
    )
    h.gates.create(spec)
    presentation = "\n".join(h.gates.presentation("bob-launch-cmdsub"))
    preview = next(item for item in spec["resources"] if item["role"] == "preview")
    assert "private-vault-note" not in presentation
    assert "private-vault-note" in preview["content"]
    harvester = Harvest(
        ledger=h.ledger,
        bob=h.vault,
        config=h.config,
        beads=h.beads,
        gates=h.gates,
        agents=h.agents,
        notifier=h.notifier,
    )
    assert harvester._privacy_leak(gated, h.beads.get(request.bead_id)) is False


def test_an_unintended_settlement_trips(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.agents.seed(req.bead_id, is_live=True, artifacts_dir=_meta(tmp_path / "run"))
    h.vault.closed_lane = True
    counts = h.harvest()
    assert counts["tripped"] == 1
    assert h.ledger.active_trip().reason == TRIP_SETTLEMENT


def test_not_writer_notifies_when_intake_is_on(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.agents.seed(req.bead_id, is_live=True, artifacts_dir=_meta(tmp_path / "run"))
    h.vault.writer_ok = False
    with pytest.raises(NotWriterError):
        h.harvest()
    assert any(post["key"] == "not_writer" for post in h.notifier.posts)


def test_one_notification_per_failure(h: Harness) -> None:
    h.to_launching(h.claim("Water")[0])
    h.harvest()
    first = list(h.notifier.posts)
    h.harvest()
    assert h.notifier.posts == first
    assert sum(1 for post in first if "unproven" in str(post["key"])) == 1


def test_a_stale_refusal_posts_once(h: Harness) -> None:
    # A public destination without bob_sase.allow_public refuses.
    h.directory.visibility = lambda _project: PUBLIC  # type: ignore[method-assign]
    h.intake(advance=0)
    h.vault.add("bob.md", tagged("Nope"))
    h.intake()
    h.intake()
    assert h.ledger.observations(S.REFUSED)
    h.clock.advance(days=2)
    h.harvest()
    h.harvest()
    keys = [post["key"] for post in h.notifier.posts]
    assert sum(1 for key in keys if key.startswith("refusal_held:")) == 1


# --------------------------------------------------------------------------- #
# Bind refresh, last tick, pause/resume/status
# --------------------------------------------------------------------------- #


def test_bind_refresh_updates_origin_bind_notes(h: Harness, tmp_path: Path) -> None:
    arts = _meta(tmp_path / "r2")
    write_done(arts, response=RETURN)
    h.vault.listed.append(
        {
            "stem": "manual",
            "agent": "manual",
            "state": "running",
            "origin": "bind",
            "host": "athena",
            "run": "r2",
        }
    )
    h.agents.seed("manual", is_done=True, outcome="DONE", artifacts_dir=arts)
    counts = h.harvest()
    assert counts["refreshed"] == 1
    assert any(call[0] == "update" and call[1] == "manual" for call in h.vault.calls)


def test_bind_refresh_never_credits_another_run_of_the_same_name(
    h: Harness, tmp_path: Path
) -> None:
    # The note records run r1; the per-name lookup finds a newer run r2.
    arts = _meta(tmp_path / "r2")
    write_done(arts, response=RETURN)
    h.vault.listed.append(
        {
            "stem": "manual",
            "agent": "manual",
            "state": "running",
            "origin": "bind",
            "host": "athena",
            "run": "r1",
        }
    )
    h.agents.seed("manual", is_done=True, outcome="DONE", artifacts_dir=arts)
    counts = h.harvest()
    assert counts["refreshed"] == 0
    assert not any(call[0] == "update" for call in h.vault.calls)


def test_bind_refresh_without_a_run_key_takes_the_named_run(
    h: Harness, tmp_path: Path
) -> None:
    # bob defaults the run key to the agent name when the bind gave none.
    arts = _meta(tmp_path / "r2")
    write_done(arts, response=RETURN)
    h.vault.listed.append(
        {
            "stem": "manual",
            "agent": "manual",
            "state": "running",
            "origin": "bind",
            "host": "athena",
            "run": "manual",
        }
    )
    h.agents.seed("manual", is_done=True, outcome="DONE", artifacts_dir=arts)
    counts = h.harvest()
    assert counts["refreshed"] == 1


def test_dispatch_notes_are_not_refreshed_here(h: Harness, tmp_path: Path) -> None:
    h.vault.listed.append(
        {
            "stem": "bob-cli-1",
            "agent": "bob-cli-1",
            "state": "running",
            "origin": "dispatch",
            "host": "athena",
        }
    )
    h.agents.seed("bob-cli-1", is_done=True, artifacts_dir=_meta(tmp_path / "x"))
    counts = h.harvest()
    assert counts["refreshed"] == 0


def test_run_tick_records_last_tick_counts_only(h: Harness) -> None:
    h.ledger.close()
    result = run_tick(
        h.config,
        bob=h.vault,
        directory=h.directory,
        beads=h.beads,
        gates=h.gates,
        launcher=h.launcher,
        agents=h.agents,
        notifier=h.notifier,
        clock=lambda: NOON,
    )
    with open_ledger(clock=lambda: NOON) as ledger:
        payload = load_last_tick(ledger)
        raw = ledger.get_meta(LAST_TICK_KEY)
    assert result.outcome in {"ok", "no_op"}
    assert payload is not None
    assert payload["outcome"] == result.outcome
    assert "counts" in payload
    assert raw is not None
    assert "bob.md" not in raw
    assert "Water" not in raw


def _seed_plan_epic(
    h: Harness,
    request: Request,
    *,
    status: str = "open",
    resolution: str = "",
) -> StoredBead:
    assert request.bead_id is not None
    epic = StoredBead(
        id=f"{request.bead_id}.1",
        title="Synthetic epic",
        description="",
        external_ref="synthetic:epic",
        fields={},
        size="large",
        issue_type="plan",
        parent_id=request.bead_id,
        status=status,
        resolution=resolution,
    )
    h.beads.seed(request.destination.key, epic)
    return epic


def _seed_plan_phase(
    h: Harness,
    request: Request,
    epic: StoredBead,
    *,
    ident: str = "1",
    status: str = "in_progress",
    resolution: str = "",
) -> StoredBead:
    phase = StoredBead(
        id=f"{epic.id}.{ident}",
        title="Synthetic phase",
        description="",
        external_ref=f"synthetic:phase:{ident}",
        fields={},
        size="medium",
        issue_type="phase",
        parent_id=epic.id,
        status=status,
        resolution=resolution,
    )
    h.beads.seed(request.destination.key, phase)
    return phase


def test_plan_gate_is_needs_you_and_tale_delivery_requires_a_return(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    h.host_completion.seed(request.bead_id, "needs_you")
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("needs_you", "plan approval")

    h.host_completion.seed(request.bead_id, "settled")
    h.beads.close_done(request.bead_id, return_record=DONE_RETURN)
    h.harvest()
    assert h.request(request.bead_id).state is S.REVIEW
    assert h.vault.note(request.bead_id) == ("review", "")


def test_plan_rejection_is_failed_never_review(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    h.host_completion.seed(request.bead_id, "failed", outcome="plan_rejected")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "plan rejected")


def test_plan_pending_gate_is_needs_you(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.agents.seed(request.bead_id, pending_gate=True)
    h.host_completion.miss(request.bead_id)
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("needs_you", "plan approval")


def test_plan_running_completion_stays_launched(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(request.bead_id, "running")
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("running", "")


def test_plan_unknown_completion_does_not_refresh_stale_note(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.miss(request.bead_id)
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.facts(request.bead_id) == {}


def test_plan_bare_unknown_does_not_refresh_a_stale_approval(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(
        request.bead_id,
        "needs_you",
        pending_gate_kind="plan",
        pending_notification_id="n-plan-old",
    )
    h.harvest()
    observed_at = h.vault.facts(request.bead_id)["observed_at"]
    before = len(h.vault.writes())

    h.host_completion.seed(request.bead_id, "unknown")
    h.clock.advance(seconds=10)
    h.harvest()

    assert h.vault.note(request.bead_id) == ("needs_you", "plan approval")
    assert h.vault.facts(request.bead_id)["observed_at"] == observed_at
    assert len(h.vault.writes()) == before


def test_plan_host_verdict_outranks_stale_named_gate(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.agents.seed(request.bead_id, pending_gate=True)
    h.host_completion.seed(request.bead_id, "running")

    h.harvest()

    assert h.vault.note(request.bead_id) == ("running", "")


def test_plan_question_kind_uses_waiting_reason(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(
        request.bead_id,
        "needs_you",
        pending_gate_kind="question",
        pending_notification_id="n-question-1",
    )

    h.harvest()

    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")


@pytest.mark.parametrize(
    "kind", ["plan", "epic_plan", "plan_approval", "epic_approval"]
)
def test_plan_approval_gate_kinds_use_plan_reason(h: Harness, kind: str) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(
        request.bead_id,
        "needs_you",
        pending_gate_kind=kind,
    )

    h.harvest()

    assert h.vault.note(request.bead_id) == ("needs_you", "plan approval")


def test_plan_answer_moves_to_queued_and_stops_refreshing(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    h.host_completion.seed(
        request.bead_id,
        "needs_you",
        pending_gate_kind="plan",
        pending_notification_id="n-plan-old",
    )
    h.harvest()
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-plan-old"

    h.host_completion.seed(
        request.bead_id,
        "unknown",
        outcome="gate_answered",
        ended_at=1_765_000_000,
        commits=("abc1234",),
        artifacts=("done.json",),
    )
    h.harvest()
    assert h.vault.note(request.bead_id) == ("queued", "")
    assert "gate_id" not in h.vault.claims[request.bead_id]
    assert h.request(request.bead_id).note_gate_id is None
    assert h.request(request.bead_id).state is S.LAUNCHED
    facts = h.vault.facts(request.bead_id)
    assert "ended_at" not in facts
    assert "host_outcome" not in facts
    assert "host_commits" not in facts
    assert "host_artifacts" not in facts
    observed_at = facts["observed_at"]

    h.clock.advance(seconds=10)
    h.harvest()
    assert h.vault.facts(request.bead_id)["observed_at"] == observed_at


def test_plan_answer_followed_by_new_question_replaces_gate_id(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    h.host_completion.seed(
        request.bead_id,
        "needs_you",
        pending_gate_kind="plan",
        pending_notification_id="n-plan-old",
    )
    h.harvest()
    h.host_completion.seed(request.bead_id, "unknown", outcome="gate_answered")
    h.harvest()
    h.host_completion.seed(
        request.bead_id,
        "needs_you",
        pending_gate_kind="question",
        pending_notification_id="n-question-new",
    )

    h.harvest()

    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-question-new"


def test_plan_commit_only_is_declined_without_failure_alert(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(request.bead_id, "unknown", outcome="plan_committed")

    h.harvest()

    assert h.request(request.bead_id).state is S.DECLINED
    assert h.vault.note(request.bead_id) == (
        "declined",
        "plan committed without coder",
    )
    assert h.notifier.posts == []


def test_plan_commit_only_with_return_waits_for_settled_proof(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.beads.close_done(request.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed(request.bead_id, "unknown", outcome="plan_committed")

    h.harvest()

    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("queued", "")


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ("plan_rejected", "plan rejected"),
        ("rejected", "plan rejected"),
        ("cancelled", "plan cancelled"),
        ("stopped", "plan cancelled"),
        ("timeout", "plan timed out"),
        ("followup_failed", "followup failed"),
        ("failed", "run failed"),
    ],
)
def test_plan_failure_outcome_has_stable_reason(
    h: Harness, outcome: str, reason: str
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(request.bead_id, "failed", outcome=outcome)

    h.harvest()

    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", reason)


def test_terminal_plan_write_failure_remains_retryable(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(request.bead_id, "needs_you", pending_gate_kind="plan")
    h.harvest()
    h.host_completion.seed(request.bead_id, "failed", outcome="followup_failed")
    h.vault.fail_next["update"] = "transient"

    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("needs_you", "plan approval")

    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "followup failed")
    assert len(h.notifier.posts) == 1


def test_plan_wait_marker_is_queued_not_human_action(
    h: Harness, tmp_path: Path
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    artifacts = tmp_path / "run"
    artifacts.mkdir()
    (artifacts / "waiting.json").write_text("{}", encoding="utf-8")
    h.agents.seed(request.bead_id, is_live=True, artifacts_dir=artifacts)
    h.host_completion.miss(request.bead_id)
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("queued", "")


def test_plan_settled_without_return_is_failed(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(request.bead_id, "settled")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "ended without a return")


def test_epic_plan_gate_preserves_child_progress(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "needs_you")
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"


def test_first_child_observation_retires_parent_approval_and_shows_progress(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    h.host_completion.seed(
        request.bead_id,
        "needs_you",
        pending_gate_kind="epic_plan",
        pending_notification_id="n-parent-approval",
    )
    h.harvest()
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-parent-approval"

    epic = _seed_plan_epic(h, request)
    _seed_plan_phase(h, request, epic, status="ready")
    h.host_completion.seed(request.bead_id, "unknown", outcome="gate_answered")

    h.harvest()

    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("queued", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"
    assert "gate_id" not in h.vault.claims[request.bead_id]


def test_new_child_progress_is_written_after_an_earlier_queued_tick(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(request.bead_id, "unknown", outcome="gate_answered")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("queued", "")
    assert "progress" not in h.vault.claims[request.bead_id]

    epic = _seed_plan_epic(h, request)
    _seed_plan_phase(h, request, epic, status="ready")
    h.harvest()

    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"


def test_child_graph_after_failed_parent_launch_reports_failure(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request)
    _seed_plan_phase(h, request, epic, status="ready")
    h.host_completion.seed(request.bead_id, "failed", outcome="followup_failed")

    h.harvest()

    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "followup failed")


def test_active_child_supersedes_old_parent_failure(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(request.bead_id, "failed", outcome="plan_rejected")
    h.host_completion.seed(phase.id, "running")

    h.harvest()

    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("running", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"


def test_epic_plan_reports_running_with_fresh_sparse_progress(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "running")
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"
    assert h.vault.facts(request.bead_id)["observed_at"]


def test_closed_plan_epic_without_land_completion_stays_checking(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    h.host_completion.miss(f"{epic.id}.land")
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("queued", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/0"


def test_closed_plan_epic_with_running_land_stays_running(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    h.host_completion.seed(f"{epic.id}.land", "running")
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("running", "")


def test_closed_plan_epic_with_waiting_land_needs_you(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    h.host_completion.seed(f"{epic.id}.land", "needs_you")
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")


def test_closed_plan_epic_with_finalizer_failure_is_failed(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    h.host_completion.seed(f"{epic.id}.land", "finalizer_failed")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "finalizer failed")


def test_closed_plan_epic_with_failed_land_is_failed(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    h.host_completion.seed(f"{epic.id}.land", "failed")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "land agent failed")


def test_closed_plan_epic_with_unrecognized_land_stays_queued(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    h.host_completion.seed(f"{epic.id}.land", "unrecognized")
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("queued", "")


def test_open_plan_epic_phase_failure_is_reported(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "failed")
    h.host_completion.seed(f"{epic.id}.land", "settled")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "phase failed")


@pytest.mark.parametrize("land_state", ["missing", "unknown", "waiting"])
def test_open_plan_phase_failure_beats_inactive_land_observations(
    h: Harness, land_state: str
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "failed")
    land_name = f"{epic.id}.land"
    if land_state == "missing":
        h.host_completion.miss(land_name)
    elif land_state == "waiting":
        h.host_completion.seed(land_name, "unknown", waiting=True)
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "phase failed")


def test_open_plan_land_failure_beats_missing_phase_record(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.miss(phase.id)
    h.host_completion.seed(f"{epic.id}.land", "failed")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "land agent failed")


def test_open_plan_finalizer_failure_beats_unknown_phase_record(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.miss(phase.id)
    h.host_completion.seed(f"{epic.id}.land", "finalizer_failed")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "finalizer failed")


def test_open_plan_genuine_live_work_beats_a_known_failure(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    failed = _seed_plan_phase(h, request, epic)
    running = _seed_plan_phase(h, request, epic, ident="2")
    h.host_completion.seed(failed.id, "failed")
    h.host_completion.seed(running.id, "running")
    h.host_completion.seed(f"{epic.id}.land", "unknown", waiting=True)
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("running", "")


def test_open_plan_waiting_lander_stays_running_after_all_phases_finish(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic, status="closed", resolution="done")
    h.host_completion.seed(phase.id, "settled")
    h.host_completion.seed(f"{epic.id}.land", "unknown", waiting=True)
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("running", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 1/1"


def test_open_plan_land_waiting_on_live_phase_stays_running(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "running")
    h.host_completion.seed(f"{epic.id}.land", "unknown", waiting=True)
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("running", "")


def test_open_plan_inactive_unknown_observations_stay_queued(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.miss(phase.id)
    h.host_completion.miss(f"{epic.id}.land")
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("queued", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"


@pytest.mark.parametrize("resolution", ["canceled", "superseded"])
def test_canceled_or_superseded_child_epic_is_failed(
    h: Harness, resolution: str
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    _seed_plan_epic(h, request, status="closed", resolution=resolution)
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "epic canceled")


def test_closed_epic_with_withheld_parent_return_is_failed(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    h.host_completion.seed(f"{epic.id}.land", "settled")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "ended without a return")


def test_landed_epic_with_return_is_review_and_keeps_final_progress(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    _seed_plan_phase(h, request, epic, status="closed", resolution="done")
    h.beads.close_done(request.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed(f"{epic.id}.land", "settled")
    h.harvest()
    assert h.request(request.bead_id).state is S.REVIEW
    assert h.vault.note(request.bead_id) == ("review", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 1/1"


def test_pause_and_resume_trip_intake() -> None:
    config = parse_config({"dispatch": {"enabled": True}}, source="test")
    assert dispatch_status(config).intake == "on"
    assert pause_dispatch() == PAUSED
    status = dispatch_status(config)
    assert status.intake == "tripped"
    assert status.trip_reason == PAUSED
    assert resume_dispatch("Bryan cleared it") == PAUSED
    status = dispatch_status(config)
    assert status.intake == "on"
    assert status.trip_reason is None
    with open_ledger() as ledger:
        assert ledger.get_meta("resume_reason") == "Bryan cleared it"


def test_resume_without_a_reason_refuses() -> None:
    with pytest.raises(ValueError, match="reason"):
        resume_dispatch("  ")


def test_dispatch_status_json_is_counts_only() -> None:
    config = parse_config({"dispatch": {"enabled": False}}, source="t")
    data = dispatch_status(config, clock=Clock()).to_json()
    assert data["schema_version"] == 2
    assert data["command"] == "dispatch.status"
    assert data["intake"] == "off"
    assert data["budget"] == {"day": "2026-12-15", "used": 0}
    assert data["counts"] == {}
    assert data["last_tick"] is None


@pytest.mark.parametrize(
    ("artifact", "instant"),
    [
        pytest.param("20261215170002", "2026-12-15T22:00:02+00:00", id="standard"),
        pytest.param("20260715170002", "2026-07-15T21:00:02+00:00", id="daylight"),
        pytest.param("20261215200000", "2026-12-16T01:00:00+00:00", id="next-utc-day"),
        # Daylight time starts 2026-03-08: 01:59:59 is followed by 03:00:00.
        pytest.param("20260308015959", "2026-03-08T06:59:59+00:00", id="before-spring"),
        pytest.param("20260308030000", "2026-03-08T07:00:00+00:00", id="after-spring"),
        # Daylight time ends 2026-11-01: 01:00-01:59 happens twice.
        pytest.param("20261101005959", "2026-11-01T04:59:59+00:00", id="before-fall"),
        pytest.param("20261101013000", "2026-11-01T05:30:00+00:00", id="repeated-hour"),
        pytest.param("20261101020000", "2026-11-01T07:00:00+00:00", id="after-fall"),
    ],
)
def test_rfc3339_reads_artifact_timestamps_as_new_york_time(
    artifact: str, instant: str
) -> None:
    assert _rfc3339(artifact) == instant


def test_rfc3339_leaves_other_forms_alone() -> None:
    assert _rfc3339("2026-12-14T18:33:00+00:00") == "2026-12-14T18:33:00+00:00"
    assert _rfc3339("2026-12-14T13:33:00-05:00") == "2026-12-14T13:33:00-05:00"
    assert _rfc3339("2026-12-14T18:33:00Z") == "2026-12-14T18:33:00+00:00"
    assert _rfc3339("2026-12-14 18:33 UTC") == "2026-12-14T18:33:00+00:00"
    assert _rfc3339("20261315170002") is None
    assert _rfc3339("not a date") is None
    assert _rfc3339(None) is None
    assert _rfc3339("") is None


def test_artifact_count_counts_visible_files(tmp_path: Path) -> None:
    assert _artifact_count(None) is None
    assert _artifact_count(tmp_path / "missing") is None
    (tmp_path / "a.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".hidden").write_text("x", encoding="utf-8")
    assert _artifact_count(tmp_path) == "1"


# --------------------------------------------------------------------------- #
# Research mode harvest (default path, linker path, negative proofs)
# --------------------------------------------------------------------------- #


def _launch_research(
    h: Harness,
    *,
    title: str = "Compare cache stores",
    linker: bool = False,
    assignee: str | None = None,
    plan: bool = False,
    question: Any = None,
    clan: str | None = None,
) -> tuple[Request, str, str]:
    """Launch a swarm; a planning swarm is assigned to its planner.

    ``clan`` is the swarm's name, by default the older ``research.<id>``.
    """
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"research": True, "plan": plan}
    if linker:
        h.block["research"] = {"linker": True}
    with patch("bob_sase.enforcement.detect_research_swarm_macro", return_value=True):
        h.intake(advance=0)
        args = [
            f"{name}=true" for name, on in (("linker", linker), ("plan", plan)) if on
        ]
        recipe = (
            f"#research_swarm({', '.join(args)})\n" if args else "#research_swarm\n"
        )
        block = present_block(recipe)
        h.vault.add("bob.md", tagged(title, sase_block=block, question=question))
        h.intake()
        h.intake()
        h.draft_and_claim()
    req = h.ledger.requests(S.CLAIMED)[0]
    req = h.to_launching(req, acked=True)
    assert req.bead_id is not None
    clan = clan or f"research.{req.bead_id.replace('.', '_')}"
    lead = assignee or f"{clan}.{'plan' if plan else 'final'}"
    h.beads.set_status(req.bead_id, "in_progress", assignee=lead)
    return req, clan, lead


@pytest.mark.parametrize("named", ["research.bob-cli-1", "bob-cli-1", "km"])
def test_research_harvest_default_path_running_needs_you_and_verified_review(
    h: Harness, named: str
) -> None:
    req, clan, lead = _launch_research(h, clan=named)
    assert (clan, lead) == (named, f"{named}.final")
    assert req.bead_id is not None

    # Multiple researchers live; only lead is looked up -> no duplicate trip!
    h.agents.seed(f"{clan}.cdx", is_live=True)
    h.agents.seed(f"{clan}.cld", is_live=True)
    h.agents.seed(lead, is_live=True)
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(
            verdict="unknown",
            waiting=True,
            host="athena",
            model="claude/opus",
            launched_at="20261215170000",
        ),
        researchers={
            f"{clan}.cdx": HostCompletionRecord(verdict="running", host="athena"),
            f"{clan}.cld": HostCompletionRecord(verdict="running", host="athena"),
        },
    )
    h.harvest()
    assert h.ledger.active_trip() is None
    assert h.vault.note(req.bead_id) == ("running", "")
    assert h.request(req.bead_id).lead_agent == lead
    facts = h.vault.facts(req.bead_id)
    assert facts["host"] == "athena"
    assert facts["model"] == "claude/opus"
    assert facts["launched_at"] == "2026-12-15T22:00:00+00:00"
    assert "ended_at" not in facts

    # Pending gate on one researcher -> Needs you.
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="unknown", waiting=True, host="athena"),
        researchers={
            f"{clan}.cdx": HostCompletionRecord(verdict="needs_you"),
            f"{clan}.cld": HostCompletionRecord(verdict="running"),
        },
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", "waiting")

    # Lead settles with canonical explicit report cited in return_record -> Review!
    report = ResearchReportFacts(
        artifact_id="rep001",
        ref="file:explicit:rep001",
        label="research:202612/cache/cache.md",
        agent_name=lead,
    )
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(
            verdict="settled",
            outcome="completed",
            host="athena",
            model="claude/opus",
            launched_at="20261215170000",
            ended_at=1_766_000_000.0,
        ),
        researchers={
            f"{clan}.cdx": HostCompletionRecord(verdict="settled", outcome="completed"),
            f"{clan}.cld": HostCompletionRecord(verdict="settled", outcome="completed"),
        },
        canonical_report=report,
    )
    h.research_clan.seed_report(lead, report)
    h.beads.close_done(
        req.bead_id,
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Cache store tradeoffs documented",
            verify="Verified report artifact",
            evidence=("file:explicit:rep001", "research:202612/cache/cache.md"),
        ),
    )
    h.harvest()
    assert h.ledger.active_trip() is None
    assert h.request(req.bead_id).state is S.REVIEW
    assert h.request(req.bead_id).report_artifact == "file:explicit:rep001"
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.vault.claims[req.bead_id]["report_artifact"] == "file:explicit:rep001"
    assert h.vault.recorded(req.bead_id)["outcome"] == "done"


class _PlanningSwarm:
    """A launched ``#research_swarm(plan=true)`` and what the host says of it."""

    def __init__(
        self,
        h: Harness,
        tmp_path: Path,
        *,
        linker: bool = False,
        question: Any = None,
        clan: str | None = None,
    ) -> None:
        self.h = h
        self.runs = tmp_path / "runs"
        self.request, self.clan, self.owner = _launch_research(
            h, linker=linker, plan=True, question=question, clan=clan
        )
        assert self.request.bead_id is not None
        self.bead_id = self.request.bead_id
        assert self.request.planner_owned
        assert self.owner == f"{self.clan}.plan"

    def research(self, lead: str | None = "waiting", **members: Any) -> None:
        """Seed the clan. ``lead`` and members are verdicts or whole records."""

        def record(value: Any) -> HostCompletionRecord:
            if isinstance(value, HostCompletionRecord):
                return value
            if value == "waiting":
                return HostCompletionRecord(verdict="unknown", waiting=True)
            return HostCompletionRecord(verdict=value)

        linker = members.pop("linker", None)
        self.h.research_clan.seed_clan(
            self.clan,
            lead_name=f"{self.clan}.final",
            lead=None if lead is None else record(lead),
            linker_name=None if linker is None else f"{self.clan}.linker",
            linker=None if linker is None else record(linker),
            researchers={
                f"{self.clan}.{name}": record(value) for name, value in members.items()
            },
        )

    def planner_waits(
        self, marker: object, *, meta: dict[str, Any] | None = None
    ) -> None:
        """Park the planner's first turn on ``marker`` (its ``waiting.json``)."""
        artifacts = _meta(self.runs / "plan", **(meta or {}))
        text = marker if isinstance(marker, str) else json.dumps(marker)
        (artifacts / "waiting.json").write_text(text)
        self.h.agents.seed(self.owner, is_live=True, artifacts_dir=artifacts)
        self.h.host_completion.seed(
            self.owner, "unknown", waiting=True, latest_turn=self.owner
        )

    def waits_on_lead(self, **kwargs: Any) -> None:
        self.planner_waits({"waiting_for": [f"{self.clan}.final"]}, **kwargs)

    def planner(self, verdict: str, **fields: Any) -> None:
        artifacts = _meta(self.runs / "plan")
        (artifacts / "waiting.json").unlink(missing_ok=True)
        self.h.agents.seed(self.owner, is_live=True, artifacts_dir=artifacts)
        self.h.host_completion.seed(self.owner, verdict, **fields)

    def harvest(self) -> tuple[str, str] | None:
        self.h.harvest()
        assert self.h.ledger.active_trip() is None
        return self.note()

    def note(self) -> tuple[str, str] | None:
        return self.h.vault.note(self.bead_id)

    def state(self) -> LedgerState:
        return self.h.request(self.bead_id).state


@pytest.fixture
def swarm(h: Harness, tmp_path: Path, request: pytest.FixtureRequest) -> _PlanningSwarm:
    return _PlanningSwarm(h, tmp_path, clan=getattr(request, "param", None))


#: A swarm named after its bead, with an auto name, and as older ones are.
any_name = pytest.mark.parametrize("swarm", ["bob-cli-1", "km", None], indirect=True)


@any_name
def test_planning_swarm_follows_its_research_while_the_planner_waits(
    h: Harness, swarm: _PlanningSwarm
) -> None:
    # Before the planner appears, and once it parks on the lead.
    h.host_completion.miss(swarm.owner)
    for park in (lambda: None, swarm.waits_on_lead):
        park()
        swarm.research(
            HostCompletionRecord(verdict="unknown", waiting=True, model="claude/opus"),
            cdx="running",
            # Companions share the clan map, and none of them is research.
            plan="needs_you",
            image="failed",
            audio="needs_you",
            linker="failed",
        )
        assert swarm.harvest() == ("running", "")
        assert h.vault.facts(swarm.bead_id)["model"] == "claude/opus"
    assert h.request(swarm.bead_id).lead_agent == swarm.owner

    # The wait can also be pinned to the lead's artifacts instead of its name.
    swarm.planner_waits(
        {"waiting_for": [], "wait_for_artifacts": [{"name": f"{swarm.clan}.final"}]}
    )
    swarm.research("running", cdx="settled")
    assert swarm.harvest() == ("running", "")


def test_planning_swarm_research_question_publishes_only_its_own_notification(
    h: Harness, swarm: _PlanningSwarm
) -> None:
    h.block["gateway"] = {"gate_id": True}
    swarm.waits_on_lead()
    swarm.research(
        cdx=HostCompletionRecord(
            verdict="needs_you", pending_notification_id="n-researcher"
        ),
        image=HostCompletionRecord(verdict="needs_you", pending_notification_id="n-x"),
        linker=HostCompletionRecord(verdict="needs_you", pending_notification_id="n-y"),
    )
    assert swarm.harvest() == ("needs_you", "waiting")
    assert h.vault.claims[swarm.bead_id]["gate_id"] == "n-researcher"


@pytest.mark.parametrize(
    ("lead", "researcher", "reason"),
    [
        ("failed", "settled", "run failed"),
        ("finalizer_failed", "settled", REASON_FINALIZER),
        # A failed researcher keeps the lead, and so the planner, from starting.
        (None, "failed", "run failed"),
    ],
)
def test_planning_swarm_research_failure_fails_the_card(
    swarm: _PlanningSwarm, lead: str | None, researcher: str, reason: str
) -> None:
    swarm.waits_on_lead()
    swarm.research(lead, cdx=researcher)
    assert swarm.harvest() == ("failed", reason)
    assert swarm.state() is S.FAILED


def _attach_from_researcher(swarm: _PlanningSwarm) -> None:
    """A hand-launched swarm's first claim records the researcher's own run."""
    _stamp_attached(
        swarm.h,
        swarm.request,
        agent=swarm.owner,
        run="20261215170001",
        source="macro",
    )


def test_planning_swarm_early_claim_shows_research_before_the_planner_stamps_it(
    h: Harness, swarm: _PlanningSwarm
) -> None:
    _attach_from_researcher(swarm)
    swarm.waits_on_lead()  # no bead_id in its metadata yet
    swarm.research(cdx="running")
    assert swarm.harvest() == ("running", "")

    # Until it stamps the bead, its own progress proves nothing.
    swarm.research("settled", cdx="settled")
    swarm.planner("settled")
    h.beads.close_done(swarm.bead_id, return_record=DONE_RETURN)
    assert swarm.harvest() == ("running", "")
    assert swarm.state() is S.LAUNCHED

    # Once stamped, it is this generation's planner and its delivery counts.
    _meta(swarm.runs / "plan", bead_id=swarm.bead_id)
    assert swarm.harvest() == ("review", "")


@pytest.mark.parametrize("lead", [None, "unknown", "waiting", "running"])
@pytest.mark.parametrize(
    ("verdict", "fields", "note"),
    [
        ("unknown", {"waiting": True, "latest_turn": "{owner}--2"}, ("queued", "")),
        ("unknown", {"outcome": "gate_answered"}, ("queued", "")),
        (
            "unknown",
            {"outcome": "plan_committed"},
            ("declined", "plan committed without coder"),
        ),
        ("unknown", {"outcome": "monitored", "waiting": True}, ("queued", "")),
        ("unknown", {"outcome": "gated"}, None),
        ("running", {}, ("running", "")),
        ("failed", {}, ("failed", "run failed")),
    ],
)
def test_planning_swarm_takeover_never_reverts_to_research(
    h: Harness,
    swarm: _PlanningSwarm,
    lead: str | None,
    verdict: str,
    fields: dict[str, Any],
    note: tuple[str, str] | None,
) -> None:
    """An absent or unknown lead must not let a companion decide the note."""
    before = swarm.note()
    # Even the first turn's leftover wait marker does not undo a takeover.
    swarm.waits_on_lead()
    fields = {
        key: value.format(owner=swarm.owner) if isinstance(value, str) else value
        for key, value in fields.items()
    }
    h.host_completion.seed(swarm.owner, verdict, **fields)
    swarm.research(lead, cdx="failed", image="running")
    assert swarm.harvest() == (before if note is None else note)


@pytest.mark.parametrize(
    "marker",
    ["{not json", {"waiting_for": "research.x.final"}],
    ids=["unreadable", "names-nothing"],
)
def test_planning_swarm_writes_no_guess_when_the_wait_is_unclear(
    h: Harness, swarm: _PlanningSwarm, marker: object
) -> None:
    before = swarm.note()
    swarm.research(cdx="running")
    if isinstance(marker, str):
        swarm.planner_waits(marker)
        assert swarm.harvest() == before
    else:
        # A readable marker without the lead is a slot wait: the plan stage.
        swarm.planner_waits(marker)
        assert swarm.harvest() == ("queued", "")


@pytest.mark.parametrize("waiting", [False, True])
def test_planning_swarm_unknown_planner_alone_is_inconclusive(
    h: Harness, swarm: _PlanningSwarm, waiting: bool
) -> None:
    before = swarm.note()
    h.host_completion.seed(swarm.owner, "unknown", waiting=waiting)
    swarm.research(cdx="running")
    assert swarm.harvest() == before
    assert swarm.state() is S.LAUNCHED


def test_planning_swarm_publication_is_neither_failure_nor_review(
    h: Harness, tmp_path: Path
) -> None:
    """The observed bug: the linker's report closed out a task with no plan."""
    swarm = _PlanningSwarm(h, tmp_path, linker=True)
    swarm.waits_on_lead()
    swarm.research(cdx="running")
    assert swarm.harvest() == ("running", "")

    swarm.research("settled", cdx="settled", linker="settled")
    assert swarm.harvest() == ("queued", "")
    swarm.planner("running")
    assert swarm.harvest() == ("running", "")
    assert swarm.state() is S.LAUNCHED
    assert h.notifier.posts == []


@any_name
def test_planning_swarm_plan_gate_then_tale_delivery(
    h: Harness, swarm: _PlanningSwarm
) -> None:
    swarm.research("settled", cdx="settled")
    swarm.planner("needs_you", pending_gate_kind="plan")
    assert swarm.harvest() == ("needs_you", "plan approval")

    # The approved coder inherits the bead, returns, and closes it.
    h.beads.close_done(swarm.bead_id, return_record=DONE_RETURN)
    swarm.planner("settled", latest_turn=f"{swarm.owner}--3")
    assert swarm.harvest() == ("review", "")
    assert swarm.state() is S.REVIEW
    assert h.request(swarm.bead_id).report_artifact is None


def test_planning_swarm_pending_gate_survives_a_session_miss(
    h: Harness, swarm: _PlanningSwarm
) -> None:
    swarm.research(None, cdx="running")
    h.host_completion.miss(swarm.owner)
    h.agents.seed(
        swarm.owner,
        is_live=True,
        artifacts_dir=_meta(swarm.runs / "plan"),
        pending_gate=True,
    )
    assert swarm.harvest() == ("needs_you", "plan approval")


@pytest.mark.parametrize("stamped", [True, False])
def test_planning_swarm_child_epic_progress_then_delegated_close(
    h: Harness, swarm: _PlanningSwarm, stamped: bool
) -> None:
    """An epic is tracked even when the first claimer's run no longer matches."""
    if not stamped:
        _attach_from_researcher(swarm)
    swarm.planner("settled")
    swarm.research(None, cdx="failed")
    epic = _seed_plan_epic(h, swarm.request)
    phase = _seed_plan_phase(h, swarm.request, epic)
    h.host_completion.seed(phase.id, "running")
    assert swarm.harvest() == ("running", "")
    assert h.vault.claims[swarm.bead_id]["progress"] == "Epic · 0/1"

    phase.status = epic.status = "closed"
    phase.resolution = epic.resolution = "done"
    h.host_completion.seed(f"{epic.id}.land", "settled")
    h.beads.close_done(swarm.bead_id, return_record=DONE_RETURN)
    assert swarm.harvest() == ("review", "")
    assert h.vault.claims[swarm.bead_id]["progress"] == "Epic · 1/1"


def test_planning_swarm_no_plan_return_is_delivered_work(
    h: Harness, swarm: _PlanningSwarm
) -> None:
    """A report that says "do not build" is the result: Review, without a registry."""
    swarm.research("settled", cdx="settled")
    h.beads.close_done(
        swarm.bead_id,
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Do not build it: the cache already covers this",
            verify="Read the report",
            evidence=(
                "file:explicit:rep001",
                "research:202612/cache/cache__final.md",
            ),
        ),
    )
    swarm.planner("settled")
    assert swarm.harvest() == ("review", "")
    assert h.vault.recorded(swarm.bead_id)["outcome"] == "done"


@pytest.mark.parametrize("facts", [UNANSWERED, answered()])
def test_planning_swarm_question_is_judged_by_its_answer(
    h: Harness, tmp_path: Path, facts: Any
) -> None:
    swarm = _PlanningSwarm(h, tmp_path, question=UNANSWERED)
    _path, task = h.vault.resolve(swarm.request.anchor)
    task.question = facts
    swarm.research("settled", cdx="settled")
    h.beads.close_done(swarm.bead_id, return_record=THIN_RETURN)
    swarm.planner("settled")
    expected = (
        ("review", "") if facts["state"] == "answered" else ("failed", "no answer")
    )
    assert swarm.harvest() == expected


def test_planning_swarm_planner_without_a_return_fails(swarm: _PlanningSwarm) -> None:
    swarm.research("settled", cdx="settled", linker="settled")
    swarm.planner("settled")
    assert swarm.harvest() == ("failed", REASON_NO_RETURN)
    assert swarm.state() is S.FAILED


def test_a_planning_swarm_assigned_to_its_lead_keeps_the_research_mapping(
    h: Harness,
) -> None:
    """Launched before planners owned beads: the block plans, the lead owns."""
    req, clan, lead = _launch_research(h, plan=True, assignee="research.old.final")
    assert req.bead_id is not None and req.planner_owned
    assert (clan, lead) != ("research.old", "research.old.plan")
    report = ResearchReportFacts(
        artifact_id="rep001",
        ref="file:explicit:rep001",
        label="research:202612/cache/cache.md",
        agent_name=lead,
    )
    h.research_clan.seed_clan(
        "research.old",
        lead_name=lead,
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        researchers={"research.old.plan": HostCompletionRecord(verdict="settled")},
        canonical_report=report,
    )
    h.beads.close_done(
        req.bead_id,
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Documented",
            verify="Read it",
            evidence=(report.ref, report.label),
        ),
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.request(req.bead_id).report_artifact == report.ref
    assert h.request(req.bead_id).lead_agent == lead


def test_research_harvest_missing_or_draft_registration_fails_closed(
    h: Harness,
) -> None:
    req, clan, lead = _launch_research(h)
    assert req.bead_id is not None
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=ResearchReportFacts(
            artifact_id="draft01",
            ref="file:explicit:draft01",
            label="research:202612/cache/cache__final.md",
            agent_name=lead,
        ),
    )
    h.beads.close_done(
        req.bead_id,
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Forgot canonical create",
            verify="None",
            no_evidence="no canonical artifact",
        ),
    )
    h.harvest()
    # Must be Failed · report not registered, NEVER review or review_thin!
    assert h.request(req.bead_id).state is S.FAILED
    assert h.request(req.bead_id).reason == REASON_REPORT_NOT_REGISTERED
    assert h.request(req.bead_id).report_artifact is None
    assert h.vault.note(req.bead_id) == ("failed", REASON_REPORT_NOT_REGISTERED)
    assert "report_artifact" not in h.vault.claims[req.bead_id]
    assert len(h.notifier.posts) == 1


def test_research_harvest_linker_path_happy_and_wrong_owner_refusal(
    h: Harness,
) -> None:
    req, clan, lead = _launch_research(h, linker=True)
    assert req.bead_id is not None
    linker = f"{clan}.linker"

    # Lead finished __final.md (bead stays open); linker is now running -> Running!
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(
            verdict="settled",
            outcome="completed",
            host="athena",
            model="claude/opus",
            launched_at="20261215170000",
            ended_at=1_766_000_000.0,
        ),
        linker_name=linker,
        linker=HostCompletionRecord(verdict="running", host="athena"),
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("running", "")
    # Active linker must not stamp lead's ended_at onto a Running note.
    assert "ended_at" not in h.vault.facts(req.bead_id)

    # Now linker settles with its own separate canonical explicit registration.
    linker_report = ResearchReportFacts(
        artifact_id="link001",
        ref="file:explicit:link001",
        label="research:202612/cache/cache.md",
        agent_name=linker,
    )
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(
            verdict="settled",
            outcome="completed",
            host="athena",
            model="claude/opus",
            launched_at="20261215170000",
        ),
        linker_name=linker,
        linker=HostCompletionRecord(
            verdict="settled",
            outcome="completed",
            host="athena",
            ended_at=1_766_000_600.0,
        ),
        canonical_report=linker_report,
    )
    h.research_clan.seed_report(linker, linker_report)
    h.beads.close_done(
        req.bead_id,
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Linked canonical report published",
            verify="Checked wikilinks",
            evidence=("file:explicit:link001", "research:202612/cache/cache.md"),
        ),
    )
    h.harvest()
    assert h.request(req.bead_id).state is S.REVIEW
    assert h.request(req.bead_id).report_artifact == "file:explicit:link001"
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.vault.claims[req.bead_id]["report_artifact"] == "file:explicit:link001"


def test_research_harvest_linker_citing_lead_artifact_fails_closed(h: Harness) -> None:
    req, clan, lead = _launch_research(h, linker=True)
    assert req.bead_id is not None
    linker = f"{clan}.linker"
    lead_only = ResearchReportFacts(
        artifact_id="lead99",
        ref="file:explicit:lead99",
        label="research:202612/cache/cache.md",
        agent_name=lead,
    )
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        linker_name=linker,
        linker=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=None,
    )
    h.research_clan.seed_report(linker, lead_only)
    h.beads.close_done(
        req.bead_id,
        return_record=BeadReturnFacts(
            outcome="done",
            summary="Tried to reuse lead artifact",
            evidence=("file:explicit:lead99", "research:202612/cache/cache.md"),
        ),
    )
    h.harvest()
    assert h.request(req.bead_id).state is S.FAILED
    assert h.request(req.bead_id).reason == REASON_REPORT_NOT_REGISTERED
    assert h.vault.note(req.bead_id) == ("failed", REASON_REPORT_NOT_REGISTERED)


def test_research_harvest_checking_on_unavailable_index_and_missing_support(
    h: Harness,
) -> None:
    req, _clan, _lead = _launch_research(h)
    assert req.bead_id is not None
    h.vault.set_note_state(req.bead_id, "running")
    h.ledger.annotate(req.request_id, expect=S.LAUNCHED, note_state="running")

    # Incomplete clan index -> Checking (refreshes observed_at, keeps running).
    h.research_clan.unavailable = True
    h.harvest()
    assert h.request(req.bead_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")
    assert "observed_at" in h.vault.facts(req.bead_id)

    # Missing research support helpers -> Checking (never falls back to epic 2).
    h.research_clan.unavailable = False
    h.research_support = ResearchSupport(lookup_clan=False, lookup_report=False)
    h.harvest()
    assert h.request(req.bead_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")


def _granted_research(h: Harness, *, bead_id: str) -> Request:
    """A swarm that may launch, on a bead and in a ledger that name no owner."""
    h.block["enforcement"] = {"enabled": True}
    h.block["modes"] = {"research": True}
    h.beads.relocate = bead_id
    h.intake(advance=0)
    h.vault.add(
        "bob.md",
        tagged(
            "Evaluate databases",
            sase_block=present_block("#research_swarm\n"),
        ),
    )
    h.intake()
    h.intake()
    h.draft_and_claim()
    req = h.ledger.requests(S.CLAIMED)[0]
    assert req.bead_id == bead_id and req.lead_agent is None
    h.admission.seed_grant(
        project=req.destination.key,
        bead_id=req.bead_id,
        request_id=req.request_id,
        generation=req.generation,
    )
    h.ledger.annotate(
        req.request_id,
        expect=S.CLAIMED,
        grant_state="granted",
        granted_at=h.clock.now,
    )
    return h.request(bead_id)


@pytest.mark.parametrize(
    ("bead_id", "clan"),
    [
        ("bob-cli-1", "bob-cli-1"),
        ("bob-cli-1", "research.bob-cli-1"),
        ("bob-cli-7.2", "bob-cli-7.2"),
        ("bob-cli-7.2", "research.bob-cli-7_2"),
    ],
)
def test_research_harvest_grant_proof_and_declined_via_tick(
    h: Harness, bead_id: str, clan: str
) -> None:
    req = _granted_research(h, bead_id=bead_id)
    assert req.bead_id is not None
    lead = f"{clan}.final"

    # Nothing but the live lead agent proves the launch.
    h.agents.seed(lead, is_live=True)
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="running", host="athena"),
    )
    h.harvest()
    assert h.request(req.bead_id).state is S.LAUNCHED
    assert h.request(req.bead_id).lead_agent == lead
    assert h.vault.note(req.bead_id) == ("running", "")

    # Declined return settles cleanly as Declined.
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
    )
    h.beads.close_done(req.bead_id, return_record=DECLINED_RETURN)
    h.harvest()
    assert h.request(req.bead_id).state is S.DECLINED
    assert h.vault.note(req.bead_id) == ("declined", "out of scope")

    # run_tick forwards research_clan and research_support cleanly.
    result = run_tick(
        h.config,
        bob=h.vault,
        directory=h.directory,
        beads=h.beads,
        gates=h.gates,
        launcher=h.launcher,
        agents=h.agents,
        notifier=h.notifier,
        host_completion=h.host_completion,
        research_clan=h.research_clan,
        research_support=h.research_support,
        admission=h.admission,
    )
    assert result.outcome in {"ok", "no_op"}


def test_a_guessed_swarm_owner_is_never_recorded(h: Harness) -> None:
    req = _granted_research(h, bead_id="bob-cli-7.2")
    h.harvest()
    waiting = h.ledger.request(req.request_id)
    assert waiting is not None and waiting.lead_agent is None
    assert waiting.state is S.CLAIMED and not waiting.acknowledged
    assert {"bob-cli-7.2.final", "research.bob-cli-7_2.final"} <= set(h.agents.finds)


@pytest.mark.parametrize("clan", ["bob-cli-7.2", "research.bob-cli-7_2"])
def test_a_launch_proven_by_the_second_look_records_its_owner(
    h: Harness, clan: str
) -> None:
    """The proc ended between two reads, and the lead showed up meanwhile."""
    req = _granted_research(h, bead_id="bob-cli-7.2")
    h.admission.seed_reservation(
        project=req.destination.key,
        request_id=req.request_id,
        bead_id="bob-cli-7.2",
        state="submitted",
        proc_id="proc-race",
        reserved_at=int(h.clock.now.timestamp()),
    )
    h.research_clan.seed_clan(clan, lead=HostCompletionRecord(verdict="running"))

    def finished(_project: str, _bead_id: str, _proc_id: str) -> str:
        h.agents.seed(f"{clan}.final", is_live=True)
        return "finished"

    with patch.object(h.admission, "launch_proc_status", finished):
        h.harvest()
    launched = h.ledger.request(req.request_id)
    assert launched is not None and launched.state is S.LAUNCHED
    assert launched.lead_agent == f"{clan}.final"
    assert h.vault.note("bob-cli-7.2") == ("running", "")


@pytest.mark.parametrize("clan", ["bob-cli-7.2", "research.bob-cli-7_2"])
@pytest.mark.parametrize("plan", [False, True])
def test_an_unrecorded_swarm_shows_its_research_under_either_name(
    h: Harness, clan: str, plan: bool
) -> None:
    h.beads.relocate = "bob-cli-7.2"
    _launch_research(h, plan=plan, clan=clan)
    h.beads.get("bob-cli-7.2").assignee = None
    owner = f"{clan}.{'plan' if plan else 'final'}"
    h.host_completion.miss("bob-cli-7.2.plan")
    h.research_clan.seed_clan(
        clan, researchers={f"{clan}.cdx": HostCompletionRecord(verdict="needs_you")}
    )
    h.harvest()
    assert h.vault.note("bob-cli-7.2") == ("needs_you", "waiting")
    assert h.request("bob-cli-7.2").lead_agent is None

    h.agents.seed(owner, is_live=True)
    h.harvest()
    assert h.request("bob-cli-7.2").lead_agent == owner


# --------------------------------------------------------------------------- #
# Gateway gate_id harvest
# --------------------------------------------------------------------------- #


def test_harvest_omits_gate_id_when_gateway_is_off(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id, "needs_you", pending_notification_id="n-direct-1"
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert "gate_id" not in h.vault.claims[req.bead_id]


def test_harvest_publishes_direct_pending_notification_id(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id, "needs_you", pending_notification_id="n-direct-1"
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert h.vault.claims[req.bead_id]["gate_id"] == "n-direct-1"
    assert h.request(req.bead_id).note_gate_id == "n-direct-1"


def test_harvest_clears_gate_id_when_leaving_needs_you(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id, "needs_you", pending_notification_id="n-direct-1"
    )
    h.harvest()
    assert h.vault.claims[req.bead_id]["gate_id"] == "n-direct-1"

    h.host_completion.seed(req.bead_id, "running", host="athena")
    h.harvest()
    assert h.vault.note(req.bead_id) == ("running", "")
    assert "gate_id" not in h.vault.claims[req.bead_id]
    assert h.request(req.bead_id).note_gate_id is None

    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed(req.bead_id, "settled", outcome="completed")
    h.harvest()
    assert h.vault.note(req.bead_id)[0] == "review"
    assert "gate_id" not in h.vault.claims[req.bead_id]


def test_harvest_clears_gate_id_on_failed(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id, "needs_you", pending_notification_id="n-direct-1"
    )
    h.harvest()
    h.host_completion.seed(req.bead_id, "failed", outcome="timeout")
    h.harvest()
    assert h.vault.note(req.bead_id)[0] == "failed"
    assert "gate_id" not in h.vault.claims[req.bead_id]


def test_harvest_omits_gate_id_when_capabilities_are_missing(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    h.gateway_support = GatewaySupport(bob_gate_id=False, pending_gate=False)
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id, "needs_you", pending_notification_id="n-direct-1"
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert "gate_id" not in h.vault.claims[req.bead_id]


def test_harvest_probes_bob_when_gateway_support_is_not_injected(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    h.gateway_support = None
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id, "needs_you", pending_notification_id="n-direct-1"
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert "gate_id" not in h.vault.claims[req.bead_id]


def test_harvest_fails_closed_on_an_invalid_pending_notification_id(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id, "needs_you", pending_notification_id="https://gateway/n"
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert "gate_id" not in h.vault.claims[req.bead_id]


def test_harvest_uses_launch_gate_notification_id_when_waiting(
    h: Harness, tmp_path: Path
) -> None:
    h.block["gateway"] = {"gate_id": True}
    req = h.to_launching(h.claim("Water")[0], acked=True)
    h.ledger.annotate(
        req.request_id,
        expect=S.LAUNCHED,
        gate_notification_id="n-bob-launch-bob-cli-1",
    )
    h.agents.seed(
        req.bead_id,
        is_live=True,
        pending_gate=True,
        artifacts_dir=_meta(tmp_path / "run"),
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert h.vault.claims[req.bead_id]["gate_id"] == "n-bob-launch-bob-cli-1"


def test_harvest_publishes_plan_approval_notification_id(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    h.block["gateway"] = {"gate_id": True}
    h.host_completion.seed(
        request.bead_id, "needs_you", pending_notification_id="n-plan-gate"
    )
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "plan approval")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-plan-gate"


def test_direct_pending_gate_without_new_notification_clears_spent_id(
    h: Harness,
) -> None:
    h.block["gateway"] = {"gate_id": True}
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id, "needs_you", pending_notification_id="n-direct-old"
    )
    h.harvest()
    assert h.vault.claims[req.bead_id]["gate_id"] == "n-direct-old"

    h.host_completion.seed(req.bead_id, "needs_you", pending_gate_kind="question")
    h.harvest()

    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert "gate_id" not in h.vault.claims[req.bead_id]
    assert h.request(req.bead_id).note_gate_id is None


def test_direct_post_answer_wait_clears_approval_without_mode_upgrade(
    h: Harness,
) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "unknown", outcome="gate_answered")

    h.harvest()

    found = h.request(req.bead_id)
    assert found.mode == "direct"
    assert found.state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("queued", "")


def test_direct_commit_only_is_declined_without_child(h: Harness) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "unknown", outcome="plan_committed")

    h.harvest()

    found = h.request(req.bead_id)
    assert found.mode == "direct"
    assert found.state is S.DECLINED
    assert h.vault.note(req.bead_id) == (
        "declined",
        "plan committed without coder",
    )


def test_direct_handoff_with_child_upgrades_and_maps_queue(h: Harness) -> None:
    h.block["modes"] = {"plan": True}
    req = _enforced(h)
    epic = _seed_plan_epic(h, req)
    _seed_plan_phase(h, req, epic, status="ready")
    h.host_completion.seed(req.bead_id, "unknown", outcome="monitored")

    h.harvest()

    found = h.request(req.bead_id)
    assert found.mode == "plan"
    assert found.state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("queued", "")
    assert h.vault.claims[req.bead_id]["progress"] == "Epic · 0/1"


def test_direct_failed_launch_with_child_is_mapped_from_child_first(h: Harness) -> None:
    h.block["modes"] = {"plan": True}
    req = _enforced(h)
    epic = _seed_plan_epic(h, req)
    phase = _seed_plan_phase(h, req, epic)
    h.host_completion.seed(req.bead_id, "failed", outcome="followup_failed")
    h.host_completion.seed(phase.id, "running")
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)

    h.harvest()

    found = h.request(req.bead_id)
    assert found.mode == "plan"
    assert found.state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")


def test_direct_failed_launch_with_unstarted_child_reports_failure(h: Harness) -> None:
    h.block["modes"] = {"plan": True}
    req = _enforced(h)
    epic = _seed_plan_epic(h, req)
    _seed_plan_phase(h, req, epic, status="ready")
    h.host_completion.seed(req.bead_id, "failed", outcome="followup_failed")

    h.harvest()

    found = h.request(req.bead_id)
    assert found.mode == "plan"
    assert found.state is S.FAILED
    assert h.vault.note(req.bead_id) == ("failed", "followup failed")


def test_terminal_direct_write_failure_is_retried_before_ledger_close(
    h: Harness,
) -> None:
    req = _enforced(h)
    h.host_completion.seed(req.bead_id, "failed", outcome="failed")
    h.vault.fail_next["update"] = "transient"

    h.harvest()
    assert h.request(req.bead_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("claimed", "")

    h.harvest()
    assert h.request(req.bead_id).state is S.FAILED
    assert h.vault.note(req.bead_id) == ("failed", "run failed")


def test_harvest_publishes_unique_plan_phase_notification_id(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    h.block["gateway"] = {"gate_id": True}
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "needs_you", pending_notification_id="n-phase-1")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-phase-1"


def test_harvest_publishes_shared_plan_phase_notification_id(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    h.block["gateway"] = {"gate_id": True}
    epic = _seed_plan_epic(h, request)
    first = _seed_plan_phase(h, request, epic)
    second = _seed_plan_phase(h, request, epic, ident="2")
    h.host_completion.seed(first.id, "needs_you", pending_notification_id="n-shared")
    h.host_completion.seed(second.id, "needs_you", pending_notification_id="n-shared")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-shared"


def test_harvest_fails_closed_when_plan_phase_notification_ids_differ(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    h.block["gateway"] = {"gate_id": True}
    epic = _seed_plan_epic(h, request)
    first = _seed_plan_phase(h, request, epic)
    second = _seed_plan_phase(h, request, epic, ident="2")
    h.host_completion.seed(first.id, "needs_you", pending_notification_id="n-phase-1")
    h.host_completion.seed(second.id, "needs_you", pending_notification_id="n-phase-2")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert "gate_id" not in h.vault.claims[request.bead_id]


def test_harvest_publishes_unique_research_clan_notification_id(h: Harness) -> None:
    req, clan, lead = _launch_research(h)
    h.block["gateway"] = {"gate_id": True}
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="unknown", waiting=True),
        researchers={
            f"{clan}.cdx": HostCompletionRecord(
                verdict="needs_you", pending_notification_id="n-researcher"
            ),
            f"{clan}.cld": HostCompletionRecord(verdict="running"),
        },
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[req.bead_id]["gate_id"] == "n-researcher"


def test_harvest_fails_closed_when_research_notification_ids_differ(
    h: Harness,
) -> None:
    req, clan, lead = _launch_research(h)
    h.block["gateway"] = {"gate_id": True}
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="unknown", waiting=True),
        researchers={
            f"{clan}.cdx": HostCompletionRecord(
                verdict="needs_you", pending_notification_id="n-a"
            ),
            f"{clan}.cld": HostCompletionRecord(
                verdict="needs_you", pending_notification_id="n-b"
            ),
        },
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", "waiting")
    assert "gate_id" not in h.vault.claims[req.bead_id]


def test_harvest_tolerates_older_dispatch_update_without_gate_id(h: Harness) -> None:
    h.block["gateway"] = {"gate_id": True}
    req = _enforced(h)
    h.host_completion.seed(
        req.bead_id, "needs_you", pending_notification_id="n-direct-1"
    )
    original = h.vault.dispatch_update

    def older(**kwargs: object) -> object:
        if "gate_id" in kwargs:
            raise TypeError("unexpected keyword argument 'gate_id'")
        return original(**kwargs)

    h.vault.dispatch_update = older  # type: ignore[method-assign]
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", WAITING_REASON)
    assert "gate_id" not in h.vault.claims[req.bead_id]


# --------------------------------------------------------------------------- #
# Attached workers: worker_agent / worker_run, direct->plan, skill linker
# --------------------------------------------------------------------------- #


def test_worker_identity_matches_run_or_bound_bead(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    assert req.bead_id is not None
    assert _worker_agent_for(req) == req.bead_id
    assert agent_matches_generation(req, None)

    original = _meta(tmp_path / "20261215170000")
    later = _meta(tmp_path / "20261215180000", bead_id=req.bead_id)
    attached = _stamp_attached(h, req, agent="1o3", run=original.name)
    assert _worker_agent_for(attached) == "1o3"

    same_run = NamedAgentRecord(
        name="1o3", artifacts_dir=original, is_done=False, outcome=None, is_live=True
    )
    later_turn = NamedAgentRecord(
        name="1o3--2", artifacts_dir=later, is_done=False, outcome=None, is_live=True
    )
    spoof_dir = _meta(tmp_path / "20261216000000", bead_id="other-bead")
    spoof = NamedAgentRecord(
        name="1o3", artifacts_dir=spoof_dir, is_done=False, outcome=None, is_live=True
    )
    missing = NamedAgentRecord(
        name="1o3", artifacts_dir=None, is_done=False, outcome=None, is_live=True
    )
    assert agent_matches_generation(attached, same_run)
    assert agent_matches_generation(attached, later_turn)
    assert not agent_matches_generation(attached, spoof)
    assert not agent_matches_generation(attached, None)
    assert not agent_matches_generation(attached, missing)


def test_attached_live_worker_writes_running(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    arts = _meta(tmp_path / "20261215170000")
    req = _stamp_attached(h, req, agent="1o3", run=arts.name)
    h.agents.seed("1o3", is_live=True, artifacts_dir=arts)
    h.harvest()
    assert h.vault.note(req.bead_id) == ("running", "")
    assert "1o3" in h.agents.finds
    assert req.bead_id not in h.agents.finds


def test_attached_enforced_settled_review_uses_worker_agent(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    arts = _meta(tmp_path / "20261215170000", bead_id=req.bead_id)
    req = _stamp_attached(h, req, agent="worker-1", run=arts.name)
    h.agents.seed("worker-1", is_done=True, artifacts_dir=arts)
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed("worker-1", "settled", outcome="completed")
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")


def test_attached_enforced_failed_uses_worker_agent(h: Harness, tmp_path: Path) -> None:
    req = _enforced(h)
    arts = _meta(tmp_path / "20261215170000", bead_id=req.bead_id)
    req = _stamp_attached(h, req, agent="worker-1", run=arts.name)
    h.agents.seed("worker-1", artifacts_dir=arts)
    h.host_completion.seed("worker-1", "failed", outcome="timeout")
    h.harvest()
    assert h.vault.note(req.bead_id) == ("failed", "plan timed out")
    assert h._req(req.request_id).state is S.FAILED


def test_attached_multi_turn_session_matches_bound_bead(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    later = _meta(tmp_path / "20261215180000", bead_id=req.bead_id)
    req = _stamp_attached(h, req, agent="1o3", run="20261215170000")
    h.agents.seed("1o3", is_done=True, artifacts_dir=later)
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed("1o3", "settled", outcome="completed")
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")


def test_attached_recycled_short_name_stays_checking(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    spoof = _meta(tmp_path / "20261216000000", bead_id="other-bead")
    req = _stamp_attached(h, req, agent="1o3", run="20261215170000")
    h.agents.seed("1o3", is_live=True, artifacts_dir=spoof)
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed("1o3", "settled", outcome="completed")
    h.vault.set_note_state(req.bead_id, "running")
    h.ledger.annotate(req.request_id, expect=S.LAUNCHED, note_state="running")
    h.vault.claims[req.bead_id]["facts"] = {"observed_at": "2026-12-15T17:00:00+00:00"}
    before_writes = len(h.vault.writes())
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")
    assert h.vault.facts(req.bead_id)["observed_at"] == "2026-12-15T17:00:00+00:00"
    h.clock.advance(seconds=60)
    h.harvest()
    assert h.vault.facts(req.bead_id)["observed_at"] == "2026-12-15T17:00:00+00:00"
    assert len(h.vault.writes()) == before_writes


def test_attached_recycled_name_does_not_write_running(
    h: Harness, tmp_path: Path
) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    spoof = _meta(tmp_path / "other-run", bead_id="nope")
    req = _stamp_attached(h, req, agent="1o3", run="orig-run")
    h.agents.seed("1o3", is_live=True, artifacts_dir=spoof)
    h.vault.set_note_state(req.bead_id, "claimed")
    h.ledger.annotate(req.request_id, expect=S.LAUNCHED, note_state="claimed")
    h.harvest()
    assert h.vault.note(req.bead_id) == ("claimed", "")
    assert h._req(req.request_id).state is S.LAUNCHED


def test_attached_plan_lookup_uses_worker_agent(h: Harness, tmp_path: Path) -> None:
    req = h.to_launching(h.claim_plan(), acked=True)
    arts = _meta(tmp_path / "20261215170000", bead_id=req.bead_id)
    req = _stamp_attached(h, req, agent="planner-1", run=arts.name)
    h.agents.seed("planner-1", is_live=True, artifacts_dir=arts)
    h.host_completion.seed("planner-1", "running")
    h.harvest()
    assert h.vault.note(req.bead_id) == ("running", "")
    assert req.bead_id not in h.host_completion.records


def test_direct_to_plan_escalation_maps_epic_progress_then_review(h: Harness) -> None:
    req = _enforced(h)
    h.block["modes"] = {"plan": True}
    h.beads.set_status(req.bead_id, "in_progress")
    epic = _seed_plan_epic(h, req)
    phase = _seed_plan_phase(h, req, epic)
    h.host_completion.seed(req.bead_id, "settled")
    h.host_completion.seed(phase.id, "running")
    h.harvest()
    upgraded = h._req(req.request_id)
    assert upgraded.mode == "plan"
    assert upgraded.state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")
    assert h.vault.claims[req.bead_id]["progress"] == "Epic · 0/1"

    h.beads.get(epic.id).status = "closed"
    h.beads.get(epic.id).resolution = "done"
    h.beads.get(phase.id).status = "closed"
    h.beads.get(phase.id).resolution = "done"
    h.host_completion.seed(f"{epic.id}.land", "settled", outcome="completed")
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.vault.claims[req.bead_id]["progress"] == "Epic · 1/1"


def test_direct_open_bead_without_child_plan_still_fails(h: Harness) -> None:
    req = _enforced(h)
    h.block["modes"] = {"plan": True}
    h.beads.set_status(req.bead_id, "in_progress")
    h.host_completion.seed(req.bead_id, "settled")
    h.harvest()
    assert h._req(req.request_id).mode == "direct"
    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(req.bead_id) == ("failed", REASON_NO_RETURN)


def test_direct_child_plan_does_not_upgrade_when_plan_mode_is_off(h: Harness) -> None:
    req = _enforced(h)
    _seed_plan_epic(h, req)
    h.beads.set_status(req.bead_id, "in_progress")
    h.host_completion.seed(req.bead_id, "settled")
    h.harvest()
    assert h._req(req.request_id).mode == "direct"
    assert h._req(req.request_id).state is S.FAILED


def test_direct_plan_escalation_skips_when_issue_tree_fails(h: Harness) -> None:
    req = _enforced(h)
    h.block["modes"] = {"plan": True}
    h.beads.set_status(req.bead_id, "in_progress")
    _seed_plan_epic(h, req)
    h.beads.fail_list.add(req.destination.key)
    h.host_completion.seed(req.bead_id, "settled")
    h.harvest()
    assert h._req(req.request_id).mode == "direct"
    assert h._req(req.request_id).state is S.FAILED


def test_direct_plan_escalation_skips_invalid_issue_tree(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = _enforced(h)
    h.block["modes"] = {"plan": True}
    h.beads.set_status(req.bead_id, "in_progress")
    monkeypatch.setattr(h.beads, "issue_tree", lambda _project: [{"id": 1}])
    h.host_completion.seed(req.bead_id, "settled")
    h.harvest()
    assert h._req(req.request_id).mode == "direct"
    assert h._req(req.request_id).state is S.FAILED


def test_direct_plan_escalation_skips_upgrade_mode_error(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = _enforced(h)
    h.block["modes"] = {"plan": True}
    h.beads.set_status(req.bead_id, "in_progress")
    _seed_plan_epic(h, req)
    h.host_completion.seed(req.bead_id, "settled")

    def _boom(*_args: object, **_kwargs: object) -> Request:
        raise IllegalTransitionError("only direct -> plan is allowed")

    monkeypatch.setattr(h.ledger, "upgrade_mode", _boom)
    h.harvest()
    assert h._req(req.request_id).mode == "direct"
    assert h._req(req.request_id).state is S.FAILED


def test_skill_claimed_linker_completes_verified_report(h: Harness) -> None:
    req, clan, lead = _launch_research(h, linker=True)
    assert req.bead_id is not None
    req = _stamp_attached(h, req, agent=lead, run="20261215170000", source="skill")
    linker = f"{clan}.linker"
    report = ResearchReportFacts(
        artifact_id="link001",
        ref="file:explicit:link001",
        label="research:202612/cache/cache.md",
        agent_name=f"{linker}--2",
    )
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        linker_name=linker,
        linker=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=report,
    )
    h.research_clan.seed_report(linker, report)
    h.beads.get(req.bead_id).return_record = BeadReturnFacts(
        outcome="done",
        summary="Lead recorded the final",
        verify="See linker",
        evidence=("file:explicit:lead99",),
    )
    h.harvest()
    closed = h.beads.get(req.bead_id)
    assert closed.status == "closed" and closed.resolution == "done"
    assert closed.return_record is not None
    assert "file:explicit:link001" in closed.return_record.evidence
    assert "research:202612/cache/cache.md" in closed.return_record.evidence
    assert h.request(req.bead_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.request(req.bead_id).report_artifact == "file:explicit:link001"
    assert ("complete_research", req.destination.key, req.bead_id) in h.beads.ops


def test_skill_claimed_linker_question_waits_for_its_answer(h: Harness) -> None:
    req, clan, lead = _launch_research(h, linker=True, question=UNANSWERED)
    assert req.bead_id is not None
    req = _stamp_attached(h, req, agent=lead, run="20261215170000", source="skill")
    linker = f"{clan}.linker"
    report = ResearchReportFacts(
        artifact_id="link001",
        ref="file:explicit:link001",
        label="research:202612/cache/cache.md",
        agent_name=linker,
    )
    settled = HostCompletionRecord(verdict="settled", outcome="completed")
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=settled,
        linker_name=linker,
        linker=settled,
        canonical_report=report,
    )
    h.research_clan.seed_report(linker, report)
    h.beads.hold_for_answer(req.bead_id, return_record=DONE_RETURN)
    completed = ("complete_research", req.destination.key, req.bead_id)

    h.harvest()
    held = h.beads.get(req.bead_id)
    assert held.status == "in_progress"
    assert held.return_record is not None
    assert {report.ref, report.label} <= set(held.return_record.evidence)
    assert h.vault.note(req.bead_id) == ("failed", "no answer")

    _path, task = h.vault.resolve(req.anchor)
    task.question = answered()
    h.harvest()
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.request(req.bead_id).report_artifact == report.ref
    assert h.beads.ops.count(completed) == 1
    assert h.ledger.active_trip() is None


def test_skill_claimed_linker_missing_report_fails_closed(h: Harness) -> None:
    req, clan, lead = _launch_research(h, linker=True)
    assert req.bead_id is not None
    req = _stamp_attached(h, req, agent=lead, run="20261215170000", source="skill")
    linker = f"{clan}.linker"
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        linker_name=linker,
        linker=HostCompletionRecord(verdict="settled", outcome="completed"),
    )
    h.beads.get(req.bead_id).return_record = BeadReturnFacts(
        outcome="done",
        summary="Lead finished",
        verify="No linker report",
        evidence=("file:explicit:lead99",),
    )
    h.harvest()
    assert h.request(req.bead_id).state is S.FAILED
    assert h.request(req.bead_id).reason == REASON_REPORT_NOT_REGISTERED
    assert h.beads.get(req.bead_id).status == "in_progress"
    assert h.vault.note(req.bead_id) == ("failed", REASON_REPORT_NOT_REGISTERED)


def test_skill_claimed_linker_complete_error_stays_checking(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    req, clan, lead = _launch_research(h, linker=True)
    assert req.bead_id is not None
    req = _stamp_attached(h, req, agent=lead, run="20261215170000", source="skill")
    linker = f"{clan}.linker"
    report = ResearchReportFacts(
        artifact_id="link001",
        ref="file:explicit:link001",
        label="research:202612/cache/cache.md",
        agent_name=linker,
    )
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        linker_name=linker,
        linker=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=report,
    )
    h.research_clan.seed_report(linker, report)
    h.beads.get(req.bead_id).return_record = BeadReturnFacts(
        outcome="done",
        summary="Lead recorded the final",
        verify="See linker",
        evidence=("file:explicit:lead99",),
    )
    h.vault.set_note_state(req.bead_id, "running")
    h.ledger.annotate(req.request_id, expect=S.LAUNCHED, note_state="running")

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise SaseApiError("bead_complete_research")

    monkeypatch.setattr(h.beads, "complete_verified_research", _boom)
    h.harvest()
    assert h.request(req.bead_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")
    assert h.beads.get(req.bead_id).status == "in_progress"


def test_grant_backed_running_ages_instead_of_a_false_heartbeat(h: Harness) -> None:
    """A grant-backed Running note writes nothing when facts go missing."""
    from bob_sase.harvest import (
        _admission_proc_status,
        _parse_reserved_at,
        _reservation_age_seconds,
    )

    # Helpers stay on the safe path for invalid input and older hosts.
    assert _parse_reserved_at(None) is None
    assert _parse_reserved_at("bad") is None
    assert _parse_reserved_at(True) is None
    assert _parse_reserved_at(0) is None
    assert _parse_reserved_at(-5) is None
    assert _parse_reserved_at(float("nan")) is None
    assert _parse_reserved_at(object()) is None
    assert _parse_reserved_at(1700000000) == 1700000000
    assert _parse_reserved_at(1700000000.5) == 1700000000
    assert _parse_reserved_at("1700000000") == 1700000000
    assert _admission_proc_status(None, "p", "b", "proc") == "unavailable"

    class _Old:
        pass

    class _Broken:
        def launch_proc_status(self, p: str, b: str, proc: str) -> str:
            raise RuntimeError("offline")

    class _Weird:
        def launch_proc_status(self, p: str, b: str, proc: str) -> str:
            return "bogus"

    assert _admission_proc_status(_Old(), "p", "b", "proc") == "unavailable"
    assert _admission_proc_status(_Broken(), "p", "b", "proc") == "unavailable"
    assert _admission_proc_status(_Weird(), "p", "b", "proc") == "unavailable"
    assert _reservation_age_seconds({"reserved_at": "bad"}, 1700000060) is None
    assert _reservation_age_seconds({"reserved_at": 1700000000}, 0) is None

    req = _enforced(h)
    h.ledger.annotate(req.request_id, expect=S.LAUNCHED, grant_state="granted")
    h.ledger.annotate(req.request_id, expect=S.LAUNCHED, note_state="running")
    h.vault.set_note_state(req.bead_id, "running")
    before = dict(h.vault.facts(req.bead_id))
    h.host_completion.miss(req.bead_id)
    h.harvest()
    # No false heartbeat: the real timestamp ages instead of renewing.
    assert h.vault.note(req.bead_id) == ("running", "")
    assert h.vault.facts(req.bead_id) == before


def test_grant_backed_plan_repairs_a_stale_hold_to_queued(h: Harness) -> None:
    """An approved plan with a stale held note clears to Queued, not Running."""
    req = h.claim_plan()
    h.ledger.annotate(req.request_id, expect=S.CLAIMED, grant_state="granted")
    h.ledger.annotate(
        req.request_id, expect=S.CLAIMED, note_state="held", note_reason=UNPROVEN
    )
    h.vault.set_note_state(req.bead_id, "held", UNPROVEN)
    h.admission.seed_reservation(
        project="gh_bobs-org__bob-cli",
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        state="submitted",
        proc_id="proc-plan-1",
        reserved_at=int(h.clock.now.timestamp()),
    )
    h.admission.seed_proc_status("proc-plan-1", "active")
    h.harvest()
    repaired = h._req(req.request_id)
    assert repaired.note_state == "queued"
    assert h.vault.note(req.bead_id or "") == ("queued", "")
    assert h.launcher.submits == []


def test_verified_skill_linker_report_filters_owner_and_label() -> None:
    linker = "research.x.linker"
    owned = ResearchReportFacts(
        artifact_id="ok",
        ref="file:explicit:ok",
        label="research:202612/cache/cache.md",
        agent_name=linker,
    )
    wrong_owner = ResearchReportFacts(
        artifact_id="lead",
        ref="file:explicit:lead",
        label="research:202612/cache/cache.md",
        agent_name="research.x.final",
    )
    bad_ref = ResearchReportFacts(
        artifact_id="draft",
        ref="file:implicit:draft",
        label="research:202612/cache/cache.md",
        agent_name=linker,
    )
    bad_label = ResearchReportFacts(
        artifact_id="final",
        ref="file:explicit:final",
        label="research:202612/cache/cache__final.md",
        agent_name=linker,
    )
    clan = FakeResearchClan().seed_clan(
        "research.x",
        lead_name="research.x.final",
        canonical_report=wrong_owner,
    )
    found = _verified_skill_linker_report(clan, (bad_ref, bad_label, owned), linker)
    assert found == owned
    assert _verified_skill_linker_report(None, (wrong_owner, bad_ref), linker) is None


# --------------------------------------------------------------------------- #
# sase-21g.4.2 harvest repairs: session priority, fallback IDs, first gaps
# --------------------------------------------------------------------------- #


def test_plan_gate_answered_with_stale_live_record_is_queued_not_running(
    h: Harness, tmp_path: Path
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    arts = _meta(tmp_path / "run")
    h.agents.seed(request.bead_id, is_live=True, artifacts_dir=arts)
    h.host_completion.seed(request.bead_id, "unknown", outcome="gate_answered")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("queued", "")
    facts = h.vault.facts(request.bead_id)
    assert "ended_at" not in facts
    assert "host_outcome" not in facts
    observed = facts["observed_at"]
    h.clock.advance(seconds=10)
    h.harvest()
    assert h.vault.facts(request.bead_id)["observed_at"] == observed


def test_enforced_gate_answered_with_stale_live_record_is_queued(h: Harness) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.agents.seed(req.bead_id, is_live=True)
    h.host_completion.seed(req.bead_id, "unknown", outcome="gate_answered")
    h.harvest()
    assert h.vault.note(req.bead_id) == ("queued", "")
    assert h.request(req.bead_id).state is S.LAUNCHED


def test_plan_marker_fallback_clears_spent_launch_id(
    h: Harness, tmp_path: Path
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    h.ledger.annotate(
        request.request_id,
        expect=S.LAUNCHED,
        gate_notification_id="n-spent-launch",
    )
    arts = _meta(tmp_path / "run")
    (arts / "pending_question.json").write_text("{}", encoding="utf-8")
    h.agents.seed(request.bead_id, is_live=True, pending_gate=True, artifacts_dir=arts)
    h.host_completion.miss(request.bead_id)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert "gate_id" not in h.vault.claims[request.bead_id]
    assert h.request(request.bead_id).note_gate_id is None


def test_enforced_marker_fallback_clears_spent_launch_id(
    h: Harness, tmp_path: Path
) -> None:
    h.block["gateway"] = {"gate_id": True}
    req = _enforced(h)
    assert req.bead_id is not None
    h.ledger.annotate(
        req.request_id, expect=S.LAUNCHED, gate_notification_id="n-spent-launch"
    )
    arts = _meta(tmp_path / "run")
    (arts / "pending_question.json").write_text("{}", encoding="utf-8")
    h.agents.seed(req.bead_id, is_live=True, pending_gate=True, artifacts_dir=arts)
    h.host_completion.miss(req.bead_id)
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", "waiting")
    assert "gate_id" not in h.vault.claims[req.bead_id]


def test_enforced_direct_plan_gate_keeps_direct_mode_with_plan_reason(
    h: Harness,
) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(
        req.bead_id,
        "needs_you",
        pending_gate_kind="plan",
        pending_notification_id="n-plan-direct",
    )
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", "plan approval")
    assert h.request(req.bead_id).mode == "direct"


def test_enforced_direct_ordinary_question_stays_waiting(h: Harness) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(req.bead_id, "needs_you", pending_gate_kind="question")
    h.harvest()
    assert h.vault.note(req.bead_id) == ("needs_you", "waiting")
    assert h.request(req.bead_id).mode == "direct"


def test_first_child_observation_after_running_parent_is_queued_with_progress(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(request.bead_id, "running")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("running", "")
    epic = _seed_plan_epic(h, request)
    _seed_plan_phase(h, request, epic, status="ready")
    h.host_completion.miss(f"{epic.id}.1")
    h.host_completion.miss(f"{epic.id}.land")
    h.host_completion.seed(request.bead_id, "unknown", outcome="gate_answered")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("queued", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"


def test_first_child_observation_after_parent_failure_is_failed_with_progress(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.host_completion.seed(request.bead_id, "running")
    h.harvest()
    epic = _seed_plan_epic(h, request)
    _seed_plan_phase(h, request, epic, status="ready")
    h.host_completion.miss(f"{epic.id}.1")
    h.host_completion.miss(f"{epic.id}.land")
    h.host_completion.seed(request.bead_id, "failed", outcome="followup_failed")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("failed", "followup failed")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"


def test_open_child_question_survives_missing_lookup(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "needs_you", pending_notification_id="n-phase-1")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    observed = h.vault.facts(request.bead_id)["observed_at"]
    writes = len(h.vault.writes())
    h.host_completion.miss(phase.id)
    h.host_completion.miss(f"{epic.id}.land")
    h.host_completion.miss(request.bead_id)
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-phase-1"
    assert h.vault.facts(request.bead_id)["observed_at"] == observed
    assert len(h.vault.writes()) == writes


def test_closed_child_land_question_survives_bare_unknown(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    land_name = f"{epic.id}.land"
    h.host_completion.seed(land_name, "needs_you", pending_notification_id="n-land-1")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    observed = h.vault.facts(request.bead_id)["observed_at"]
    writes = len(h.vault.writes())
    h.host_completion.seed(land_name, "unknown")
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-land-1"
    assert h.vault.facts(request.bead_id)["observed_at"] == observed
    assert len(h.vault.writes()) == writes


def test_open_child_question_survives_inconclusive_poll_with_monitored_parent(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(
        request.bead_id, "unknown", waiting=True, outcome="monitored"
    )
    h.host_completion.seed(f"{epic.id}.land", "unknown", waiting=True)
    h.host_completion.seed(phase.id, "needs_you")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"
    observed = h.vault.facts(request.bead_id)["observed_at"]
    writes = len(h.vault.writes())

    # Inconclusive phase poll must retain needs_you even with gateway off,
    # an idle lander waiting on unfinished phases, and a monitored parent.
    h.host_completion.seed(phase.id, "unknown")
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.facts(request.bead_id)["observed_at"] == observed
    assert len(h.vault.writes()) == writes

    # Answering the phase question (gate_answered) transitions to queued.
    h.host_completion.seed(phase.id, "unknown", outcome="gate_answered")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("queued", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"


def test_closed_child_land_question_survives_bare_unknown_without_gateway(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    land_name = f"{epic.id}.land"
    h.host_completion.seed(land_name, "needs_you")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    observed = h.vault.facts(request.bead_id)["observed_at"]
    writes = len(h.vault.writes())
    h.host_completion.seed(land_name, "unknown")
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.facts(request.bead_id)["observed_at"] == observed
    assert len(h.vault.writes()) == writes


def test_direct_to_plan_escalation_survives_parent_closure(h: Harness) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.block["modes"] = {"plan": True}
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    epic = _seed_plan_epic(h, req)
    phase = _seed_plan_phase(h, req, epic)
    h.host_completion.seed(req.bead_id, "settled", outcome="completed")
    h.host_completion.seed(phase.id, "running")
    h.harvest()
    upgraded = h._req(req.request_id)
    assert upgraded.mode == "plan"
    assert h.vault.note(req.bead_id) == ("running", "")
    assert h.vault.claims[req.bead_id]["progress"] == "Epic · 0/1"


def test_cli_claimed_linker_completes_verified_report(h: Harness) -> None:
    req, clan, lead = _launch_research(h, linker=True)
    assert req.bead_id is not None
    req = _stamp_attached(h, req, agent=lead, run="20261215170000", source="cli")
    linker = f"{clan}.linker"
    report = ResearchReportFacts(
        artifact_id="cli001",
        ref="file:explicit:cli001",
        label="research:202612/cli-topic/cli-topic.md",
        agent_name=linker,
    )
    h.research_clan.seed_clan(
        clan,
        lead_name=lead,
        lead=HostCompletionRecord(verdict="settled", outcome="completed"),
        linker_name=linker,
        linker=HostCompletionRecord(verdict="settled", outcome="completed"),
        canonical_report=report,
    )
    h.research_clan.seed_report(linker, report)
    h.beads.get(req.bead_id).return_record = BeadReturnFacts(
        outcome="done",
        summary="Lead finished via CLI claim",
        verify="Check canonical report",
        evidence=("file:explicit:lead01",),
    )
    h.harvest()
    assert h.beads.get(req.bead_id).status == "closed"
    assert h.request(req.bead_id).state is S.REVIEW
    assert h.request(req.bead_id).report_artifact == "file:explicit:cli001"


def test_upgraded_plan_tracks_child_epic_after_worker_name_reused(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.block["modes"] = {"plan": True}
    orig_dir = tmp_path / "20261215170000"
    orig_dir.mkdir()
    (orig_dir / "agent_meta.json").write_text(json.dumps({"bead_id": req.bead_id}))
    req = _stamp_attached(h, req, agent="1o3", run=orig_dir.name, source="macro")
    h.agents.seed("1o3", artifacts_dir=orig_dir, is_done=True)
    epic = _seed_plan_epic(h, req)
    phase = _seed_plan_phase(h, req, epic)
    h.host_completion.seed("1o3", "settled", outcome="completed")
    h.host_completion.seed(phase.id, "running")
    h.harvest()
    assert h._req(req.request_id).mode == "plan"
    assert h.vault.claims[req.bead_id]["progress"] == "Epic · 0/1"

    # A later unrelated agent reuses short name "1o3" while the child epic finishes.
    reused_dir = tmp_path / "20261215200000"
    reused_dir.mkdir()
    (reused_dir / "agent_meta.json").write_text(json.dumps({"name": "1o3"}))
    h.agents.seed("1o3", artifacts_dir=reused_dir, is_live=True)
    h.host_completion.seed("1o3", "failed", outcome="failed")

    h.beads.get(phase.id).status = "closed"
    h.beads.get(phase.id).resolution = "done"
    h.beads.get(epic.id).status = "closed"
    h.beads.get(epic.id).resolution = "done"
    h.host_completion.seed(f"{epic.id}.land", "settled", outcome="completed")
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.vault.claims[req.bead_id]["progress"] == "Epic · 1/1"


# --------------------------------------------------------------------------- #
# preserve_worker_questions: keep the right worker's question across gaps
# --------------------------------------------------------------------------- #


def _seed_two_phases(h: Harness, request: Request) -> tuple[Any, Any, Any]:
    epic = _seed_plan_epic(h, request)
    first = _seed_plan_phase(h, request, epic, ident="1")
    second = _seed_plan_phase(h, request, epic, ident="2")
    return epic, first, second


def test_sibling_wait_does_not_clear_retained_question(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    _epic, first, second = _seed_two_phases(h, request)
    h.host_completion.seed(first.id, "needs_you", pending_notification_id="n-a")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    observed = h.vault.facts(request.bead_id)["observed_at"]
    writes = len(h.vault.writes())
    h.host_completion.miss(first.id)
    h.host_completion.seed(second.id, "unknown", waiting=True)
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-a"
    assert h.vault.facts(request.bead_id)["observed_at"] == observed
    assert len(h.vault.writes()) == writes


def test_sibling_running_does_not_clear_retained_question(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    _epic, first, second = _seed_two_phases(h, request)
    h.host_completion.seed(first.id, "needs_you", pending_notification_id="n-a")
    h.harvest()
    observed = h.vault.facts(request.bead_id)["observed_at"]
    writes = len(h.vault.writes())
    h.host_completion.miss(first.id)
    h.host_completion.seed(second.id, "running")
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-a"
    assert h.vault.facts(request.bead_id)["observed_at"] == observed
    assert len(h.vault.writes()) == writes


def test_closing_sibling_updates_progress_without_refreshing_question(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    _epic, first, second = _seed_two_phases(h, request)
    h.host_completion.seed(first.id, "needs_you", pending_notification_id="n-a")
    h.harvest()
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/2"
    observed = h.vault.facts(request.bead_id)["observed_at"]
    h.host_completion.miss(first.id)
    h.beads.get(second.id).status = "closed"
    h.beads.get(second.id).resolution = "done"
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-a"
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 1/2"
    assert h.vault.facts(request.bead_id)["observed_at"] == observed


def test_parent_failure_does_not_make_retained_question_terminal(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    _epic, first, _second = _seed_two_phases(h, request)
    h.host_completion.seed(first.id, "needs_you", pending_notification_id="n-a")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    h.host_completion.miss(first.id)
    h.host_completion.seed(request.bead_id, "failed", outcome="followup_failed")
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.request(request.bead_id).state is S.LAUNCHED
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/2"
    assert h.notifier.posts == []


def test_unknown_gated_with_no_wait_preserves_question(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    epic, first, _second = _seed_two_phases(h, request)
    h.host_completion.seed(first.id, "needs_you", pending_notification_id="n-a")
    h.harvest()
    observed = h.vault.facts(request.bead_id)["observed_at"]
    writes = len(h.vault.writes())
    h.host_completion.seed(first.id, "unknown", waiting=False, pending_gate_id="g-a")
    h.host_completion.miss(f"{epic.id}.land")
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-a"
    assert h.vault.facts(request.bead_id)["observed_at"] == observed
    assert len(h.vault.writes()) == writes


def test_two_questions_then_inconclusive_then_answer_keeps_unique_rule(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    _epic, first, second = _seed_two_phases(h, request)
    h.host_completion.seed(first.id, "needs_you", pending_notification_id="n-a")
    h.host_completion.seed(second.id, "needs_you", pending_notification_id="n-b")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert "gate_id" not in h.vault.claims[request.bead_id]
    h.host_completion.miss(first.id)
    h.clock.advance(seconds=10)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert "gate_id" not in h.vault.claims[request.bead_id]
    h.host_completion.seed(first.id, "unknown", outcome="gate_answered")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-b"


def test_land_wait_clears_land_question_but_not_phase_question(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    land_name = f"{epic.id}.land"
    h.host_completion.seed(phase.id, "needs_you", pending_notification_id="n-p")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    h.host_completion.miss(phase.id)
    h.host_completion.seed(land_name, "needs_you", pending_notification_id="n-l")
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    h.host_completion.seed(land_name, "unknown", waiting=True)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")
    h.host_completion.miss(land_name)
    h.host_completion.miss(request.bead_id)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", "waiting")


def test_first_unknown_waiting_with_parent_failure_is_failed(h: Harness) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "unknown", waiting=True)
    h.host_completion.miss(f"{epic.id}.land")
    h.host_completion.seed(request.bead_id, "failed", outcome="followup_failed")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED
    assert h.vault.note(request.bead_id) == ("failed", "followup failed")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"
    assert len(h.notifier.posts) == 1


def test_old_launch_failure_does_not_reappear_after_takeover(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    land_name = f"{epic.id}.land"
    h.host_completion.seed(phase.id, "running")
    h.host_completion.miss(land_name)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("running", "")
    h.host_completion.miss(phase.id)
    h.host_completion.miss(land_name)
    h.host_completion.seed(request.bead_id, "failed", outcome="followup_failed")
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.vault.note(request.bead_id) == ("running", "")
    assert h.request(request.bead_id).state is S.LAUNCHED


@pytest.mark.parametrize(
    ("artifact", "launched_at", "reason"),
    [
        pytest.param("20261215170000", "20261215170000", "waiting", id="same-text"),
        pytest.param(
            "20261215170000", "2026-12-15T22:00:00+00:00", "waiting", id="standard"
        ),
        pytest.param(
            "20260715170000", "2026-07-15T21:00:00+00:00", "waiting", id="daylight"
        ),
        # The directory's digits labeled UTC are a different run's start.
        pytest.param(
            "20261215170000",
            "2026-12-15T17:00:00+00:00",
            "plan approval",
            id="mislabeled",
        ),
    ],
)
def test_kindless_needs_you_with_pending_question_uses_waiting(
    h: Harness,
    tmp_path: Path,
    artifact: str,
    launched_at: str,
    reason: str,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    arts = tmp_path / artifact
    arts.mkdir()
    (arts / "agent_meta.json").write_text(
        json.dumps({"hostname": "athena"}), encoding="utf-8"
    )
    (arts / "pending_question.json").write_text("{}", encoding="utf-8")
    h.agents.seed(request.bead_id, is_live=True, artifacts_dir=arts)
    h.host_completion.seed(
        request.bead_id,
        "needs_you",
        pending_notification_id="n-kindless",
        latest_turn=request.bead_id,
        launched_at=launched_at,
    )
    h.harvest()
    assert h.vault.note(request.bead_id) == ("needs_you", reason)


def test_replacement_child_does_not_inherit_old_pending_id(
    h: Harness,
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    h.block["gateway"] = {"gate_id": True}
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "needs_you", pending_notification_id="n-old")
    h.harvest()
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-old"
    stored = h._req(request.request_id).plan_question
    assert stored is not None and "n-old" in stored
    new_epic = _seed_plan_epic(h, request)
    new_phase = _seed_plan_phase(h, request, new_epic, ident="1")
    h.host_completion.miss(phase.id)
    h.host_completion.seed(new_phase.id, "needs_you", pending_notification_id="n-new")
    h.harvest()
    assert h.vault.claims[request.bead_id]["gate_id"] == "n-new"
    assert "n-old" not in (h._req(request.request_id).plan_question or "")


# --------------------------------------------------------------------------- #
# Returning-agent credit (Phase credit)
# --------------------------------------------------------------------------- #


def _agent_return(
    agent: str,
    *,
    run: str | None = "20261229110000",
    base: BeadReturnFacts = DONE_RETURN,
) -> BeadReturnFacts:
    return replace(base, recorded_by=agent, run=run)


@pytest.mark.parametrize("mode", ["direct", "plan"])
@pytest.mark.parametrize(
    ("first_verdict", "first_outcome"),
    [
        ("failed", None),
        ("failed", "killed"),
        ("failed", "followup_failed"),
        ("settled", None),
    ],
)
@pytest.mark.parametrize("already_failed", [True, False])
def test_second_agent_returning_work_reaches_review_once_settled(
    h: Harness,
    tmp_path: Path,
    mode: str,
    first_verdict: str,
    first_outcome: str | None,
    already_failed: bool,
) -> None:
    req = h.to_launching(h.claim_plan(), acked=True) if mode == "plan" else _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(
        req.bead_id, first_verdict, outcome=first_outcome, recovery="none"
    )
    if already_failed:
        h.harvest()
        assert h._req(req.request_id).state is S.FAILED
    posts_before = len(h.notifier.posts)

    arts = _meta(tmp_path / "rescue", bead_id=req.bead_id, model="gemini/pro")
    h.agents.seed("rescue", is_live=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "running", model="gemini/pro")
    h.beads.close_done(req.bead_id, return_record=_agent_return("rescue"))

    # Closed the bead while still running: never Review yet.
    h.harvest()
    if already_failed:
        assert h._req(req.request_id).state is S.FAILED
        assert h.vault.note(req.bead_id)[0] == "failed"
    else:
        assert h._req(req.request_id).state is S.LAUNCHED
        assert h.vault.note(req.bead_id) == ("running", "")

    # Once the returning agent settles, the card moves to Review silently.
    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed", model="gemini/pro")
    h.harvest()

    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")
    assert h.vault.facts(req.bead_id)["model"] == "gemini/pro"
    assert len(h.notifier.posts) == posts_before
    assert h.ledger.active_trip() is None


def test_correct_failed_from_host_credits_settled_returning_agent(
    h: Harness, tmp_path: Path
) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    assert req.bead_id is not None and not req.enforced
    h.ledger.transition(
        req.request_id, expect=S.LAUNCHED, to=S.FAILED, reason="run failed"
    )
    h.vault.set_note_state(req.bead_id, "failed", "run failed")
    h.ledger.annotate(
        req.request_id,
        expect=S.FAILED,
        note_state="failed",
        note_reason="run failed",
    )
    h.host_completion.seed(req.bead_id, "failed", recovery="none")

    arts = _meta(tmp_path / "rescue", bead_id=req.bead_id)
    h.agents.seed("rescue", is_live=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "running")
    h.beads.close_done(req.bead_id, return_record=_agent_return("rescue"))

    h.harvest()
    assert h._req(req.request_id).state is S.FAILED

    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")


@pytest.mark.parametrize("first_verdict", ["failed", "settled"])
@pytest.mark.parametrize("already_failed", [True, False])
@pytest.mark.parametrize("bad_meta", ["other-bead", "missing-bead", "missing-agent"])
def test_returning_agent_not_bound_to_bead_is_rejected(
    h: Harness,
    tmp_path: Path,
    first_verdict: str,
    already_failed: bool,
    bad_meta: str,
) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(req.bead_id, first_verdict, recovery="none")
    if already_failed:
        h.harvest()
        assert h._req(req.request_id).state is S.FAILED

    if bad_meta == "other-bead":
        arts = _meta(tmp_path / "spoof", bead_id="other-1")
        h.agents.seed("spoof", is_done=True, artifacts_dir=arts)
    elif bad_meta == "missing-bead":
        arts = _meta(tmp_path / "spoof")
        h.agents.seed("spoof", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("spoof", "settled", outcome="completed")
    h.beads.close_done(req.bead_id, return_record=_agent_return("spoof"))

    h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(req.bead_id)[0] == "failed"


def test_returning_agent_unavailable_lookup_writes_no_premature_review(
    h: Harness,
) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.agents.seed("rescue", unavailable=True)
    h.host_completion.seed("rescue", "settled")
    h.beads.close_done(req.bead_id, return_record=_agent_return("rescue"))

    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) != ("review", "")


def test_hand_return_without_agent_run_stays_with_first_agent(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(req.bead_id, "failed", recovery="none")
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED

    arts = _meta(tmp_path / "bryan", bead_id=req.bead_id)
    h.agents.seed("bryan", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("bryan", "settled", outcome="completed")
    h.beads.close_done(req.bead_id, return_record=_agent_return("bryan", run=None))

    h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(req.bead_id) == ("failed", "run failed")


@pytest.mark.parametrize("reassigned", [False, True])
@pytest.mark.parametrize("already_failed", [True, False])
def test_planning_swarm_planner_fails_and_non_plan_agent_finishes_review(
    h: Harness,
    tmp_path: Path,
    swarm: _PlanningSwarm,
    reassigned: bool,
    already_failed: bool,
) -> None:
    swarm.research("settled", cdx="settled")
    swarm.planner("failed", recovery="none")
    if already_failed:
        assert swarm.harvest() == ("failed", "run failed")
        assert swarm.state() is S.FAILED

    arts = _meta(tmp_path / "rescue", bead_id=swarm.bead_id)
    if reassigned:
        h.beads.get(swarm.bead_id).assignee = "rescue"
    h.agents.seed("rescue", is_live=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "running")
    h.beads.close_done(swarm.bead_id, return_record=_agent_return("rescue"))

    # Still running: never Review yet.
    note = swarm.harvest()
    assert note is not None and note[0] != "review"

    # Once settled: Review via plan path (not report-not-registered!).
    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    assert swarm.harvest() == ("review", "")
    assert swarm.state() is S.REVIEW
    assert h.request(swarm.bead_id).report_artifact is None


def test_planning_swarm_rejects_spoof_reassigned_non_plan_agent(
    h: Harness, tmp_path: Path, swarm: _PlanningSwarm
) -> None:
    swarm.research("settled", cdx="settled")
    swarm.planner("failed", recovery="none")
    assert swarm.harvest() == ("failed", "run failed")

    spoof_arts = _meta(tmp_path / "spoof", bead_id="other-1")
    h.beads.get(swarm.bead_id).assignee = "spoof"
    h.agents.seed("spoof", is_done=True, artifacts_dir=spoof_arts)
    h.host_completion.seed("spoof", "settled", outcome="completed")
    h.beads.close_done(swarm.bead_id, return_record=_agent_return("spoof"))

    assert swarm.harvest() == ("failed", "run failed")
    assert swarm.state() is S.FAILED


def test_hand_claimed_planning_swarm_keeps_plan_path_when_reassigned(
    h: Harness, tmp_path: Path, swarm: _PlanningSwarm
) -> None:
    """A claimed planning swarm without a sase block still routes to plan."""
    h.ledger._conn.execute(
        "UPDATE requests SET sase_block_digest = NULL, lead_agent = ? "
        "WHERE request_id = ?",
        (swarm.owner, swarm.request.request_id),
    )
    h.ledger._conn.commit()
    assert not h.request(swarm.bead_id).planner_owned
    swarm.research("settled", cdx="settled")
    swarm.planner("failed", recovery="none")
    assert swarm.harvest() == ("failed", "run failed")

    arts = _meta(tmp_path / "rescue", bead_id=swarm.bead_id)
    h.beads.get(swarm.bead_id).assignee = "rescue"
    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    h.beads.close_done(swarm.bead_id, return_record=_agent_return("rescue"))

    assert swarm.harvest() == ("review", "")
    assert swarm.state() is S.REVIEW


@pytest.mark.parametrize("kind", ["dropped", "logged"])
def test_dropped_and_logged_cards_ignore_settled_returning_agent(
    h: Harness, tmp_path: Path, kind: str
) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(req.bead_id, "failed", recovery="none")
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED

    if kind == "dropped":
        h.ledger.annotate(req.request_id, expect=S.FAILED, note_state="dropped")
    else:
        h.vault.log_run(req.bead_id)

    arts = _meta(tmp_path / "rescue", bead_id=req.bead_id)
    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    h.beads.close_done(req.bead_id, return_record=_agent_return("rescue"))

    h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    if kind == "logged":
        assert h.vault.note(req.bead_id) == ("failed", "run failed")


def test_returning_agent_keeps_thin_evidence_rule(h: Harness, tmp_path: Path) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(req.bead_id, "failed", recovery="none")
    h.harvest()
    arts = _meta(tmp_path / "thin", bead_id=req.bead_id)
    h.agents.seed("rescue-thin", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue-thin", "settled", outcome="completed")
    h.beads.close_done(
        req.bead_id,
        return_record=_agent_return("rescue-thin", base=THIN_RETURN),
    )
    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW_THIN


def test_returning_agent_keeps_declined_rule_on_open_plan_bead(
    h: Harness, tmp_path: Path
) -> None:
    plan_req = h.to_launching(h.claim_plan("Declined plan"), acked=True)
    assert plan_req.bead_id is not None
    h.host_completion.seed(plan_req.bead_id, "failed", recovery="none")
    h.harvest()
    dec_arts = _meta(tmp_path / "dec", bead_id=plan_req.bead_id)
    h.agents.seed("rescue-dec", is_done=True, artifacts_dir=dec_arts)
    h.host_completion.seed("rescue-dec", "settled", outcome="completed")
    h.beads.get(plan_req.bead_id).return_record = _agent_return(
        "rescue-dec", base=DECLINED_RETURN
    )
    h.harvest()
    assert h._req(plan_req.request_id).state is S.DECLINED
    assert h.vault.note(plan_req.bead_id) == ("declined", "out of scope")


def test_returning_agent_keeps_question_answer_rule(h: Harness, tmp_path: Path) -> None:
    q_req = _enforced(h, question=UNANSWERED)
    assert q_req.bead_id is not None
    h.host_completion.seed(q_req.bead_id, "failed", recovery="none")
    h.harvest()
    q_arts = _meta(tmp_path / "q", bead_id=q_req.bead_id)
    h.agents.seed("rescue-q", is_done=True, artifacts_dir=q_arts)
    h.host_completion.seed("rescue-q", "settled", outcome="completed")
    h.beads.close_done(
        q_req.bead_id,
        return_record=_agent_return("rescue-q", base=THIN_RETURN),
    )
    h.harvest()
    assert h._req(q_req.request_id).state is S.FAILED
    _path, task = h.vault.resolve(q_req.anchor)
    task.question = answered()
    h.harvest()
    assert h._req(q_req.request_id).state is S.REVIEW


def test_returning_agent_keeps_seven_day_window(h: Harness, tmp_path: Path) -> None:
    old_req = _enforced(h)
    assert old_req.bead_id is not None
    h.host_completion.seed(old_req.bead_id, "failed", recovery="none")
    h.harvest()
    old_arts = _meta(tmp_path / "old", bead_id=old_req.bead_id)
    h.agents.seed("rescue-old", is_done=True, artifacts_dir=old_arts)
    h.host_completion.seed("rescue-old", "settled", outcome="completed")
    h.beads.close_done(old_req.bead_id, return_record=_agent_return("rescue-old"))
    h.clock.advance(days=8)
    h.harvest()
    assert h._req(old_req.request_id).state is S.FAILED


def test_attached_recycled_failed_worker_still_credits_returning_agent(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    orig_arts = _meta(tmp_path / "20261215170000", bead_id=req.bead_id)
    req = _stamp_attached(h, req, agent="1o3", run=orig_arts.name)
    h.agents.seed("1o3", artifacts_dir=orig_arts)
    h.host_completion.seed("1o3", "failed", recovery="none")
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED

    # Short name recycled by another bead; returning agent finished ours.
    h.agents.seed("1o3", is_live=True, artifacts_dir=_meta(tmp_path / "x", bead_id="z"))
    rescue_arts = _meta(tmp_path / "rescue", bead_id=req.bead_id)
    h.agents.seed("rescue", is_done=True, artifacts_dir=rescue_arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    h.beads.close_done(req.bead_id, return_record=_agent_return("rescue"))

    h.harvest()
    assert h._req(req.request_id).state is S.REVIEW
    assert h.vault.note(req.bead_id) == ("review", "")


def test_closed_epic_failed_land_credits_settled_returning_agent(
    h: Harness, tmp_path: Path
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request, status="closed", resolution="done")
    _seed_plan_phase(h, request, epic, status="closed", resolution="done")
    h.host_completion.seed(f"{epic.id}.land", "failed", recovery="none")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED

    arts = _meta(tmp_path / "rescue", bead_id=request.bead_id)
    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    h.beads.close_done(request.bead_id, return_record=_agent_return("rescue"))

    h.harvest()
    assert h.request(request.bead_id).state is S.REVIEW
    assert h.vault.note(request.bead_id) == ("review", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 1/1"


def test_open_epic_failed_phase_credits_settled_returning_agent(
    h: Harness, tmp_path: Path
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(phase.id, "failed")
    h.host_completion.miss(f"{epic.id}.land")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED

    arts = _meta(tmp_path / "rescue", bead_id=request.bead_id)
    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    h.beads.close_done(request.bead_id, return_record=_agent_return("rescue"))

    h.harvest()
    assert h.request(request.bead_id).state is S.REVIEW
    assert h.vault.note(request.bead_id) == ("review", "")
    assert h.vault.claims[request.bead_id]["progress"] == "Epic · 0/1"


def test_correct_failed_from_host_rejects_spoof_and_unavailable_returner(
    h: Harness, tmp_path: Path
) -> None:
    req = h.to_launching(h.claim("Water")[0], acked=True)
    assert req.bead_id is not None and not req.enforced
    h.ledger.transition(
        req.request_id, expect=S.LAUNCHED, to=S.FAILED, reason=REASON_NO_RETURN
    )
    h.vault.set_note_state(req.bead_id, "failed", REASON_NO_RETURN)
    h.ledger.annotate(
        req.request_id,
        expect=S.FAILED,
        note_state="failed",
        note_reason=REASON_NO_RETURN,
    )
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    h.agents.seed("spoof", unavailable=True)
    h.host_completion.seed("spoof", "settled", outcome="completed")
    h.beads.close_done(req.bead_id, return_record=_agent_return("spoof"))

    # Unavailable returning agent: stays Failed (no premature Review).
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED

    # Spoof returning agent naming another bead: stays Failed (even though
    # the first worker settled).
    spoof_arts = _meta(tmp_path / "spoof", bead_id="other-1")
    h.agents.seed("spoof", is_done=True, artifacts_dir=spoof_arts)
    h.harvest()
    assert h._req(req.request_id).state is S.FAILED


@pytest.mark.parametrize("already_failed", [True, False])
def test_returning_agent_that_fails_never_reaches_review(
    h: Harness, tmp_path: Path, already_failed: bool
) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(req.bead_id, "settled", recovery="none")
    if already_failed:
        h.harvest()
        assert h._req(req.request_id).state is S.FAILED
    posts_before = len(h.notifier.posts)

    arts = _meta(tmp_path / "rescue", bead_id=req.bead_id)
    h.agents.seed("rescue", artifacts_dir=arts)
    h.host_completion.seed("rescue", "failed", outcome="killed", recovery="none")
    h.beads.close_done(req.bead_id, return_record=_agent_return("rescue"))

    h.harvest()
    assert h._req(req.request_id).state is S.FAILED
    assert h.vault.note(req.bead_id)[0] == "failed"
    if already_failed:
        assert len(h.notifier.posts) == posts_before


def test_live_original_worker_is_not_preempted_by_another_return(
    h: Harness, tmp_path: Path
) -> None:
    req = _enforced(h)
    assert req.bead_id is not None
    h.host_completion.seed(req.bead_id, "running")
    arts = _meta(tmp_path / "rescue", bead_id=req.bead_id)
    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    h.beads.close_done(req.bead_id, return_record=_agent_return("rescue"))

    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == ("running", "")


def test_open_epic_failed_planner_before_phases_credits_returning_agent(
    h: Harness, tmp_path: Path
) -> None:
    request = h.to_launching(h.claim_plan(), acked=True)
    assert request.bead_id is not None
    epic = _seed_plan_epic(h, request)
    phase = _seed_plan_phase(h, request, epic)
    h.host_completion.seed(request.bead_id, "failed", outcome="timeout")
    h.host_completion.miss(phase.id)
    h.host_completion.miss(f"{epic.id}.land")
    h.harvest()
    assert h.request(request.bead_id).state is S.FAILED

    arts = _meta(tmp_path / "rescue", bead_id=request.bead_id)
    h.agents.seed("rescue", is_done=True, artifacts_dir=arts)
    h.host_completion.seed("rescue", "settled", outcome="completed")
    h.beads.close_done(request.bead_id, return_record=_agent_return("rescue"))

    h.harvest()
    assert h.request(request.bead_id).state is S.REVIEW
    assert h.vault.note(request.bead_id) == ("review", "")


# --------------------------------------------------------------------------- #
# A tick that runs out of time
# --------------------------------------------------------------------------- #


class Turns:
    """Harvests with little time, over requests that take one second each."""

    def __init__(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
        self.h = h
        self.seconds = 0.0
        self.tried: list[str] = []
        self.failing: set[str] = set()
        self.reads = RunReads()
        self.counts: Counter[str] = Counter()
        #: Seconds that each loan of the lock takes, in order, and what it then waited.
        self.loans: list[float] = []
        self.waits: list[float] = []
        #: The loan after which the lock does not come back.
        self.lost: int | None = None

        def one(_harvest: Harvest, request: Request) -> None:
            self.tried.append(str(request.bead_id))
            self.seconds += 1
            if request.bead_id in self.failing:
                raise LedgerError("injected")

        @contextmanager
        def lent(_ledger: Ledger, wait_seconds: Any) -> Iterator[set[str]]:
            yield set()
            self.seconds += self.loans.pop(0) if self.loans else 0
            self.waits.append(wait_seconds())
            if len(self.waits) == self.lost:
                raise LedgerBusyError("another process holds the lock")

        monkeypatch.setattr(Harvest, "_harvest_one", one)
        monkeypatch.setattr(Ledger, "lent", lent)
        h.block["linked_tasks"] = {"enabled": False}

    def tick(self, seconds: float = 1) -> list[str]:
        """The beads that one harvest of so many seconds tried."""
        self.tried, self.waits, self.reads = [], [], RunReads()
        deadline = Deadline(seconds, lambda: self.seconds)
        self.counts = self.h.harvest(deadline, self.reads)
        return self.tried

    def add(self, title: str) -> str:
        """A new request, after all the others."""
        known = {request.bead_id for request in self.h.ledger.requests()}
        self.h.vault.add("bob.md", tagged(title))
        self.h.intake()
        self.h.intake()
        self.h.draft_and_claim()
        (bead,) = {row.bead_id for row in self.h.ledger.requests()} - known
        return str(bead)

    @property
    def turn(self) -> tuple[str, str] | None:
        """The beads the next tick begins with and the round ends with."""
        raw = self.h.ledger.get_meta(TURN_KEY)
        if raw is None:
            return None
        turn = json.loads(raw)
        first, last = (self.h._req(turn[key]).bead_id for key in ("next", "last"))
        return str(first), str(last)


@pytest.fixture
def turns(h: Harness, monkeypatch: pytest.MonkeyPatch) -> Turns:
    h.claim("One", "Two", "Three")
    return Turns(h, monkeypatch)


def _beads(h: Harness) -> list[str]:
    return [str(request.bead_id) for request in h.ledger.requests()]


def test_each_tick_goes_on_where_the_last_one_stopped(h: Harness, turns: Turns) -> None:
    one, two, three = _beads(h)
    assert turns.tick() == [one] and turns.turn == (two, three)
    assert turns.counts["deferred"] == 1
    assert turns.reads.restless == {"out_of_time"}
    assert turns.tick() == [two] and turns.turn == (three, three)
    new = turns.add("Four")
    # The round ends where it did when it began. The new one waits for the next.
    assert turns.tick() == [three] and turns.turn == (one, new)
    assert [turns.tick() for _ in range(5)] == [[one], [two], [three], [new], [one]]


def test_new_requests_never_keep_the_first_ones_waiting(
    h: Harness, turns: Turns
) -> None:
    first = _beads(h)[0]
    tried: list[str] = []
    for number in range(12):
        turns.add(f"More {number}")
        tried += turns.tick()
    assert tried.count(first) >= 2


def test_a_tick_with_time_tries_each_once_and_forgets_its_place(
    h: Harness, turns: Turns
) -> None:
    one, two, three = _beads(h)
    turns.tick()
    assert turns.tick(60) == [two, three, one]
    assert turns.turn is None and turns.counts["deferred"] == 0
    assert turns.reads.restless == frozenset()
    assert turns.tick(60) == [one, two, three]


def test_a_place_whose_request_is_done_still_counts(h: Harness, turns: Turns) -> None:
    one, two, three = _beads(h)
    turns.tick()
    request = h.request(two)
    h.ledger.transition(request.request_id, expect=S.CLAIMED, to=S.DROPPED)
    assert turns.tick() == [three]
    assert turns.tick() == [one]


@pytest.mark.parametrize("raw", ["{", "[]", "null", '{"next": "x"}', "backwards"])
def test_a_place_that_cannot_be_read_means_the_usual_order(
    h: Harness, turns: Turns, raw: str
) -> None:
    requests = h.ledger.requests()
    if raw == "backwards":
        ends = {"next": requests[2].request_id, "last": requests[0].request_id}
        raw = json.dumps(ends)
    h.ledger.set_meta(TURN_KEY, raw)
    assert turns.tick(60) == _beads(h)
    assert turns.turn is None


def test_a_request_that_fails_waits_for_the_next_round(
    h: Harness, turns: Turns
) -> None:
    one, two, three = _beads(h)
    turns.failing = {two}
    assert [turns.tick() for _ in range(5)] == [[one], [two], [three], [one], [two]]


def test_a_lost_lock_leaves_the_same_request_first(h: Harness, turns: Turns) -> None:
    one, two, three = _beads(h)
    turns.lost = 3  # the first loan is for reading ahead
    assert turns.tick(60) == [one] and turns.turn == (two, three)
    assert turns.counts["deferred"] == 1
    turns.lost = None
    assert turns.tick(60) == [two, three, one]


def test_no_request_begins_after_the_time_is_up(h: Harness, turns: Turns) -> None:
    one, _two, three = _beads(h)
    assert turns.tick(0) == [] and turns.waits == []
    assert turns.counts["deferred"] == 1 and turns.turn is None
    # Reading ahead took all of it.
    turns.loans = [5]
    assert turns.tick(5) == [] and turns.waits == [1.0]
    # So did the wait for the lock, just before the first request.
    turns.loans = [1, 9]
    assert turns.tick(10) == [] and turns.waits == [9.0, 1.0]
    assert turns.counts["deferred"] == 1 and turns.turn == (one, three)
    assert turns.tick() == [one]


def test_the_wait_for_the_lock_is_never_longer_than_it_was(
    h: Harness, turns: Turns
) -> None:
    turns.tick(1000)
    assert set(turns.waits) == {LOCK_BACK_SECONDS}


def test_a_trip_is_reported_even_without_time(h: Harness, turns: Turns) -> None:
    h.ledger.trip("stop")
    turns.tick(0)
    assert [post["title"] for post in h.notifier.posts] == ["Dispatch tripped"]


def test_late_contributions_stop_when_the_time_is_up(
    h: Harness, turns: Turns, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared: list[str] = []

    def share(_harvest: Harvest, request: Request) -> None:
        shared.append(str(request.bead_id))
        turns.seconds += 1

    monkeypatch.setattr(Harvest, "_shares_contributions", True)
    monkeypatch.setattr(Harvest, "_waits_for_contributions", lambda *_: True)
    monkeypatch.setattr(Harvest, "_share_late", share)
    bound: list[str] = []
    monkeypatch.setattr(Harvest, "_refresh_binds", lambda _self: bound.append("bound"))
    assert len(turns.tick(4)) == 3
    assert shared == _beads(h)[:1] and bound == []
    assert turns.counts["deferred"] == 1 and turns.turn is None
    shared.clear()
    turns.loans = [0, 0, 0, 0, 0, 5]  # the lock came back too late for the second
    turns.tick(9)
    assert shared == _beads(h)[:1] and bound == []
    turns.tick(60)
    assert bound == ["bound"]


def test_a_pass_without_a_time_limit_keeps_no_place(h: Harness) -> None:
    h.claim("One")
    h.ledger.set_meta(TURN_KEY, "left alone")
    h.harvest()
    assert h.ledger.get_meta(TURN_KEY) == "left alone"
