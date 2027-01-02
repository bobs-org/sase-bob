"""Approved-launch grants, harvest reconciliation, and unchanged gate harvest."""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bob_sase.config import BobSaseConfig, parse_config
from bob_sase.draft import run_claim, run_draft
from bob_sase.enforcement import EnforcementSupport, PlanSupport
from bob_sase.gateway import GatewaySupport
from bob_sase.harvest import UNPROVEN, run_harvest
from bob_sase.intake import run_intake
from bob_sase.launch_gate import (
    APPROVED_REFUSED_DETAIL,
    GRANT_INTENT,
    PAUSED,
    TRIAGE_REASON,
    GateOutcome,
    LaunchDesk,
    desired_note,
    gate_command,
    persist_owned_grant,
    run_gates,
)
from bob_sase.ledger import (
    Ledger,
    LedgerState,
    Request,
    StaleStateError,
    ledger_path,
)
from bob_sase.sase_api import (
    ADMISSION_VIA,
    FakeAdmission,
    SaseAdmission,
    SaseApiError,
    SaseHostCompletion,
)
from bob_sase.sase_client import SaseProject
from bob_sase.tick import run_tick
from bob_sase.visibility import StoreVisibility
from fakes.fake_agents import FakeAgents, FakeNotifier
from fakes.fake_beads import FakeBeads, StoredBead
from fakes.fake_gates import FakeGates, FakeLauncher
from fakes.fake_host_completion import FakeHostCompletion
from fakes.fake_vault import FakeVault, present_block, tagged
from fakes.sase_data import PROJECTS

S = LedgerState
NOON = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
PRIVATE = StoreVisibility("o/r", "private", "gh")
BOB_CLI = "gh_bobs-org__bob-cli"
SASE = "gh_sase-org__sase"
GATE = "bob-launch-bob-cli-1"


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
        self.ledger_path = path
        self.clock = clock
        self.vault = FakeVault()
        self.beads = FakeBeads()
        self.gates = FakeGates()
        self.launcher = FakeLauncher()
        self.agents = FakeAgents()
        self.notifier = FakeNotifier()
        self.host_completion: Any = FakeHostCompletion()
        self.admission: Any = FakeAdmission()
        self.support = EnforcementSupport(bead_return=True, host_completion=True)
        self.plan_support = PlanSupport(delegated_parent_close=True)
        self.gateway_support = GatewaySupport(bob_gate_id=True, pending_gate=True)
        self.directory = Directory()
        self.block: dict[str, Any] = {
            "dispatch": {"enabled": True, "settle_seconds": 60},
        }
        self.ledger = Ledger.connect(path, clock=clock, synchronous="OFF")

    def reopen(self) -> None:
        """Close and reopen the disposable ledger to replay process restarts."""
        self.ledger.close()
        self.ledger = Ledger.connect(
            self.ledger_path, clock=self.clock, synchronous="OFF"
        )

    @property
    def config(self) -> BobSaseConfig:
        return parse_config(self.block, source="test")

    def approve(self) -> None:
        self.ledger._set_launch_authority("approved")

    def desk(self) -> LaunchDesk:
        return LaunchDesk(
            ledger=self.ledger,
            bob=self.vault,
            directory=self.directory,
            config=self.config,
            beads=self.beads,
            gates=self.gates,
            launcher=self.launcher,
            admission=self.admission,
        )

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

    def claim_plan(self, title: str = "Plan the work") -> Request:
        self.block.update({"enforcement": {"enabled": True}, "modes": {"plan": True}})
        self.intake(advance=0)
        self.vault.add("bob.md", tagged(title, sase_block=present_block("#plan\n")))
        self.intake()
        self.intake()
        self.draft_and_claim()
        (request,) = self.ledger.requests(S.CLAIMED)
        assert request.mode == "plan" and request.enforced
        assert request.bead_id is not None
        return request

    def gates_stage(
        self, *, advance: float = 60, skip_grants: bool = False
    ) -> Counter[str]:
        self.clock.advance(seconds=advance)
        return Counter(
            run_gates(
                ledger=self.ledger,
                bob=self.vault,
                directory=self.directory,
                config=self.config,
                beads=self.beads,
                gates=self.gates,
                launcher=self.launcher,
                admission=self.admission,
                skip_grants=skip_grants,
            )
        )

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
                plan_support=self.plan_support,
                gateway_support=self.gateway_support,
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


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    harness = Harness(tmp_path / "dispatch.sqlite", Clock())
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
# Gate refusals and no submit in approved mode
# --------------------------------------------------------------------------- #


def test_approved_authority_refuses_launch_and_drop_without_changing_rows(
    h: Harness,
) -> None:
    h.claim("Water the plants")
    h.approve()
    before = h.request()
    for option in ("launch", "drop"):
        outcome = h.desk().answer(option, GATE)
        assert outcome == GateOutcome("refused", APPROVED_REFUSED_DETAIL)
    after = h.request()
    assert after.state is S.CLAIMED
    assert after.updated_at == before.updated_at
    assert h.launcher.submits == []
    assert h.gates.creates == []
    assert h.beads.get("bob-cli-1").status == "open"


def test_gate_command_replay_exits_zero_with_the_approved_json(
    h: Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    h.claim("Water")
    h.approve()
    monkeypatch.setattr(
        "bob_sase.launch_gate.answer_gate",
        lambda option, gate_id, **kwargs: h.desk().answer(option, gate_id),
    )
    monkeypatch.setattr("sys.stdin", type("S", (), {"read": lambda self: ""})())
    assert gate_command("launch", GATE) == 0
    assert json.loads(capsys.readouterr().out) == {
        "detail": APPROVED_REFUSED_DETAIL,
        "status": "refused",
    }
    assert gate_command("drop", GATE) == 0
    assert json.loads(capsys.readouterr().out) == {
        "detail": APPROVED_REFUSED_DETAIL,
        "status": "refused",
    }


def test_approved_mode_grants_claimed_and_never_creates_a_gate(h: Harness) -> None:
    h.claim("Water the plants")
    h.approve()
    counts = h.gates_stage()
    request = h.request()
    assert counts["granted"] == 1
    assert request.state is S.CLAIMED
    assert request.grant_state == "granted"
    assert request.granted_at is not None
    assert request.note_state == "queued"
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert h.gates.creates == []
    assert h.launcher.submits == []
    key = (BOB_CLI, request.request_id)
    assert key in h.admission.grants
    assert h.admission.grants[key]["via"] == "bob-tag"
    assert h.admission.grants[key]["by"] == "bridge:bob_sase"
    # A later tick is a no-op grant: exact retry, no second gate, no submit.
    h.vault.calls.clear()
    again = h.gates_stage()
    assert again.get("granted", 0) == 0
    assert h.gates.creates == []
    assert h.launcher.submits == []
    assert h.request().grant_state == "granted"


def test_restart_between_commit_and_push_recovers_an_automatic_launch(
    h: Harness,
) -> None:
    h.approve()
    h.intake(advance=0)
    h.vault.add("bob.md", tagged("Water", sase_block=present_block("Water today\n")))
    h.intake()
    h.intake()
    h.beads.published = False
    h.beads.crash_after_create = True
    h.draft_and_claim()
    (reserved,) = h.ledger.requests(S.RESERVED)
    (orphan,) = h.beads.draft(BOB_CLI, reserved.external_ref, None).matches
    assert orphan.works_on is None
    assert h.beads.bead(BOB_CLI, orphan.id, fresh=True) is None
    assert h.beads.named_bead(BOB_CLI, orphan.id) is None
    assert not h.beads.issues(BOB_CLI)

    h.reopen()
    h.beads.published = True
    h.draft_and_claim()
    assert h.beads.creates() == 1
    assert h.beads.bead(BOB_CLI, orphan.id) == orphan
    assert h.gates_stage()["granted"] == 1
    h.harvest()
    h.gates_stage()
    request = h.request()
    assert request.request_id == reserved.request_id
    assert request.state is S.CLAIMED and request.grant_state == "granted"
    assert h.vault.note(orphan.id) == ("queued", "")
    assert not request.gate_only and not h.gates.creates


def test_a_stale_bead_read_does_not_withdraw_the_grant(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.beads.get("bob-cli-1").stale = True
    h.harvest()
    h.gates_stage()
    request = h.request()
    assert request.state is S.CLAIMED and request.grant_state == "granted"
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert not request.gate_only and not h.gates.creates


def test_a_missing_bead_keeps_its_grant_and_resumes_queued(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    bead = h.beads.stores[BOB_CLI].pop()
    assert h.harvest()["held"] == 1
    held = h.request()
    assert held.state is S.HELD and held.reason == "bead unavailable"
    assert held.held_since == h.clock() and held.grant_state == "granted"
    assert h.vault.note(bead.id) == ("held", "bead unavailable")
    h.gates_stage()
    h.harvest()
    assert h.request().held_since == held.held_since
    assert h.admission.grants[BOB_CLI, held.request_id]["state"] == "granted"

    h.beads.seed(BOB_CLI, bead)
    h.harvest()
    h.gates_stage()
    resumed = h.request()
    assert resumed.state is S.CLAIMED and resumed.grant_state == "granted"
    assert resumed.held_since is None and not resumed.gate_only
    assert h.vault.note(bead.id) == ("queued", "")
    assert not h.gates.creates


def test_a_bead_missing_before_grant_resumes_without_a_new_tag(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    bead = h.beads.stores[BOB_CLI].pop()
    assert h.gates_stage()["held"] == 1
    assert h.request().reason == "bead unavailable"
    assert not h.admission.grants
    h.beads.seed(BOB_CLI, bead)
    assert h.gates_stage()["granted"] == 1
    assert h.request().state is S.CLAIMED
    assert h.vault.note(bead.id) == ("queued", "")
    assert not h.gates.creates


def test_a_deleted_bead_loses_approval_without_a_triage_handoff(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.beads.stores[BOB_CLI].clear()
    h.harvest()
    h.gates_stage(advance=23 * 3600)
    assert h.request().grant_state == "granted"
    assert h.gates_stage(advance=3600)["revoked"] == 1
    request = h.request()
    assert request.state is S.REVOKED and request.grant_state == "revoked"
    assert h.admission.grants[BOB_CLI, request.request_id]["state"] == "revoked"
    assert request.reason == "bead unavailable" and request.bead_settled is None
    assert h.vault.note("bob-cli-1") == ("held", "bead unavailable")
    assert not h.gates.creates
    h.harvest()
    (alert,) = h.notifier.posts
    assert alert["title"] == "bob-cli-1 launch approval expired"
    assert h.vault.note("bob-cli-1") == ("held", "bead unavailable")


@pytest.mark.parametrize("read_fails", [False, True])
def test_a_stale_bead_unknown_verdict_writes_nothing(
    h: Harness, monkeypatch: pytest.MonkeyPatch, read_fails: bool
) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.harvest()  # Record the first linked-task check before taking the snapshot.
    request = h.request()
    if read_fails:

        def unavailable(*args: Any) -> None:
            raise SaseApiError("bead_show")

        monkeypatch.setattr("bob_sase.harvest.find_bead", unavailable)
    h.admission.decisions = [
        {
            "project": BOB_CLI,
            "bead_id": request.bead_id,
            "request_id": request.request_id,
            "verdict": "hold",
            "reason_code": "bead_unknown",
            "reason_text": "bead unavailable",
        }
    ]
    counts = h.harvest()
    assert counts["deferred"] == 1 and counts["held"] == 0
    assert h.request() == request
    assert h.vault.note("bob-cli-1") == ("queued", "")


def test_gate_mode_is_unchanged_when_authority_stays_gate(h: Harness) -> None:
    h.claim("Water the plants")
    counts = h.gates_stage()
    assert counts["gated"] == 1
    assert h.request().state is S.GATED
    assert h.gates.pending() == [GATE]
    assert ("grant",) not in {call[:1] for call in h.admission.calls}
    assert h.launcher.submits == []


def _store_then_raise_once(admission: FakeAdmission) -> None:
    original = admission.grant
    raised = False

    def grant(**kwargs: Any) -> dict[str, Any]:
        nonlocal raised
        row = original(**kwargs)
        if not raised:
            raised = True
            raise SaseApiError("admission_grant", RuntimeError("lost reply"))
        return row

    admission.grant = grant  # type: ignore[method-assign]


def test_grant_intent_survives_a_lost_journal_reply(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.admission.fail_next["grant"] = True
    first = h.gates_stage()
    request = h.request()
    assert first.get("granted", 0) == 0
    assert request.grant_state == GRANT_INTENT
    assert request.state is S.CLAIMED
    assert h.gates.creates == []
    second = h.gates_stage()
    assert second["granted"] == 1
    granted = h.request()
    assert granted.grant_state == "granted"
    assert granted.note_state == "queued"
    assert len([c for c in h.admission.calls if c[0] == "grant"]) == 2


def test_lost_grant_reply_recovers_the_owned_journal_row(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    _store_then_raise_once(h.admission)
    first = h.gates_stage()
    request = h.request()
    assert first["granted"] == 1
    assert request.grant_state == "granted"
    assert request.state is S.CLAIMED
    assert h.gates.creates == []
    grants = [call for call in h.admission.calls if call[0] == "grant"]
    assert len(grants) == 1
    second = h.gates_stage()
    assert second.get("granted", 0) == 0
    assert len([call for call in h.admission.calls if call[0] == "grant"]) == 1
    assert h.request().grant_state == "granted"
    assert h.request().note_state == "queued"


def test_a_queue_note_failure_retries_just_the_note(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.vault.fail_next["update"] = "busy"
    first = h.gates_stage()
    request = h.request()
    assert first["granted"] == 1
    assert request.grant_state == "granted"
    assert request.note_state == "claimed"
    second = h.gates_stage()
    assert second.get("granted", 0) == 0
    assert second["notes"] == 1
    assert h.request().note_state == "queued"
    grants = [c for c in h.admission.calls if c[0] == "grant"]
    assert len(grants) == 1


def test_a_grant_collision_defers_without_a_second_grant(h: Harness) -> None:
    req = h.claim("Water")[0]
    h.approve()
    h.admission.seed_grant(
        project=BOB_CLI,
        bead_id="other-bead",
        request_id=req.request_id,
        generation=1,
    )
    counts = h.gates_stage()
    assert counts.get("granted", 0) == 0
    assert counts["deferred"] == 1
    assert h.request().grant_state is None
    assert [call for call in h.admission.calls if call[0] == "grant"] == []
    assert h.gates.creates == []
    assert h.launcher.submits == []


def test_pause_hold_retries_the_same_claim_without_a_new_tag(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.block["dispatch"]["enabled"] = False
    held = h.gates_stage()
    assert held["held"] == 1
    request = h.request()
    assert request.state is S.HELD and request.reason == PAUSED
    assert request.grant_state is None
    h.block["dispatch"]["enabled"] = True
    granted = h.gates_stage()
    assert granted["granted"] == 1
    again = h.request()
    assert again.state is S.CLAIMED
    assert again.grant_state == "granted"
    assert h.gates.creates == []


def test_report_failed_skips_new_grants(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    counts = h.gates_stage(skip_grants=True)
    assert counts.get("granted", 0) == 0
    assert h.request().grant_state is None
    assert h.gates.creates == []


def test_desired_note_keeps_grant_pending_queued(h: Harness) -> None:
    req = h.claim("Water")[0]
    h.ledger.annotate(req.request_id, expect=S.CLAIMED, grant_state="granted")
    assert desired_note(h.request()) == ("queued", None)


# --------------------------------------------------------------------------- #
# Harvest reconciliation
# --------------------------------------------------------------------------- #


def test_an_admitted_grant_stays_queued_with_no_submit(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    counts = h.harvest()
    request = h.request()
    assert request.state is S.CLAIMED
    assert request.note_state == "queued"
    assert h.launcher.submits == []
    assert counts.get("unproven", 0) == 0
    assert ("evaluate",) in h.admission.calls


def test_a_core_hold_preserves_the_first_continuous_hold_time(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.decisions = [
        {
            "project": BOB_CLI,
            "bead_id": req.bead_id,
            "request_id": req.request_id,
            "verdict": "hold",
            "reason_code": "paused",
            "reason_text": "admission paused",
        }
    ]
    first = h.harvest()
    held = h.request()
    assert held.state is S.HELD
    assert held.reason == "admission paused"
    assert held.held_from is S.CLAIMED
    assert first["held"] == 1
    since = held.held_since
    h.clock.advance(hours=2)
    h.admission.decisions = [
        {
            "project": BOB_CLI,
            "bead_id": req.bead_id,
            "request_id": req.request_id,
            "verdict": "hold",
            "reason_code": "review_backlog",
            "reason_text": "review backlog",
        }
    ]
    h.harvest()
    again = h.request()
    assert again.state is S.HELD
    assert again.reason == "review backlog"
    assert again.held_since == since


def test_clearing_a_core_hold_resumes_queued(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.decisions = [
        {
            "project": BOB_CLI,
            "bead_id": req.bead_id,
            "request_id": req.request_id,
            "verdict": "hold",
            "reason_code": "paused",
            "reason_text": "admission paused",
        }
    ]
    h.harvest()
    h.admission.decisions = None
    h.harvest()
    resumed = h.request()
    assert resumed.state is S.CLAIMED
    assert resumed.note_state == "queued"
    assert resumed.held_since is None


def test_reserved_without_proof_is_held_unproven(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI, request_id=req.request_id, bead_id=req.bead_id or ""
    )
    counts = h.harvest()
    held = h.request()
    assert held.state is S.HELD
    assert held.reason == UNPROVEN
    assert counts["unproven"] == 1
    assert h.vault.note("bob-cli-1") == ("held", UNPROVEN)
    assert h.launcher.submits == []
    posts = [post["key"] for post in h.notifier.posts]
    assert f"launch_unproven:{req.request_id}" in posts
    h.harvest()
    assert [post["key"] for post in h.notifier.posts].count(
        f"launch_unproven:{req.request_id}"
    ) == 1


def test_a_live_agent_proves_a_granted_claim(h: Harness, tmp_path: Path) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    arts = _meta(tmp_path / "run")
    h.agents.seed(req.bead_id or "", is_live=True, artifacts_dir=arts)
    counts = h.harvest()
    launched = h.request()
    assert launched.state is S.LAUNCHED
    assert launched.acknowledged
    assert counts["acked"] == 1
    assert h.vault.note("bob-cli-1") == ("running", "")
    assert h.launcher.submits == []


def test_an_in_progress_bead_proves_the_generation(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.beads.set_status("bob-cli-1", "in_progress")
    h.harvest()
    launched = h.request()
    assert launched.state is S.LAUNCHED
    assert launched.acknowledged
    assert h.launcher.submits == []


def test_later_proof_clears_an_unproven_reservation(h: Harness, tmp_path: Path) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI, request_id=req.request_id, bead_id=req.bead_id or ""
    )
    h.harvest()
    assert h.request().state is S.HELD
    h.agents.seed(
        req.bead_id or "", is_live=True, artifacts_dir=_meta(tmp_path / "run")
    )
    h.harvest()
    launched = h.request()
    assert launched.state is S.LAUNCHED
    assert h.vault.note("bob-cli-1") == ("running", "")


def test_harvest_recovers_lost_grant_before_closed_task_drop(h: Harness) -> None:
    req = h.claim("Water")[0]
    h.approve()
    h.admission.seed_grant(
        project=BOB_CLI,
        bead_id=req.bead_id or "",
        request_id=req.request_id,
        generation=req.generation,
    )
    h.ledger.annotate(req.request_id, expect=S.CLAIMED, grant_state=GRANT_INTENT)
    h.vault.task("bob.md", 0).closed = True
    counts = h.harvest()
    dropped = h.request()
    assert dropped.state is S.DROPPED
    assert dropped.grant_state == "revoked"
    assert counts["closed_tasks"] == 1
    assert h.admission.grants[(BOB_CLI, dropped.request_id)]["state"] == "revoked"
    assert h.launcher.submits == []


def test_a_closed_task_withdraws_the_grant_then_drops(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.vault.task("bob.md", 0).closed = True
    counts = h.harvest()
    dropped = h.request()
    assert dropped.state is S.DROPPED
    assert dropped.grant_state == "revoked"
    assert counts["closed_tasks"] == 1
    assert h.admission.grants[(BOB_CLI, dropped.request_id)]["state"] == "revoked"
    assert h.launcher.submits == []


def test_a_reservation_blocks_closed_task_drop(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI, request_id=req.request_id, bead_id=req.bead_id or ""
    )
    h.vault.task("bob.md", 0).closed = True
    h.harvest()
    held = h.request()
    assert held.state is S.HELD
    assert held.reason == UNPROVEN
    assert held.grant_state == "admitted"
    assert h.launcher.submits == []


def test_lost_grant_reply_hold_timeout_still_hands_to_triage(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    _store_then_raise_once(h.admission)
    h.gates_stage()
    req = h.request()
    assert req.grant_state == "granted"
    h.admission.decisions = [
        {
            "project": BOB_CLI,
            "bead_id": req.bead_id,
            "request_id": req.request_id,
            "verdict": "hold",
            "reason_code": "paused",
            "reason_text": "admission paused",
        }
    ]
    h.harvest()
    h.gates_stage(advance=23 * 3600)
    assert h.request().state is S.HELD
    counts = h.gates_stage(advance=3600)
    assert counts["revoked"] == 1
    revoked = h.request()
    assert revoked.state is S.REVOKED
    assert revoked.reason == TRIAGE_REASON
    assert revoked.grant_state == "revoked"
    assert revoked.bead_settled == "ready"
    assert h.beads.get("bob-cli-1").status == "ready"


def test_generation_drift_withdraws_the_waiting_grant(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.beads.get("bob-cli-1").fields["generation"] = "2"
    h.harvest()
    held = h.request()
    assert held.state is S.HELD
    assert held.reason == "bead changed"
    assert held.grant_state == "revoked"
    assert h.admission.grants[(BOB_CLI, held.request_id)]["state"] == "revoked"
    assert h.launcher.submits == []


@pytest.mark.parametrize(
    ("drift", "reason"),
    [
        ("public", "public output off"),
        ("unknown", "store visibility unknown"),
        ("route", "destination changed"),
        ("bead", "bead changed"),
    ],
)
def test_specific_nontransient_refusals_withdraw_waiting_grants(
    h: Harness, drift: str, reason: str
) -> None:
    (request,) = h.claim("Water")
    h.approve()
    h.gates_stage()
    if drift == "public":
        h.directory.visibility = lambda project: StoreVisibility("o/r", "public", "gh")
    elif drift == "unknown":
        h.directory.visibility = lambda project: StoreVisibility(
            None, "unknown", "none"
        )
    elif drift == "route":
        h.vault.chains["bob.md"][0]["sase_project"] = "sase"
    else:
        h.beads.get("bob-cli-1").fields["generation"] = "2"

    h.harvest()

    held = h.request()
    assert held.state is S.HELD and held.reason == reason
    assert held.grant_state == "revoked"
    assert h.admission.grants[(BOB_CLI, request.request_id)]["state"] == "revoked"
    assert h.launcher.submits == []


def test_cleared_revoked_hold_returns_through_one_launch_gate(h: Harness) -> None:
    (request,) = h.claim("Water")
    h.approve()
    h.gates_stage()
    h.directory.visibility = lambda project: StoreVisibility("o/r", "public", "gh")
    h.harvest()
    held = h.request()
    assert held.state is S.HELD and held.reason == "public output off"
    h.directory.visibility = lambda project: PRIVATE
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=request.request_id,
        bead_id=request.bead_id or "",
        state="released",
    )

    counts = h.gates_stage()

    recovered = h.request()
    assert counts["gated"] == 1
    assert recovered.state is S.GATED and recovered.gate_only
    assert recovered.grant_state is None and recovered.granted_at is None
    assert h.gates.pending() == [GATE]
    assert h.gates.specs[GATE]["presentation"]["title"] == "Launch bob-cli-1?"
    assert len([call for call in h.admission.calls if call[0] == "grant"]) == 1
    h.gates.answer(GATE)
    outcome = h.desk().answer("launch", GATE)
    assert outcome.status == "ok"
    assert h.launcher.submits == [(BOB_CLI, "bob-cli-1")]
    assert h.request().launch_submitted_at is not None
    assert h.request().gate_only


def test_legacy_changed_revoked_hold_recovers_after_the_task_is_fixed(
    h: Harness,
) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.directory.visibility = lambda project: StoreVisibility("o/r", "public", "gh")
    h.harvest()
    held = h.request()
    h.ledger.transition(held.request_id, expect=S.HELD, to=S.HELD, reason="changed")
    h.directory.visibility = lambda project: PRIVATE

    h.gates_stage()

    assert h.request().state is S.GATED
    assert h.request().gate_only
    assert h.gates.pending() == [GATE]
    assert len([call for call in h.admission.calls if call[0] == "grant"]) == 1


def test_drop_from_a_recovered_gate_closes_the_bead(h: Harness) -> None:
    (request,) = h.claim("Water")
    h.approve()
    h.gates_stage()
    h.admission.revoke(BOB_CLI, request.request_id)
    h.gates_stage()

    h.gates.answer(GATE)
    outcome = h.desk().answer("drop", GATE)

    assert outcome.status == "ok"
    assert h.request().state is S.DROPPED
    assert h.beads.get("bob-cli-1").status == "closed"
    assert h.launcher.submits == []


def test_unresolved_revoked_hold_keeps_held_since_until_triage(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.directory.visibility = lambda project: StoreVisibility("o/r", "public", "gh")
    h.harvest()
    first = h.request().held_since
    assert first is not None

    h.gates_stage(advance=23 * 3600)
    assert h.request().state is S.HELD
    assert h.request().reason == "public output off"
    assert h.request().held_since == first
    h.gates_stage(advance=3600)
    assert h.request().state is S.REVOKED
    assert h.request().reason == TRIAGE_REASON


@pytest.mark.parametrize("blocker", ["reservation", "submitted", "dropped"])
def test_revoked_grant_recovery_respects_launch_and_drop_evidence(
    h: Harness, blocker: str
) -> None:
    (request,) = h.claim("Water")
    h.approve()
    h.gates_stage()
    h.admission.revoke(BOB_CLI, request.request_id)
    if blocker == "reservation":
        h.admission.seed_reservation(
            project=BOB_CLI,
            request_id=request.request_id,
            bead_id=request.bead_id or "",
            state="reserved",
        )
    elif blocker == "submitted":
        h.ledger.annotate(
            request.request_id,
            expect=S.CLAIMED,
            launch_submitted_at=h.clock(),
        )
    else:
        h.vault.claims["bob-cli-1"]["state"] = "dropped"

    h.gates_stage()

    assert h.gates.creates == []
    assert h.launcher.submits == []
    assert h.request().gate_only is False
    assert len([call for call in h.admission.calls if call[0] == "grant"]) == 1


def test_revoked_grant_journal_failure_skips_recovery(h: Harness) -> None:
    (request,) = h.claim("Water")
    h.approve()
    h.gates_stage()
    h.admission.revoke(BOB_CLI, request.request_id)

    def unavailable() -> dict[str, Any]:
        raise SaseApiError("admission_status", RuntimeError("unavailable"))

    h.admission.status = unavailable  # type: ignore[method-assign]
    h.gates_stage()

    assert h.gates.creates == []
    assert h.request().state is S.CLAIMED
    assert h.request().gate_only is False


def test_recovered_gate_only_claim_survives_crash_before_gate_stage(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    (request,) = h.claim("Water")
    h.approve()
    h.gates_stage()
    h.admission.revoke(BOB_CLI, request.request_id)
    real_stage = LaunchDesk._stage_cmdsub_gates

    def crash_before_stage(desk: LaunchDesk) -> None:
        raise RuntimeError("injected crash before gate creation")

    monkeypatch.setattr(LaunchDesk, "_stage_cmdsub_gates", crash_before_stage)
    with pytest.raises(RuntimeError, match="injected crash"):
        h.gates_stage()
    assert h.request().state is S.CLAIMED and h.request().gate_only

    monkeypatch.setattr(LaunchDesk, "_stage_cmdsub_gates", real_stage)
    h.gates_stage()
    h.gates_stage()
    assert h.request().state is S.GATED
    assert h.gates.pending() == [GATE]
    assert len(h.gates.creates) == 1
    assert len([call for call in h.admission.calls if call[0] == "grant"]) == 1


def test_waiting_grants_collect_project_issues_with_dependencies(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.beads.seed(
        BOB_CLI,
        StoredBead(
            id="bob-cli-blocker",
            title="Blocker",
            description="",
            external_ref="other",
            fields={},
            size="small",
        ),
    )
    h.beads.get("bob-cli-1").dependencies = [("bob-cli-1", "bob-cli-blocker")]
    h.harvest()
    payload = h.admission.last_evaluate
    assert payload is not None
    issues = payload["project_beads"][0]["issues"]
    ids = {issue["id"] for issue in issues}
    assert ids == {"bob-cli-1", "bob-cli-blocker"}
    waiting = next(issue for issue in issues if issue["id"] == "bob-cli-1")
    assert waiting["dependencies"] == [
        {"issue_id": "bob-cli-1", "depends_on_id": "bob-cli-blocker"}
    ]


def test_unavailable_project_does_not_abort_healthy_grants(h: Harness) -> None:
    h.intake(advance=0)
    h.vault.add("bob.md", tagged("Water"))
    h.vault.add("sase.md", tagged("Sase work"), project="sase")
    h.intake()
    h.intake()
    h.draft_and_claim()
    assert len(h.ledger.requests(S.CLAIMED)) == 2
    h.approve()
    h.gates_stage()
    h.beads.fail_list.add(SASE)
    counts = h.harvest()
    payload = h.admission.last_evaluate
    assert payload is not None
    projects = {row["project"] for row in payload["project_beads"]}
    assert BOB_CLI in projects
    assert SASE not in projects
    bob = h.request("bob-cli-1")
    sase_req = h.request("sase-1")
    assert bob.state is S.CLAIMED
    assert bob.grant_state == "granted"
    assert bob.note_state == "queued"
    assert sase_req.grant_state == "granted"
    assert counts["deferred"] >= 1
    assert h.launcher.submits == []


def test_core_evaluator_holds_a_blocked_waiting_grant(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.beads.seed(
        BOB_CLI,
        StoredBead(
            id="bob-cli-blocker",
            title="Blocker",
            description="",
            external_ref="other",
            fields={},
            size="small",
        ),
    )
    h.beads.get("bob-cli-1").dependencies = [("bob-cli-1", "bob-cli-blocker")]
    now = int(h.clock.now.timestamp())
    for row in h.admission.grants.values():
        row["granted_at"] = now
    h.admission.reports[ADMISSION_VIA] = {
        "via": ADMISSION_VIA,
        "intake": "on",
        "unreviewed": 0,
        "observed_at": now,
    }
    h.admission.evaluate = SaseAdmission().evaluate  # type: ignore[method-assign]
    h.harvest()
    held = h.request()
    assert held.state is S.HELD
    assert held.reason == "waiting on bob-cli-blocker"
    assert held.grant_state == "granted"
    assert h.launcher.submits == []


def test_hold_timeout_revokes_then_hands_to_triage(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.decisions = [
        {
            "project": BOB_CLI,
            "bead_id": req.bead_id,
            "request_id": req.request_id,
            "verdict": "hold",
            "reason_code": "paused",
            "reason_text": "admission paused",
        }
    ]
    h.harvest()
    h.gates_stage(advance=23 * 3600)
    assert h.request().state is S.HELD
    counts = h.gates_stage(advance=3600)
    assert counts["revoked"] == 1
    revoked = h.request()
    assert revoked.state is S.REVOKED
    assert revoked.reason == TRIAGE_REASON
    assert revoked.grant_state == "revoked"
    assert revoked.bead_settled == "ready"
    assert h.beads.get("bob-cli-1").status == "ready"
    assert h.vault.note("bob-cli-1") == ("held", TRIAGE_REASON)
    assert h.launcher.submits == []


def test_a_reservation_race_refuses_revoke(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.decisions = [
        {
            "project": BOB_CLI,
            "bead_id": req.bead_id,
            "request_id": req.request_id,
            "verdict": "hold",
            "reason_code": "paused",
            "reason_text": "admission paused",
        }
    ]
    h.harvest()
    h.admission.seed_reservation(
        project=BOB_CLI, request_id=req.request_id, bead_id=req.bead_id or ""
    )
    counts = h.gates_stage(advance=24 * 3600)
    assert counts.get("revoked", 0) == 0
    assert counts["deferred"] >= 1
    held = h.request()
    assert held.state is S.HELD
    assert held.grant_state == "admitted"
    assert h.beads.get("bob-cli-1").status == "open"


def test_released_without_proof_does_not_resubmit(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        state="released",
    )
    h.harvest()
    stayed = h.request()
    assert stayed.state is S.CLAIMED
    assert stayed.grant_state == "granted"
    assert h.launcher.submits == []
    assert h.gates.creates == []


def test_unavailable_evaluate_defers_and_keeps_recovery_state(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.admission.fail_next["evaluate"] = True
    counts = h.harvest()
    assert counts["deferred"] >= 1
    request = h.request()
    assert request.state is S.CLAIMED
    assert request.grant_state == "granted"
    assert h.launcher.submits == []


def test_legacy_unproven_launching_is_unchanged(h: Harness) -> None:
    req = h.claim("Water")[0]
    h.ledger.transition(
        req.request_id,
        expect=S.CLAIMED,
        to=S.GATED,
        gate_request_id=GATE,
    )
    h.ledger.transition(req.request_id, expect=S.GATED, to=S.LAUNCHING)
    h.ledger.annotate(
        req.request_id, expect=S.LAUNCHING, launch_submitted_at=h.clock.now
    )
    counts = h.harvest()
    held = h._req(req.request_id)
    assert held.state is S.HELD
    assert held.reason == UNPROVEN
    assert counts["unproven"] == 1
    assert h.launcher.submits == []


def test_a_proc_ack_alone_does_not_prove_a_reservation(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    row = h.admission.seed_reservation(
        project=BOB_CLI, request_id=req.request_id, bead_id=req.bead_id or ""
    )
    row["proc_id"] = "proc-ack"
    row["acked_at"] = 1
    h.admission.reservations[(BOB_CLI, req.request_id)] = row
    h.harvest()
    held = h.request()
    assert held.state is S.HELD
    assert held.reason == UNPROVEN
    assert h.launcher.submits == []


def _unix(h: Harness) -> int:
    return int(h.clock.now.timestamp())


def test_the_first_reservation_is_when_the_launch_was_admitted(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.harvest()
    req = h.request()
    assert req.admitted_at is None
    admitted_at = h.clock.now.replace(microsecond=0)
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        state="submitted",
        proc_id="proc-1",
        reserved_at=_unix(h),
    )
    h.admission.seed_proc_status("proc-1", "active")
    h.clock.advance(seconds=60)
    h.harvest()
    assert h.request().admitted_at == admitted_at
    # A later reservation is another try, and the tag no longer waits for it.
    h.admission.reservations[(BOB_CLI, req.request_id)]["reserved_at"] = _unix(h)
    h.harvest()
    assert h.request().admitted_at == admitted_at


def test_startup_stays_queued_while_the_launch_proc_is_active(h: Harness) -> None:
    """The 95-second startup: active proc, no proof, no alert, no submit."""
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    reserved_at = _unix(h)
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        state="submitted",
        proc_id="proc-1",
        reserved_at=reserved_at,
    )
    h.admission.seed_proc_status("proc-1", "active")
    # 0s, 60s, 95s: still Queued, no hold, no notification, no submit, no ack.
    for advance in (0, 30, 35, 30):
        h.clock.advance(seconds=advance)
        counts = h.harvest()
        staying = h.request()
        assert staying.state is S.CLAIMED
        assert staying.note_state == "queued"
        assert counts.get("unproven", 0) == 0
        assert counts.get("acked", 0) == 0
        assert h.launcher.submits == []
    assert h.notifier.posts == []
    assert h.vault.note("bob-cli-1") == ("queued", "")
    # Proof wins over proc state in the same pass.
    h.beads.set_status("bob-cli-1", "in_progress")
    proved = h.harvest()
    launched = h.request()
    assert launched.state is S.LAUNCHED
    assert launched.acknowledged
    assert launched.launch_proc_id == "proc-1"
    assert proved["acked"] == 1
    assert h.notifier.posts == []
    assert h.launcher.submits == []


def test_reserve_to_ack_gap_covers_one_poll_then_holds(h: Harness) -> None:
    """No proc evidence yet: 60s grace, then one deduplicated safe hold."""
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        state="reserved",
        reserved_at=_unix(h),
    )
    h.clock.advance(seconds=30)
    h.harvest()
    assert h.request().state is S.CLAIMED
    assert h.request().note_state == "queued"
    assert h.notifier.posts == []
    # The durable interval never restarts on a poll or reopen.
    h.clock.advance(seconds=45)
    h.harvest()
    held = h.request()
    assert held.state is S.HELD
    assert held.reason == UNPROVEN
    assert h.vault.note("bob-cli-1") == ("held", UNPROVEN)
    keys = [post["key"] for post in h.notifier.posts]
    assert keys == [f"launch_unproven:{req.request_id}"]
    h.harvest()
    assert [post["key"] for post in h.notifier.posts] == keys
    assert h.launcher.submits == []


def _interrupted(h: Harness, *, age: int = 65, **row: Any) -> Request:
    """A granted launch that died *age* seconds ago, before its submit."""
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        reserved_at=_unix(h) - age,
        **{"submit_phase": "preparing", **row},
    )
    return req


def _decision(req: Request, verdict: str, code: str, text: str) -> dict[str, Any]:
    return {
        "project": BOB_CLI,
        "bead_id": req.bead_id,
        "request_id": req.request_id,
        "verdict": verdict,
        "reason_code": code,
        "reason_text": text,
    }


def test_interrupted_launch_stays_queued_until_core_stops_resuming_it(
    h: Harness,
) -> None:
    req = _interrupted(h)
    for _ in range(3):
        counts = h.harvest()
        assert h.request().state is S.CLAIMED
        assert h.vault.note("bob-cli-1") == ("queued", "")
        assert counts["unproven"] == 0
        h.clock.advance(seconds=60)
    assert h.notifier.posts == []

    h.admission.resume_window_open = False
    assert h.harvest()["unproven"] == 1
    h.clock.advance(seconds=60)
    h.harvest()
    assert h.request().state is S.HELD
    assert h.vault.note("bob-cli-1") == ("held", UNPROVEN)
    assert [post["key"] for post in h.notifier.posts] == [
        f"launch_unproven:{req.request_id}"
    ]
    assert h.launcher.submits == []


def test_a_deferred_resume_stays_queued(h: Harness) -> None:
    """The per-pass cap hides ``submit_resumable`` behind its own reason."""
    req = _interrupted(h)
    h.admission.decisions = [_decision(req, "defer", "tick_cap", "tick cap reached")]
    h.harvest()
    assert h.request().state is S.CLAIMED
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert h.notifier.posts == []


@pytest.mark.parametrize("age", [10, 65, 3600])
@pytest.mark.parametrize(
    ("code", "text"),
    [("paused", "admission paused"), ("blocked", "waiting on bob-cli-9")],
)
def test_an_interrupted_launch_shows_the_reason_core_holds_it(
    h: Harness, code: str, text: str, age: int
) -> None:
    req = _interrupted(h, age=age)
    h.admission.decisions = [_decision(req, "hold", code, text)]
    counts = h.harvest()
    assert h.request().state is S.HELD
    assert h.vault.note("bob-cli-1") == ("held", text)
    assert counts["unproven"] == 0
    # Once the hold lifts, the launch resumes and the note says so.
    h.admission.decisions = None
    h.harvest()
    assert h.request().state is S.CLAIMED
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert h.notifier.posts == []


def test_an_interrupted_launch_core_retires_never_alerts(h: Harness) -> None:
    """The bead closed first: the host releases a launch it never submitted."""
    req = _interrupted(h)
    h.admission.decisions = [
        _decision(req, "retire", "bead_not_open", "bead no longer open")
    ]
    assert h.harvest()["deferred"] == 1
    assert h.request().state is S.CLAIMED
    assert h.notifier.posts == []


@pytest.mark.parametrize("cause", ["older host", "evaluate", "status"])
def test_without_a_decision_the_grace_period_still_applies(
    h: Harness, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    older = cause == "older host"
    _interrupted(h, age=30, submit_phase=None if older else "preparing")
    if not older:

        def _unreadable(**_kwargs: Any) -> Any:
            raise SaseApiError(f"admission_{cause}", RuntimeError("injected"))

        monkeypatch.setattr(h.admission, cause, _unreadable)
    h.harvest()
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert h.notifier.posts == []
    h.clock.advance(seconds=35)
    h.harvest()
    assert h.vault.note("bob-cli-1") == ("held", UNPROVEN)
    assert len(h.notifier.posts) == 1


def test_proof_wins_over_a_held_resume(h: Harness, tmp_path: Path) -> None:
    req = _interrupted(h)
    h.admission.decisions = [_decision(req, "hold", "paused", "admission paused")]
    h.agents.seed(
        req.bead_id or "", is_live=True, artifacts_dir=_meta(tmp_path / "run")
    )
    h.harvest()
    assert h.request().state is S.LAUNCHED
    assert h.vault.note("bob-cli-1") == ("running", "")
    assert h.notifier.posts == []


def test_a_submit_that_starts_during_harvest_is_not_called_lost(h: Harness) -> None:
    """A slow checkout can reach its submit after the 60-second grace."""
    req = _interrupted(h, age=90)
    evaluate = h.admission.evaluate

    def _submit_starts(**kwargs: Any) -> list[dict[str, Any]]:
        decisions: list[dict[str, Any]] = evaluate(**kwargs)
        h.admission.reservations[(BOB_CLI, req.request_id)].update(
            submit_phase="submitting", proc_id="proc-1"
        )
        return decisions

    h.admission.evaluate = _submit_starts
    h.harvest()
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert h.notifier.posts == []
    # On the next pass a proc that never appeared is a real uncertainty.
    h.harvest()
    assert h.vault.note("bob-cli-1") == ("held", UNPROVEN)
    assert len(h.notifier.posts) == 1


def test_finished_proc_without_proof_holds_once_then_late_proof_wins(
    h: Harness, tmp_path: Path
) -> None:
    """Exit zero alone never proves; late worker proof clears the hold."""
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        state="submitted",
        proc_id="proc-done",
        reserved_at=_unix(h) - 120,
    )
    h.admission.seed_proc_status("proc-done", "finished")
    h.harvest()
    held = h.request()
    assert held.state is S.HELD
    assert held.reason == UNPROVEN
    assert h.vault.note("bob-cli-1") == ("held", UNPROVEN)
    h.harvest()
    assert len(h.notifier.posts) == 1
    arts = _meta(tmp_path / "run")
    h.agents.seed(req.bead_id or "", is_live=True, artifacts_dir=arts)
    h.harvest()
    launched = h.request()
    assert launched.state is S.LAUNCHED
    assert launched.acknowledged
    assert h.vault.note("bob-cli-1") == ("running", "")
    assert h.launcher.submits == []


def test_missing_and_unavailable_proc_evidence_stay_on_the_safe_path(
    h: Harness,
) -> None:
    """Stale IDs, cross-project collisions, and unreadable stores hold safely."""
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        state="submitted",
        proc_id="proc-stale",
        reserved_at=_unix(h) - 300,
    )
    # Missing (stale ID / wrong bead) past the gap: safe hold, no proof.
    h.harvest()
    assert h.request().state is S.HELD
    # Unavailable (older host / unreadable store) past the gap: same safe hold.
    h.admission.seed_proc_status("proc-stale", "unavailable")
    h.ledger.transition(h.request().request_id, expect=S.HELD, to=S.CLAIMED)
    h.harvest()
    assert h.request().state is S.HELD
    assert h.request().reason == UNPROVEN
    # Invalid timestamps never crash the tick; they hold safely too.
    h.admission.reservations[(BOB_CLI, req.request_id)]["reserved_at"] = "bad"
    h.ledger.transition(h.request().request_id, expect=S.HELD, to=S.CLAIMED)
    h.harvest()
    assert h.request().state is S.HELD
    assert len(h.notifier.posts) == 1
    assert h.launcher.submits == []


def test_stale_active_proc_cannot_hide_a_failure_forever(h: Harness) -> None:
    """A bounded fallback holds when an active proc goes stale with no proof."""
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        state="submitted",
        proc_id="proc-hung",
        reserved_at=_unix(h) - 3600,
    )
    h.admission.seed_proc_status("proc-hung", "active")
    h.harvest()
    held = h.request()
    assert held.state is S.HELD
    assert held.reason == UNPROVEN
    assert h.vault.note("bob-cli-1") == ("held", UNPROVEN)
    assert h.launcher.submits == []


def test_a_launched_row_repairs_its_stale_held_note(h: Harness, tmp_path: Path) -> None:
    """A proven launch keeps progressing and never re-holds as unproven."""
    h.claim("Water")
    h.approve()
    h.gates_stage()
    req = h.request()
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id or "",
        state="submitted",
        proc_id="proc-1",
        reserved_at=_unix(h),
    )
    h.admission.seed_proc_status("proc-1", "active")
    arts = _meta(tmp_path / "run")
    h.agents.seed(req.bead_id or "", is_live=True, artifacts_dir=arts)
    h.harvest()
    assert h.request().state is S.LAUNCHED
    assert h.vault.note("bob-cli-1") == ("running", "")
    # Simulate the incident's stale note: launched but still held/unproven.
    h.ledger.annotate(
        req.request_id, expect=S.LAUNCHED, note_state="held", note_reason=UNPROVEN
    )
    h.vault.set_note_state("bob-cli-1", "held", UNPROVEN)
    # The journal later shows a legacy release; the proven row still progresses.
    h.admission.reservations[(BOB_CLI, req.request_id)]["state"] = "released"
    h.harvest()
    repaired = h.request()
    assert repaired.state is S.LAUNCHED
    assert repaired.note_state == "running"
    assert h.vault.note("bob-cli-1") == ("running", "")
    # Exactly one acknowledgement, no unproven alert for the proven launch.
    assert all("launch_unproven" not in post["key"] for post in h.notifier.posts)
    assert h.launcher.submits == []


def _real_admission(journal_path: Path, clock: Clock) -> SaseAdmission:
    """Build a SaseAdmission over a disposable journal and controlled clock."""
    from sase.bead.approved_launch import build_evaluation_input
    from sase.core.rust import require_rust_binding

    path_str = str(journal_path)
    grant_fn = require_rust_binding("approved_launch_grant")
    report_fn = require_rust_binding("approved_launch_report_source")
    status_fn = require_rust_binding("approved_launch_status")
    revoke_fn = require_rust_binding("approved_launch_revoke")
    eval_fn = require_rust_binding("approved_launch_evaluate_admission")

    def _now() -> int:
        return int(clock.now.timestamp())

    def _report(
        via: str,
        *,
        intake: str,
        unreviewed: int,
        journal_path: Any = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = report_fn(
            path_str,
            {
                "via": via,
                "intake": intake,
                "unreviewed": int(unreviewed),
                "observed_at": _now(),
            },
        )
        return payload

    def _grant(
        project: str,
        bead_id: str,
        *,
        request_id: str,
        generation: int,
        via: str,
        by: str,
        journal_path: Any = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = grant_fn(
            path_str,
            {
                "project": project,
                "bead_id": bead_id,
                "request_id": request_id,
                "generation": int(generation),
                "via": via,
                "by": by,
                "granted_at": _now(),
                "state": "granted",
            },
        )
        return payload

    def _status(*, journal_path: Any = None) -> dict[str, Any]:
        payload: dict[str, Any] = status_fn(path_str)
        return payload

    def _reservation(
        project: str, request_id: str, *, journal_path: Any = None
    ) -> dict[str, Any] | None:
        snap = _status()
        for row in snap.get("reservations", []):
            if (
                isinstance(row, dict)
                and row.get("project") == project
                and row.get("request_id") == request_id
            ):
                return dict(row)
        return None

    def _revoke(
        project: str, request_id: str, *, journal_path: Any = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = revoke_fn(path_str, project, request_id)
        return payload

    def _evaluate(
        *,
        project_beads: list[dict[str, Any]],
        launch_proofs: list[dict[str, Any]] | None = None,
        tick_admitted: int = 0,
        snapshot: dict[str, Any] | None = None,
        journal_path: Any = None,
    ) -> list[dict[str, Any]]:
        now_unix = _now()
        live = snapshot if snapshot is not None else _status()
        evaluation_input = build_evaluation_input(
            project_beads=project_beads,
            launch_proofs=launch_proofs,
            tick_admitted=tick_admitted,
            snapshot=live,
            journal_path=path_str,
            now_unix=now_unix,
        )
        decisions: list[dict[str, Any]] = eval_fn(evaluation_input, now_unix)
        return decisions

    return SaseAdmission(
        journal_path=journal_path,
        _is_enabled=lambda: True,
        _report_source=_report,
        _grant=_grant,
        _status=_status,
        _reservation=_reservation,
        _revoke=_revoke,
        _evaluate=_evaluate,
    )


def _append_real_launch_proc(
    proc_id: str, *, project: str, bead_id: str, status: str = "running"
) -> None:
    from sase.procs import append_proc
    from sase.procs.models import Proc

    append_proc(
        Proc(
            proc_id=proc_id,
            label=f"Task launch · {bead_id}",
            kind="command",
            status=status,
            command=["sase", "bead", "work", bead_id, "--yes-to-all"],
            cwd="/tmp/leased",
            origin="api",
            created_at="2026-12-19T13:24:41Z",
            log_path=f"/tmp/procs/{proc_id}.log",
            project=project,
            tags=["task", "launch"],
        )
    )


def _write_project_turn(
    projects_dir: Path,
    *,
    timestamp: str,
    name: str,
    pid: int | None,
    workspace_num: int = 7,
    agent_session: str | None = None,
    stopped_at: str | None = None,
    done: dict[str, object] | None = None,
    agent_session_turn: dict[str, object] | None = None,
) -> Path:
    artifact_dir = projects_dir / "demo" / "artifacts" / "ace-run" / timestamp
    artifact_dir.mkdir(parents=True, exist_ok=True)
    meta: dict[str, object] = {
        "name": name,
        "workspace_num": workspace_num,
        "hostname": "athena",
        "model": "opus",
    }
    if pid is not None:
        meta["pid"] = pid
        meta["process_identity"] = f"boot:{pid}"
    if agent_session is not None:
        meta["agent_session"] = agent_session
    if stopped_at is not None:
        meta["stopped_at"] = stopped_at
    if agent_session_turn is not None:
        meta["agent_session_turn"] = agent_session_turn
    (artifact_dir / "agent_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if done is not None:
        (artifact_dir / "done.json").write_text(json.dumps(done), encoding="utf-8")
    return artifact_dir


def _write_project_claims(
    projects_dir: Path, claims: list[tuple[int, int, str]]
) -> None:
    project_file = projects_dir / "demo" / "demo.sase"
    project_file.parent.mkdir(parents=True, exist_ok=True)
    lines = ["RUNNING:"]
    for workspace_num, pid, timestamp in claims:
        lines.append(f"  #{workspace_num} | {pid} | run | demo | {timestamp}")
    project_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_real_bindings_approved_plan_incident_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay the 95s approved-plan startup through actual host bindings."""
    import sase.agent._host_completion_history as host_completion_history
    import sase.agent.host_completion as host_completion
    from sase.core.rust import require_rust_binding
    from sase.procs import update_proc

    journal = tmp_path / "approved_launch.sqlite"
    clock = Clock()
    h = Harness(tmp_path / "dispatch.sqlite", clock)
    h.admission = _real_admission(journal, clock)
    h.host_completion = SaseHostCompletion()
    h.block["gateway"] = {"gate_id": True}

    projects_dir = tmp_path / "projects"
    named_agents: dict[str, Any] = {}
    for module in (host_completion, host_completion_history):
        monkeypatch.setattr(module, "projects_root", lambda: projects_dir)
    monkeypatch.setattr(
        host_completion_history,
        "default_agent_artifact_index_path",
        lambda *_a, **_k: tmp_path / "agent_artifact_index.sqlite",
    )
    monkeypatch.setattr(
        host_completion,
        "find_named_agent",
        lambda name, **_k: named_agents.get(name),
    )

    reserve_fn = require_rust_binding("approved_launch_reserve")
    submit_fn = require_rust_binding("approved_launch_mark_submitted")
    launched_fn = require_rust_binding("approved_launch_mark_launched")
    retire_fn = require_rust_binding("approved_launch_retire")

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        req = h.claim_plan("Mirror task images cleanly")
        assert req.bead_id == "bob-cli-1"
        h.approve()
        h.gates_stage()
        h.admission.report(intake="on", unreviewed=0)

        # Core evaluator admits the open plan bead; TaskTriage reserves & submits.
        decisions = h.admission.evaluate(
            project_beads=[
                {"project": BOB_CLI, "issues": list(h.beads.issues(BOB_CLI))}
            ]
        )
        assert [d["verdict"] for d in decisions] == ["admit"]
        submitted_launches = 0
        reserved_at = _unix(h)
        reserve_fn(str(journal), BOB_CLI, req.request_id, req.bead_id, reserved_at)
        _append_real_launch_proc(
            "proc-plan-1", project=BOB_CLI, bead_id=req.bead_id, status="running"
        )
        submit_fn(str(journal), BOB_CLI, req.request_id, "proc-plan-1", reserved_at)
        submitted_launches += 1

        # 95-second startup: interrupt & reopen between submission and proof.
        for idx, step in enumerate((0, 30, 35, 30)):
            h.clock.advance(seconds=step)
            if idx == 2:
                h.reopen()
            counts = h.harvest()
            current = h.request(req.bead_id)
            assert current.state is S.CLAIMED
            assert current.note_state == "queued"
            assert counts.get("unproven", 0) == 0
            assert counts.get("acked", 0) == 0
            assert h.vault.note(req.bead_id) == ("queued", "")
        assert submitted_launches == 1
        assert h.notifier.posts == []
        assert h.launcher.submits == []

        # Worker starts without running.json, bead moves in_progress, proc exits 0.
        h.clock.advance(seconds=15)
        h.beads.set_status(req.bead_id, "in_progress")
        root_dir = _write_project_turn(
            projects_dir,
            timestamp="20261219082555",
            name=req.bead_id,
            pid=proc.pid,
        )
        assert not (root_dir / "running.json").exists()
        _write_project_claims(projects_dir, [(7, proc.pid, "20261219082555")])
        named_agents[req.bead_id] = SimpleNamespace(
            name=req.bead_id, artifacts_dir=str(root_dir)
        )
        h.agents.seed(req.bead_id, is_live=True, artifacts_dir=root_dir)
        update_proc("proc-plan-1", status="success", exit_code=0)

        # Core settlement classifies the in-progress reservation as launch_proven.
        h.admission.report(intake="on", unreviewed=0)
        settle = h.admission.evaluate(
            project_beads=[
                {"project": BOB_CLI, "issues": list(h.beads.issues(BOB_CLI))}
            ],
            launch_proofs=[
                {
                    "project": BOB_CLI,
                    "bead_id": req.bead_id,
                    "live_agent_named_bead": True,
                    "done_marker_exists": False,
                }
            ],
        )
        assert settle[0]["verdict"] == "retire"
        assert settle[0]["reason_code"] == "launch_proven"
        launched_fn(str(journal), BOB_CLI, req.request_id, None, None)
        retire_fn(str(journal), BOB_CLI, req.request_id)

        # Interrupt & reopen between proof and note write: first update fails,
        # ledger persists LAUNCHED, next harvest retries note write without relaunching.
        h.vault.fail_next["update"] = "transient"
        h.harvest()
        proved = h.request(req.bead_id)
        assert proved.state is S.LAUNCHED
        assert proved.acknowledged
        assert proved.launch_proc_id == "proc-plan-1"
        assert h.vault.note(req.bead_id) == ("queued", "")
        h.reopen()
        h.harvest()
        assert h.vault.note(req.bead_id) == ("running", "")
        assert h.notifier.posts == []
        assert h.launcher.submits == []

        # Pending plan gate -> Needs you (plan approval) with gate_id, then
        # running coder successor without running.json -> Running.
        _write_project_turn(
            projects_dir,
            timestamp="20261219082555",
            name=req.bead_id,
            pid=proc.pid,
            done={"outcome": "completed", "model": "opus"},
        )
        _write_project_turn(
            projects_dir,
            timestamp="20261219083000",
            name=f"{req.bead_id}--plan",
            pid=None,
            agent_session=req.bead_id,
            agent_session_turn={
                "kind": "gate",
                "id": "g-plan-1",
                "state": "pending",
                "gate": {
                    "kind": "plan_approval",
                    "notification_id": "n-plan-1",
                },
            },
        )
        h.harvest()
        assert h.vault.note(req.bead_id) == ("needs_you", "plan approval")
        assert h.vault.claims[req.bead_id]["gate_id"] == "n-plan-1"

        coder_dir = _write_project_turn(
            projects_dir,
            timestamp="20261219083200",
            name=f"{req.bead_id}--1",
            pid=proc.pid,
            agent_session=req.bead_id,
        )
        assert not (coder_dir / "running.json").exists()
        _write_project_claims(projects_dir, [(7, proc.pid, "20261219083200")])
        h.harvest()
        assert h.vault.note(req.bead_id) == ("running", "")

        # Approved child epic with a live phase (also without running.json).
        epic_id = "bob-cli-epic"
        phase_id = "bob-cli-epic.1"
        h.beads.seed(
            BOB_CLI,
            StoredBead(
                id=epic_id,
                title="Child epic",
                description="",
                external_ref="",
                fields={},
                size="large",
                issue_type="plan",
                parent_id=req.bead_id,
                status="in_progress",
            ),
        )
        h.beads.seed(
            BOB_CLI,
            StoredBead(
                id=phase_id,
                title="Phase 1",
                description="",
                external_ref="",
                fields={},
                size="medium",
                issue_type="phase",
                parent_id=epic_id,
                status="in_progress",
            ),
        )
        phase_dir = _write_project_turn(
            projects_dir,
            timestamp="20261219083500",
            name=phase_id,
            pid=proc.pid,
            workspace_num=8,
        )
        assert not (phase_dir / "running.json").exists()
        _write_project_claims(
            projects_dir,
            [(7, proc.pid, "20261219083200"), (8, proc.pid, "20261219083500")],
        )
        named_agents[phase_id] = SimpleNamespace(
            name=phase_id, artifacts_dir=str(phase_dir)
        )
        h.harvest()
        assert h.vault.note(req.bead_id) == ("running", "")
        assert h.vault.claims[req.bead_id]["progress"] == "Epic · 0/1"

        # Temporary lookup gap after Running: writes nothing (no false heartbeat,
        # no terminal unknown, no false Review).
        before_facts = dict(h.vault.facts(req.bead_id))
        before_updates = [call for call in h.vault.calls if call[0] == "update"]
        named_agents.pop(phase_id, None)
        h.clock.advance(seconds=120)
        h.harvest()
        assert h.vault.note(req.bead_id) == ("running", "")
        assert h.vault.facts(req.bead_id) == before_facts
        assert [call for call in h.vault.calls if call[0] == "update"] == before_updates
        assert all(
            call[3] != "unknown" for call in h.vault.calls if call[0] == "update"
        )
        assert h.request(req.bead_id).state is S.LAUNCHED
        assert h.notifier.posts == []
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        h.ledger.close()


class _Triage:
    """The host's own admission pass over *h*'s beads, clock, and journal.

    Only the checkout and the worker are simulated: a submit records a real
    proc row, after the pass's own callback has written the journal marker.
    """

    def __init__(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
        import sase.scripts._bead_task_triage_admission as admission
        from sase.bead.approved_launch import approved_launch_journal_path
        from sase.core.rust import require_rust_binding

        self.h = h
        self.admission = admission
        self.monkeypatch = monkeypatch
        self.journal = approved_launch_journal_path()
        self.submits: list[str] = []
        status_fn = require_rust_binding("approved_launch_status")
        retire_fn = require_rust_binding("approved_launch_retire")
        path = str(self.journal)
        for name, value in {
            "_flag_enabled": lambda: True,
            "_launch_fact_records": lambda _projects: [],
            "_read_project_beads": lambda _log, _stores: [
                {"project": BOB_CLI, "issues": h.beads.issues(BOB_CLI)}
            ],
            "_submit_task_launch": self._submit,
            "current_time_unix": lambda: _unix(h),
            "retire_grant": lambda project, request: retire_fn(path, project, request),
            "status": lambda: status_fn(path),
        }.items():
            monkeypatch.setattr(admission, name, value)

    def _submit(self, project: str, bead_id: str, before_submit: Any) -> Any:
        proc_id = f"proc-{len(self.submits) + 1}"
        before_submit(proc_id)
        self.submits.append(bead_id)
        _append_real_launch_proc(proc_id, project=project, bead_id=bead_id)
        return SimpleNamespace(proc_id=proc_id)

    def run(self) -> dict[str, int]:
        def _log(_message: str) -> None: ...

        runtime = SimpleNamespace(
            name="approved_launch_admission",
            log=SimpleNamespace(info=_log, warning=_log),
        )
        counts: dict[str, int] = self.admission.run_approved_launch_admission(
            runtime, inventory_stores=[]
        )
        return counts

    def run_killed_before_submit(self) -> None:
        """Reserve in a child process that SIGKILL ends during its checkout."""

        def _die(*_args: object) -> None:
            os.kill(os.getpid(), signal.SIGKILL)

        with self.monkeypatch.context() as patch:
            patch.setattr(self.admission, "_submit_task_launch", _die)
            child = multiprocessing.get_context("fork").Process(target=self.run)
            child.start()
            child.join(timeout=30)
        assert child.exitcode == -signal.SIGKILL


def _killed_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Harness, _Triage, Request]:
    """A granted launch whose triage pass was killed right after reserving it."""
    clock = Clock()
    h = Harness(tmp_path / "dispatch.sqlite", clock)
    triage = _Triage(h, monkeypatch)
    h.admission = _real_admission(triage.journal, clock)
    h.claim("Water")
    h.approve()
    h.gates_stage()
    h.admission.report(intake="on", unreviewed=0)
    triage.run_killed_before_submit()
    req = h.request()
    reservation = h.admission.reservation(BOB_CLI, req.request_id)
    assert reservation["state"] == "reserved"
    assert reservation["submit_phase"] == "preparing"
    return h, triage, req


def test_real_bindings_restart_mid_launch_resumes_once_without_an_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bob-cli-12d incident: a restart killed triage before its submit."""
    h, triage, req = _killed_launch(tmp_path, monkeypatch)
    notes: list[tuple[str, str]] = []

    def _tick(seconds: int) -> None:
        h.clock.advance(seconds=seconds)
        h.admission.report(intake="on", unreviewed=0)
        h.harvest()
        notes.append(h.vault.note("bob-cli-1"))

    try:
        _tick(65)
        for _ in range(4):
            _tick(60)
        assert triage.submits == []

        assert triage.run()["admitted"] == 1
        _tick(20)
        assert h.request().state is S.CLAIMED

        h.beads.set_status("bob-cli-1", "in_progress")
        h.agents.seed("bob-cli-1", is_live=True, artifacts_dir=_meta(tmp_path / "run"))
        _tick(40)
        assert triage.run() == {"admission_retired": 1}
        _tick(60)

        assert notes == [("queued", "")] * 6 + [("running", "")] * 2
        assert triage.submits == ["bob-cli-1"]
        assert h.notifier.posts == []
        assert h.request().launch_proc_id == "proc-1"
        settled = h.admission.reservation(BOB_CLI, req.request_id)
        assert settled["state"] == "launched"
        assert [row["count"] for row in h.admission.status()["daily_counts"]] == [1]
    finally:
        h.ledger.close()


def test_real_bindings_expired_resume_alerts_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's window, not the bridge, decides when a launch needs a human."""
    h, triage, req = _killed_launch(tmp_path, monkeypatch)
    try:
        h.clock.advance(seconds=900)
        h.admission.report(intake="on", unreviewed=0)
        h.harvest()
        assert h.vault.note("bob-cli-1") == ("queued", "")
        assert h.notifier.posts == []

        for _ in range(3):
            h.clock.advance(seconds=1)
            h.harvest()
            assert h.request().state is S.HELD
            assert h.vault.note("bob-cli-1") == ("held", UNPROVEN)
        assert [post["key"] for post in h.notifier.posts] == [
            f"launch_unproven:{req.request_id}"
        ]
        assert triage.run() == {"admission_held": 1}
        assert triage.submits == []
    finally:
        h.ledger.close()


def test_real_bindings_lost_ack_reopen_single_alert_and_late_proof(
    tmp_path: Path,
) -> None:
    """Lost ack: 60s durable grace across reopen, one alert, then late proof.

    The marker says a submit may have happened, so nothing resumes it.
    """
    from sase.core.rust import require_rust_binding

    journal = tmp_path / "approved_launch.sqlite"
    clock = Clock()
    h = Harness(tmp_path / "dispatch.sqlite", clock)
    h.admission = _real_admission(journal, clock)
    reserve_fn = require_rust_binding("approved_launch_reserve")
    submitting_fn = require_rust_binding("approved_launch_mark_submitting")
    try:
        req = h.claim_plan("Lost ack plan")
        assert req.bead_id is not None
        h.approve()
        h.gates_stage()
        reserve_fn(str(journal), BOB_CLI, req.request_id, req.bead_id, _unix(h))
        submitting_fn(str(journal), BOB_CLI, req.request_id, "proc-lost")

        # 30s and 50s across a ledger reopen: grace never restarts.
        h.clock.advance(seconds=30)
        h.harvest()
        assert h.request(req.bead_id).state is S.CLAIMED
        assert h.vault.note(req.bead_id) == ("queued", "")
        assert h.notifier.posts == []

        h.reopen()
        h.clock.advance(seconds=20)
        h.harvest()
        assert h.request(req.bead_id).state is S.CLAIMED
        assert h.notifier.posts == []

        # Past 60s: safe hold, one deduplicated alert across repeated polls.
        h.clock.advance(seconds=15)
        h.harvest()
        held = h.request(req.bead_id)
        assert held.state is S.HELD
        assert held.reason == UNPROVEN
        assert h.vault.note(req.bead_id) == ("held", UNPROVEN)
        assert [post["key"] for post in h.notifier.posts] == [
            f"launch_unproven:{req.request_id}"
        ]
        for _ in range(2):
            h.clock.advance(seconds=60)
            h.harvest()
        assert len(h.notifier.posts) == 1
        assert h.admission.reservation(BOB_CLI, req.request_id)["state"] == "reserved"
        assert h.launcher.submits == []

        # Late proof clears hold and maps Running in the same pass.
        h.beads.set_status(req.bead_id, "in_progress")
        h.host_completion.seed(req.bead_id, "running")
        h.harvest()
        launched = h.request(req.bead_id)
        assert launched.state is S.LAUNCHED
        assert launched.acknowledged
        assert h.vault.note(req.bead_id) == ("running", "")
        assert len(h.notifier.posts) == 1
    finally:
        h.ledger.close()


def test_finished_proc_exit_zero_holds_and_recheck_proof_between_reads_wins(
    tmp_path: Path,
) -> None:
    """Exit zero alone never proves; rechecking fresh proof prevents false alerts."""
    from sase.core.rust import require_rust_binding
    from sase.procs import update_proc

    journal = tmp_path / "approved_launch.sqlite"
    clock = Clock()
    h = Harness(tmp_path / "dispatch.sqlite", clock)
    h.admission = _real_admission(journal, clock)
    reserve_fn = require_rust_binding("approved_launch_reserve")
    submit_fn = require_rust_binding("approved_launch_mark_submitted")
    try:
        req = h.claim_plan("Exit zero without proof")
        assert req.bead_id is not None
        h.approve()
        h.gates_stage()
        now = _unix(h)
        reserve_fn(str(journal), BOB_CLI, req.request_id, req.bead_id, now)
        _append_real_launch_proc(
            "proc-exit0", project=BOB_CLI, bead_id=req.bead_id, status="running"
        )
        submit_fn(str(journal), BOB_CLI, req.request_id, "proc-exit0", now)
        update_proc("proc-exit0", status="success", exit_code=0)

        h.harvest()
        held = h.request(req.bead_id)
        assert held.state is S.HELD
        assert held.reason == UNPROVEN
        assert h.vault.note(req.bead_id) == ("held", UNPROVEN)
        assert len(h.notifier.posts) == 1
    finally:
        h.ledger.close()

    # Proc finishes between initial read and launch_proc_status; recheck catches proof
    # and maps fresh host facts in the same pass with zero alerts.
    h2 = Harness(tmp_path / "dispatch2.sqlite", Clock())
    try:
        req2 = h2.claim("Race proof")[0]
        assert req2.bead_id is not None
        h2.approve()
        h2.gates_stage()
        h2.admission.seed_reservation(
            project=BOB_CLI,
            request_id=req2.request_id,
            bead_id=req2.bead_id,
            state="submitted",
            proc_id="proc-race",
            reserved_at=_unix(h2),
        )
        arts = _meta(tmp_path / "race-run")
        real_status = h2.admission.launch_proc_status

        def _finish_and_start_worker(project: str, bead_id: str, proc_id: str) -> str:
            h2.agents.seed(bead_id, is_live=True, artifacts_dir=arts)
            h2.admission.seed_proc_status(proc_id, "finished")
            return str(real_status(project, bead_id, proc_id))

        h2.admission.launch_proc_status = _finish_and_start_worker
        h2.harvest()
        launched = h2.request(req2.bead_id)
        assert launched.state is S.LAUNCHED
        assert launched.acknowledged
        assert h2.vault.note(req2.bead_id) == ("running", "")
        assert h2.notifier.posts == []
    finally:
        h2.ledger.close()


def test_unavailable_proc_status_and_invalid_timestamps_hold_immediately(
    h: Harness,
) -> None:
    """Unavailable status and invalid timestamps reach the safe path immediately."""
    req = h.claim_plan("Unavailable host")
    assert req.bead_id is not None
    h.approve()
    h.gates_stage()
    now = _unix(h)

    # Unavailable status (missing API / unreadable store) holds even within 60s.
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=req.request_id,
        bead_id=req.bead_id,
        state="submitted",
        proc_id="proc-unavail",
        reserved_at=now - 10,
    )
    h.admission.seed_proc_status("proc-unavail", "unavailable")
    h.harvest()
    assert h.request(req.bead_id).state is S.HELD
    assert h.request(req.bead_id).reason == UNPROVEN
    assert h.vault.note(req.bead_id) == ("held", UNPROVEN)

    # Active proc with invalid/corrupt/future reserved_at cannot hide failure forever.
    for bad_ts in ("bad", 0, -5, now + 600):
        h.ledger.transition(req.request_id, expect=S.HELD, to=S.CLAIMED)
        h.admission.reservations[(BOB_CLI, req.request_id)]["reserved_at"] = bad_ts
        h.admission.seed_proc_status("proc-unavail", "active")
        h.harvest()
        assert h.request(req.bead_id).state is S.HELD
        assert h.request(req.bead_id).reason == UNPROVEN

    # Deduplicated single alert across all uncertainty retries; never writes unknown.
    assert len(h.notifier.posts) == 1
    assert all(call[3] != "unknown" for call in h.vault.calls if call[0] == "update")
    assert h.launcher.submits == []


def test_stale_launched_plan_note_repairs_to_running_needs_you_and_queued(
    tmp_path: Path,
) -> None:
    """A launched plan with a stale held/unproven note repairs accurately."""
    # 1. Verified live verdict -> repairs directly to Running (no spurious Queued).
    h_run = Harness(tmp_path / "run.sqlite", Clock())
    try:
        req = h_run.claim_plan("Stale note live")
        assert req.bead_id is not None
        h_run.approve()
        h_run.gates_stage()
        h_run.ledger.annotate(
            req.request_id,
            expect=S.CLAIMED,
            launch_submitted_at=h_run.clock.now,
            launch_acked_at=h_run.clock.now,
            launch_proc_id="proc-1",
            note_state="held",
            note_reason=UNPROVEN,
        )
        h_run.ledger.transition(req.request_id, expect=S.CLAIMED, to=S.LAUNCHED)
        h_run.vault.set_note_state(req.bead_id, "held", UNPROVEN)
        h_run.admission.seed_reservation(
            project=BOB_CLI,
            request_id=req.request_id,
            bead_id=req.bead_id,
            state="released",
        )
        h_run.host_completion.seed(req.bead_id, "running")
        before = len(h_run.vault.calls)
        h_run.harvest()
        updates = [call for call in h_run.vault.calls[before:] if call[0] == "update"]
        assert h_run.vault.note(req.bead_id) == ("running", "")
        assert [call[3] for call in updates] == ["running"]
        # Subsequent poll still progresses even if admission.reservation fails.
        h_run.admission.fail_next["reservation"] = True
        h_run.harvest()
        assert h_run.vault.note(req.bead_id) == ("running", "")
    finally:
        h_run.ledger.close()

    # 2. Real pending gate -> repairs directly to Needs you with gate_id intact.
    h_gate = Harness(tmp_path / "gate.sqlite", Clock())
    try:
        h_gate.block["gateway"] = {"gate_id": True}
        req = h_gate.claim_plan("Stale note gated")
        assert req.bead_id is not None
        h_gate.approve()
        h_gate.gates_stage()
        h_gate.ledger.annotate(
            req.request_id,
            expect=S.CLAIMED,
            launch_submitted_at=h_gate.clock.now,
            launch_acked_at=h_gate.clock.now,
            launch_proc_id="proc-2",
            note_state="held",
            note_reason=UNPROVEN,
        )
        h_gate.ledger.transition(req.request_id, expect=S.CLAIMED, to=S.LAUNCHED)
        h_gate.vault.set_note_state(req.bead_id, "held", UNPROVEN)
        h_gate.admission.seed_reservation(
            project=BOB_CLI,
            request_id=req.request_id,
            bead_id=req.bead_id,
            state="released",
        )
        h_gate.host_completion.seed(
            req.bead_id, "needs_you", pending_notification_id="n-plan-42"
        )
        before = len(h_gate.vault.calls)
        h_gate.harvest()
        updates = [call for call in h_gate.vault.calls[before:] if call[0] == "update"]
        assert h_gate.vault.note(req.bead_id) == ("needs_you", "plan approval")
        assert h_gate.vault.claims[req.bead_id]["gate_id"] == "n-plan-42"
        assert [call[3] for call in updates] == ["needs_you"]
    finally:
        h_gate.ledger.close()

    # 3. First reliable worker status still pending -> clears obsolete hold to Queued
    #    without claiming liveness (both with legacy release and with bead proof).
    for with_bead_proof, db_name in (
        (False, "pending_rel.sqlite"),
        (True, "pending_proof.sqlite"),
    ):
        h_pend = Harness(tmp_path / db_name, Clock())
        try:
            req = h_pend.claim_plan("Stale note pending")
            assert req.bead_id is not None
            h_pend.approve()
            h_pend.gates_stage()
            h_pend.ledger.annotate(
                req.request_id,
                expect=S.CLAIMED,
                launch_submitted_at=h_pend.clock.now,
                launch_acked_at=h_pend.clock.now,
                launch_proc_id="proc-3",
                note_state="held",
                note_reason=UNPROVEN,
            )
            h_pend.ledger.transition(req.request_id, expect=S.CLAIMED, to=S.LAUNCHED)
            h_pend.vault.set_note_state(req.bead_id, "held", UNPROVEN)
            if with_bead_proof:
                h_pend.beads.set_status(req.bead_id, "in_progress")
            else:
                h_pend.admission.seed_reservation(
                    project=BOB_CLI,
                    request_id=req.request_id,
                    bead_id=req.bead_id,
                    state="released",
                )
            h_pend.host_completion.miss(req.bead_id)
            h_pend.harvest()
            assert h_pend.vault.note(req.bead_id) == ("queued", "")
            assert h_pend.request(req.bead_id).note_state == "queued"
            # Subsequent poll while still pending writes nothing (no false heartbeat,
            # never Bob's terminal unknown).
            before_next = len(h_pend.vault.calls)
            h_pend.clock.advance(seconds=60)
            h_pend.harvest()
            assert [
                call for call in h_pend.vault.calls[before_next:] if call[0] == "update"
            ] == []
            assert all(
                call[3] != "unknown"
                for call in h_pend.vault.calls
                if call[0] == "update"
            )
        finally:
            h_pend.ledger.close()


def test_run_tick_in_approved_mode_grants_instead_of_gating() -> None:
    config = parse_config(
        {
            "dispatch": {"enabled": True, "settle_seconds": 0},
        },
        source="test",
    )
    ledger = Ledger.connect(ledger_path(), clock=lambda: NOON, synchronous="OFF")
    try:
        ledger._set_launch_authority("approved")
    finally:
        ledger.close()
    vault = FakeVault()
    vault.synced_at = NOON
    vault.add("bob.md", tagged("Old"))
    beads = FakeBeads()
    gates = FakeGates()
    launcher = FakeLauncher()
    admission = FakeAdmission()
    directory = Directory()
    agents = FakeAgents()
    notifier = FakeNotifier()
    kwargs: dict[str, Any] = {
        "bob": vault,
        "directory": directory,
        "beads": beads,
        "gates": gates,
        "launcher": launcher,
        "agents": agents,
        "notifier": notifier,
        "admission": admission,
        "clock": lambda: NOON,
    }
    run_tick(config, **kwargs)
    vault.add("bob.md", tagged("New"))
    run_tick(config, **kwargs)
    result = run_tick(config, **kwargs)
    assert result.counts.get("granted", 0) == 1
    assert result.counts.get("gated", 0) == 0
    assert gates.creates == []
    assert launcher.submits == []
    assert beads.all()
    assert vault.note(beads.all()[0].id) == ("queued", "")


# --------------------------------------------------------------------------- #
# A task that moves to another machine before its agent starts
# --------------------------------------------------------------------------- #

MOVED = "moved to apollo · add #agent to run there"


def _move(h: Harness, index: int = 0) -> None:
    h.vault.task("bob.md", index).machine = "apollo"


def _claim_here(h: Harness, *titles: str) -> list[Request]:
    h.vault.machines = ("athena", "apollo")
    return h.claim(*titles)


def _granted_here(h: Harness, *titles: str) -> Request:
    _claim_here(h, *titles)
    h.approve()
    h.gates_stage()
    request = h.request()
    assert request.state is S.CLAIMED and request.grant_state == "granted"
    return request


def _assert_dropped_for_the_move(h: Harness, bead_id: str = "bob-cli-1") -> None:
    """Dropped now, never held or launched, and its bead closed next tick."""
    dropped = h.request(bead_id)
    assert dropped.state is S.DROPPED and dropped.reason == MOVED
    assert dropped.held_since is None
    assert h.vault.note(bead_id) == ("dropped", MOVED)
    h.gates_stage()
    assert h.beads.get(bead_id).status == "closed"
    assert h.beads.get(bead_id).close_reason == MOVED
    assert h.request(bead_id).bead_settled == "closed"
    assert not any(
        call[:2] == ("update", bead_id) and call[3] == "held" for call in h.vault.calls
    )
    # Two days on, nothing is left for triage to approve a second time.
    h.gates_stage(advance=48 * 3600)
    h.harvest()
    assert h.request(bead_id).state is S.DROPPED
    assert h.beads.get(bead_id).status == "closed"
    assert h.launcher.submits == []


@pytest.mark.parametrize("first", ["harvest", "gates"])
def test_a_granted_task_that_moves_is_dropped_never_held(
    h: Harness, first: str
) -> None:
    request = _granted_here(h, "Water")
    _move(h)
    if first == "gates":
        h.gates_stage()
        assert h.request().state is S.CLAIMED
    counts = h.harvest()
    assert counts["dropped"] == 1
    assert h.request().grant_state == "revoked"
    assert h.admission.grants[(BOB_CLI, request.request_id)]["state"] == "revoked"
    _assert_dropped_for_the_move(h)


def test_a_failed_revoke_leaves_the_moved_request_for_the_next_tick(
    h: Harness,
) -> None:
    before = _granted_here(h, "Water")
    _move(h)
    h.admission.fail_next["revoke"] = True
    counts = h.harvest()
    assert counts["deferred"] == 1 and counts.get("dropped", 0) == 0
    after = h.request()
    assert (after.state, after.reason, after.grant_state, after.note_state) == (
        before.state,
        before.reason,
        before.grant_state,
        before.note_state,
    )
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert h.beads.get("bob-cli-1").status == "open"
    assert h.harvest()["dropped"] == 1
    _assert_dropped_for_the_move(h)


def test_a_running_grant_keeps_running_here_when_its_task_moves(
    h: Harness, tmp_path: Path
) -> None:
    request = _granted_here(h, "Water")
    _move(h)
    arts = _meta(tmp_path / "run")
    h.agents.seed(request.bead_id or "", is_live=True, artifacts_dir=arts)
    assert h.harvest().get("dropped", 0) == 0
    # The claiming note stays this machine's to update, wherever the task is.
    assert h.request().state is S.LAUNCHED
    assert h.vault.note("bob-cli-1") == ("running", "")
    h.gates_stage()
    h.harvest()
    assert h.request().state is S.LAUNCHED
    assert h.beads.get("bob-cli-1").status == "open"
    assert not any(call[0] == "revoke" for call in h.admission.calls)


def test_a_submitted_grant_is_not_dropped_when_its_task_moves(h: Harness) -> None:
    request = _granted_here(h, "Water")
    h.admission.seed_reservation(
        project=BOB_CLI,
        request_id=request.request_id,
        bead_id=request.bead_id or "",
        state="submitted",
        proc_id="proc-1",
        reserved_at=_unix(h),
    )
    h.admission.seed_proc_status("proc-1", "active")
    _move(h)
    assert h.harvest().get("dropped", 0) == 0
    assert h.request().state is S.CLAIMED
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert not any(call[0] == "revoke" for call in h.admission.calls)


def test_a_gated_task_that_moves_cancels_its_gate(h: Harness) -> None:
    _claim_here(h, "Water")
    h.gates_stage()
    assert h.request().state is S.GATED and h.gates.pending() == [GATE]
    _move(h)
    assert h.harvest()["dropped"] == 1
    assert h.gates.state(GATE) == "cancelled"
    _assert_dropped_for_the_move(h)


def test_a_moved_gate_that_will_not_cancel_is_retried(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim_here(h, "Water")
    h.gates_stage()
    _move(h)

    def refuse(request_id: str, *, reason: str) -> bool:
        raise SaseApiError("gate_cancel", RuntimeError("injected"))

    with monkeypatch.context() as patch:
        patch.setattr(h.gates, "cancel", refuse)
        counts = h.harvest()
    assert counts["dropped"] == 1 and counts["deferred"] == 1
    assert h.gates.state(GATE) == "pending"
    _assert_dropped_for_the_move(h)
    assert h.gates.state(GATE) == "cancelled"


@pytest.mark.parametrize("still_paused", [True, False])
def test_a_paused_task_that_moves_is_dropped(h: Harness, still_paused: bool) -> None:
    _claim_here(h, "Water")
    h.approve()
    h.block["dispatch"]["enabled"] = False
    assert h.gates_stage()["held"] == 1
    assert h.request().reason == PAUSED
    h.block["dispatch"]["enabled"] = not still_paused
    _move(h)
    h.gates_stage()
    assert h.harvest()["dropped"] == 1
    dropped = h.request()
    assert dropped.state is S.DROPPED and dropped.reason == MOVED
    assert h.vault.note("bob-cli-1") == ("dropped", MOVED)
    h.gates_stage()
    assert h.beads.get("bob-cli-1").status == "closed"
    assert h.admission.grants == {}
    assert h.launcher.submits == []


def test_a_note_another_machine_claimed_is_skipped_and_the_tick_goes_on(
    h: Harness,
) -> None:
    _granted_here(h, "One", "Two")
    _move(h, 0)
    _move(h, 1)
    h.vault.claims["bob-cli-1"]["dispatch_host"] = "apollo"
    counts = h.harvest()
    assert counts["dropped"] == 2 and counts["deferred"] == 1
    assert h.request("bob-cli-1").state is S.DROPPED
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert h.vault.note("bob-cli-2") == ("dropped", MOVED)
    # The gate stage tries the same note again, and skips it the same way.
    assert h.gates_stage()["deferred"] == 1
    assert h.vault.note("bob-cli-1") == ("queued", "")
    assert h.beads.get("bob-cli-1").status == "closed"
    assert h.beads.get("bob-cli-2").status == "closed"
    assert h.launcher.submits == []


# --------------------------------------------------------------------------- #
# A grant that did not change is not written again
# --------------------------------------------------------------------------- #


def _journal_row(h: Harness) -> dict[str, Any]:
    (row,) = h.admission.grants.values()
    return row


def test_a_second_pass_over_the_same_journal_writes_no_request(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    assert h.gates_stage()["granted"] == 1
    before = h.request()
    assert before.granted_at is not None
    h.gates_stage()
    assert h.request() == before  # not even ``updated_at``
    desk = h.desk()
    desk._recover_grant_backed()
    assert h.request() == before


@pytest.mark.parametrize("stage", ["gates_stage", "harvest"])
def test_a_grant_that_changed_in_the_journal_is_written(h: Harness, stage: str) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    before = h.request()
    assert before.granted_at is not None
    _journal_row(h)["granted_at"] += 5
    getattr(h, stage)()
    after = h.request()
    assert after.grant_state == before.grant_state
    assert after.granted_at == before.granted_at + timedelta(seconds=5)


@pytest.mark.parametrize("payload", [{}, {"granted_at": None}])
def test_a_grant_without_a_time_keeps_the_known_one(
    h: Harness, payload: dict[str, Any]
) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    before = h.request()
    h.clock.advance(seconds=60)
    same = persist_owned_grant(h.ledger, before, {"state": "granted", **payload})
    assert same == before == h.request()
    moved = persist_owned_grant(h.ledger, before, {"state": "admitted", **payload})
    assert (moved.grant_state, moved.granted_at) == ("admitted", before.granted_at)
    assert moved.updated_at == h.clock.now


def test_a_request_that_moved_on_still_refuses_the_same_grant(h: Harness) -> None:
    h.claim("Water")
    h.approve()
    h.gates_stage()
    before = h.request()
    h.ledger.transition(before.request_id, expect=S.CLAIMED, to=S.HELD, reason="paused")
    with pytest.raises(StaleStateError):
        persist_owned_grant(h.ledger, before, _journal_row(h))
