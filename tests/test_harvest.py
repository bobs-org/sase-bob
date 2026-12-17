"""Harvest: truthful notes every tick, trips, notifications, pause/resume."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.draft import run_claim, run_draft
from bob_sase.enforcement import REASON_FINALIZER, REASON_NO_RETURN, EnforcementSupport
from bob_sase.harvest import (
    LAST_TICK_KEY,
    PAUSED,
    TRIP_DUPLICATE,
    TRIP_FALSE_REVIEW,
    TRIP_PRIVACY,
    TRIP_SETTLEMENT,
    UNPROVEN,
    WAITING_REASON,
    _artifact_count,
    _rfc3339,
    dispatch_status,
    load_last_tick,
    pause_dispatch,
    resume_dispatch,
    run_harvest,
)
from bob_sase.intake import NotWriterError, run_intake
from bob_sase.ledger import Ledger, LedgerState, Request, ledger_path, open_ledger
from bob_sase.sase_api import BeadReturnFacts, FakeAdmission
from bob_sase.sase_client import SaseProject
from bob_sase.tick import run_tick
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_host_completion import FakeHostCompletion
from fakes.fake_vault import FakeVault, tagged
from fakes.sase_data import PROJECTS, write_done

S = LedgerState
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")
READY = EnforcementSupport(bead_return=True, host_completion=True)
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
        self.admission = FakeAdmission()
        self.support = READY
        self.directory = Directory()
        self.block: dict[str, Any] = {
            "dispatch_ok": ["bob-cli", "sase"],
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

    def claim(self, *titles: str, path: str = "bob.md") -> list[Request]:
        self.intake(advance=0)
        self.vault.add(path, *(tagged(title) for title in titles))
        self.intake()
        self.intake()
        self.draft_and_claim()
        claimed = self.ledger.requests(S.CLAIMED)
        assert len(claimed) == len(titles)
        return list(claimed)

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

    def harvest(self) -> Counter[str]:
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
                support=self.support,
                admission=self.admission,
                directory=self.directory,
                launcher=self.launcher,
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


def _enforced(h: Harness) -> Request:
    h.block["enforcement"] = {"enabled": True}
    req = h.to_launching(h.claim("Water")[0], acked=True)
    assert req.enforced
    assert req.bead_id is not None
    return req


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
    assert h.vault.note(req.bead_id) == ("failed", "timeout")


def test_enforced_unknown_or_missing_lookup_is_checking(h: Harness) -> None:
    req = _enforced(h)
    before = h.vault.note(req.bead_id)
    h.host_completion.miss(req.bead_id)
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == before
    h.host_completion.seed(req.bead_id, "unknown")
    h.harvest()
    assert h.vault.note(req.bead_id) == before
    facts = h.vault.facts(req.bead_id)
    assert list(facts) == ["observed_at"]


def test_enforced_without_sase_support_is_checking(h: Harness) -> None:
    req = _enforced(h)
    h.support = EnforcementSupport(bead_return=False, host_completion=True)
    h.beads.close_done(req.bead_id, return_record=DONE_RETURN)
    h.host_completion.seed(req.bead_id, "settled")
    before = h.vault.note(req.bead_id)
    h.harvest()
    assert h._req(req.request_id).state is S.LAUNCHED
    assert h.vault.note(req.bead_id) == before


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
    h.block["dispatch_ok"] = []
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
    config = parse_config({"dispatch": {"enabled": False, "daily_cap": 12}}, source="t")
    data = dispatch_status(config).to_json()
    assert data["schema_version"] == 1
    assert data["command"] == "dispatch.status"
    assert data["intake"] == "off"
    assert data["budget"]["cap"] == 12
    assert data["counts"] == {}
    assert data["last_tick"] is None


def test_rfc3339_normalizes_artifact_timestamps() -> None:
    assert _rfc3339("20261215170002") == "2026-12-15T17:00:02+00:00"
    assert _rfc3339("2026-12-14T18:33:00+00:00") == "2026-12-14T18:33:00+00:00"
    assert _rfc3339("not a date") is None
    assert _rfc3339(None) is None
    assert _rfc3339("") is None


def test_artifact_count_counts_visible_files(tmp_path: Path) -> None:
    assert _artifact_count(None) is None
    assert _artifact_count(tmp_path / "missing") is None
    (tmp_path / "a.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".hidden").write_text("x", encoding="utf-8")
    assert _artifact_count(tmp_path) == "1"
