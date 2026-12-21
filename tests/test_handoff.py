"""Writer-locked dispatch authority checks, switching, and rollback replay."""

from __future__ import annotations

import json
import time
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from bob_sase import handoff as handoff_module
from bob_sase.commands import run_dispatch_handoff
from bob_sase.handoff import dispatch_handoff
from bob_sase.launch_gate import (
    APPROVED_REFUSED_DETAIL,
    GateMember,
    gate_command,
    gate_spec,
)
from bob_sase.ledger import (
    LAUNCH_ROLLBACK_KEY,
    Ledger,
    ledger_path,
    writer_lock,
)
from bob_sase.sase_api import FakeAdmission, SaseAdmission, SaseApiError
from test_launch_gate import Clock, Harness, S


@pytest.fixture
def setup_handoff(tmp_path: Path) -> Any:
    env = {"SASE_HOME": str(tmp_path)}
    harness = Harness(ledger_path(env), Clock())
    yield env, harness
    harness.ledger.close()


def _claimed(h: Harness, count: int = 1) -> list[Any]:
    return h.claim(*(f"Task {n}" for n in range(count)))


def _grant(
    h: Harness,
    request: Any,
    *,
    state: str = "granted",
    ledger_state: str | None = None,
) -> dict[str, Any]:
    grant = h.admission.seed_grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
        state=state,
    )
    h.ledger.annotate(
        request.request_id,
        expect=request.state,
        grant_state=ledger_state if ledger_state is not None else state,
        granted_at=request.created_at,
    )
    return grant


def _ready_admission(h: Harness) -> FakeAdmission:
    h.admission.enabled = True
    h.admission.paused = False
    return h.admission


def test_check_counts_batch_and_answered_gate_ids_even_when_flag_is_off(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    first, second = _claimed(h, 2)
    h.ledger.stage_gate(first.request_id, expect=S.CLAIMED, gate_request_id="batch-1")
    h.ledger.stage_gate(second.request_id, expect=S.CLAIMED, gate_request_id="batch-1")
    h.ledger.annotate(second.request_id, expect=S.GATED, gate_state="answered")

    result = dispatch_handoff("check", env=env, admission=h.admission)

    assert result["status"] == "busy"
    assert result["pending_gates"] == 1
    assert result["unsubmitted"] == 0
    assert result["flag_enabled"] is False
    assert result["core_reachable"] is True
    assert result["authority"] == "gate"


@pytest.mark.parametrize(
    ("problem", "expected_detail"),
    [
        ("pending_gate", "launch gates have not drained"),
        ("unsubmitted", "unsubmitted approvals remain"),
        ("flag", "approved launch flag is off or unknown"),
        ("flag_unknown", "approved launch flag is off or unknown"),
        ("paused", "core is paused"),
        ("unreachable", "core status is unavailable"),
    ],
)
def test_apply_refuses_each_precondition_without_mutating_authority(
    setup_handoff: Any, problem: str, expected_detail: str
) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    _ready_admission(h)
    if problem == "pending_gate":
        h.ledger.stage_gate(request.request_id, expect=S.CLAIMED, gate_request_id="g-1")
    elif problem == "unsubmitted":
        h.ledger._conn.execute(
            "UPDATE requests SET state = 'launching' WHERE request_id = ?",
            (request.request_id,),
        )
    elif problem == "flag":
        h.admission.enabled = False
    elif problem == "flag_unknown":
        h.admission.flag_status = lambda: None  # type: ignore[attr-defined]
    elif problem == "paused":
        h.admission.paused = True
    elif problem == "unreachable":
        h.admission.fail_next["status"] = True

    result = dispatch_handoff("apply", env=env, admission=h.admission)

    assert result["status"] == "busy"
    assert expected_detail in result["detail"]
    assert result["authority"] == "gate"
    assert h.ledger.launch_authority() == "gate"
    if problem == "flag_unknown":
        assert result["flag_enabled"] is None


def test_apply_switch_is_idempotent_and_replays_launch_and_drop_refuse(
    setup_handoff: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    admission = _ready_admission(h)
    applied = dispatch_handoff("apply", env=env, admission=admission)
    assert applied["status"] == "ok" and applied["authority"] == "approved"
    repeated = dispatch_handoff("apply", env=env, admission=admission)
    assert repeated["status"] == "ok" and repeated["authority"] == "approved"
    monkeypatch.setenv("SASE_HOME", env["SASE_HOME"])

    for option in ("launch", "drop"):
        assert gate_command(option, "old-gate-id") == 0
        line = capsys.readouterr().out
        assert len(line.splitlines()) == 1
        assert json.loads(line) == {
            "status": "refused",
            "detail": APPROVED_REFUSED_DETAIL,
        }
    assert h.ledger.request(request.request_id).state is S.CLAIMED


def test_apply_and_revert_survive_ledger_reopen_and_make_claim_gateable(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    _claimed(h)
    admission = _ready_admission(h)
    applied = dispatch_handoff("apply", env=env, admission=admission)
    assert applied["status"] == "ok" and applied["authority"] == "approved"
    repeated = dispatch_handoff("apply", env=env, admission=admission)
    assert repeated["status"] == "ok" and repeated["authority"] == "approved"

    h.ledger.close()
    h.ledger = Ledger.connect(ledger_path(env), clock=h.clock, synchronous="OFF")
    reverted = dispatch_handoff("revert", env=env, admission=admission)
    assert reverted["status"] == "ok" and reverted["authority"] == "gate"
    assert reverted["rollback_active"] is False
    assert h.ledger.get_meta(LAUNCH_ROLLBACK_KEY) is None

    h.desk().run_stage()
    assert len(h.gates.creates) == 1
    output = StringIO()
    assert run_dispatch_handoff("check", out=output, env=env, admission=admission) == 0
    assert len(output.getvalue().splitlines()) == 1
    assert json.loads(output.getvalue())["status"] == "busy"
    # The one gate remains pending after its staging pass.
    h.gates.answer(h.gates.creates[0])
    h.desk().answer("launch", h.gates.creates[0])
    h.desk().run_stage()
    assert len(h.gates.creates) == 1


def test_revert_keeps_an_active_cmdsub_confirmation_gate(setup_handoff: Any) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    gate_id = f"bob-launch-{request.bead_id}"
    h.ledger._conn.execute(
        "UPDATE requests SET requires_cmdsub_gate = 1, "
        "sase_block_digest = ? WHERE request_id = ?",
        ("sha256:" + "a" * 64, request.request_id),
    )
    request = h.ledger.stage_gate(
        request.request_id, expect=S.CLAIMED, gate_request_id=gate_id
    )
    h.gates.create(
        gate_spec(
            gate_id,
            [
                GateMember(
                    bead_id=request.bead_id or "",
                    project=request.destination.name,
                    visibility=request.visibility,
                    size=request.effective_size,
                    requires_cmdsub_gate=True,
                    sase_block_text="echo $(hi)\n",
                    sase_block_digest=request.sase_block_digest,
                    block_digest="sha256:" + "b" * 64,
                )
            ],
            command_script=str,
        )
    )
    h.ledger._set_launch_authority("approved")

    reverted = dispatch_handoff("revert", env=env, admission=h.admission)

    assert reverted["status"] == "ok" and reverted["authority"] == "gate"
    assert reverted["pending_gates"] == 1
    assert h.gates.state(gate_id) == "pending"
    assert h.gates.cancels == []


def test_revert_finds_lost_grant_ack_revokes_only_this_bridge_and_clears_claim(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    owned = _grant(h, request, ledger_state="intent")
    foreign = h.admission.seed_grant(
        project="foreign-project",
        bead_id="foreign-bead",
        request_id="foreign-request",
        by="human",
        via="human",
    )
    h.ledger._set_launch_authority("approved")

    result = dispatch_handoff("revert", env=env, admission=h.admission)

    assert result["status"] == "ok" and result["authority"] == "gate"
    assert result["revoked"] == 1
    assert (
        h.admission.grants[(owned["project"], owned["request_id"])]["state"]
        == "revoked"
    )
    assert h.admission.grants[(foreign["project"], foreign["request_id"])] == foreign
    refreshed = h.ledger.request(request.request_id)
    assert refreshed is not None
    assert refreshed.state is S.CLAIMED
    assert refreshed.grant_state is None and refreshed.granted_at is None


def test_handoff_accepts_revoked_journal_grant_with_empty_local_state(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    h.admission.seed_grant(
        project=request.destination.key,
        bead_id=request.bead_id,
        request_id=request.request_id,
        generation=request.generation,
        state="revoked",
    )
    admission = _ready_admission(h)

    checked = dispatch_handoff("check", env=env, admission=admission)
    applied = dispatch_handoff("apply", env=env, admission=admission)
    reverted = dispatch_handoff("revert", env=env, admission=admission)

    assert checked["status"] == "ok"
    assert applied["status"] == "ok" and applied["authority"] == "approved"
    assert reverted["status"] == "ok" and reverted["authority"] == "gate"
    local = h.ledger.request(request.request_id)
    assert local is not None and local.grant_state is None


def test_unresolved_reservation_keeps_rollback_fence_and_blocks_new_grants(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    first, second = _claimed(h, 2)
    _grant(h, first, state="admitted")
    h.admission.seed_reservation(
        project=first.destination.key,
        request_id=first.request_id,
        bead_id=first.bead_id,
        state="reserved",
    )
    h.ledger._set_launch_authority("approved")

    result = dispatch_handoff("revert", env=env, admission=h.admission)

    assert result["status"] == "busy"
    assert result["authority"] == "approved"
    assert result["rollback_active"] is True
    assert h.ledger.get_meta(LAUNCH_ROLLBACK_KEY) == "active"
    assert (
        h.admission.grants[(first.destination.key, first.request_id)]["state"]
        == "admitted"
    )
    before = len([call for call in h.admission.calls if call[0] == "grant"])
    h.desk().run_stage()
    after = len([call for call in h.admission.calls if call[0] == "grant"])
    assert after == before
    assert h.ledger.request(second.request_id).grant_state is None


def test_apply_stays_busy_while_pending_gate_after_leave_gated(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    h.ledger.stage_gate(request.request_id, expect=S.CLAIMED, gate_request_id="g-1")
    h.ledger.transition(
        request.request_id, expect=S.GATED, to=S.REVOKED, reason="handed to triage"
    )
    _ready_admission(h)

    result = dispatch_handoff("apply", env=env, admission=h.admission)

    assert result["status"] == "busy"
    assert result["pending_gates"] == 1
    assert "launch gates have not drained" in result["detail"]
    assert result["authority"] == "gate"
    assert h.ledger.launch_authority() == "gate"


def test_two_grant_revert_keeps_local_fields_until_final_commit(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    first, second = _claimed(h, 2)
    _grant(h, first)
    _grant(h, second)
    h.ledger._set_launch_authority("approved")
    real = h.admission.revoke
    calls = {"n": 0}

    def revoke_second_fails(project: str, request_id: str) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise SaseApiError("admission_revoke", RuntimeError("lost"))
        return real(project, request_id)

    h.admission.revoke = revoke_second_fails  # type: ignore[method-assign]

    interrupted = dispatch_handoff("revert", env=env, admission=h.admission)
    assert interrupted["status"] == "busy"
    assert interrupted["rollback_active"] is True
    assert h.ledger.request(first.request_id).grant_state == "granted"
    assert h.ledger.request(second.request_id).grant_state == "granted"

    h.admission.revoke = real  # type: ignore[method-assign]
    finished = dispatch_handoff("revert", env=env, admission=h.admission)
    assert finished["status"] == "ok" and finished["authority"] == "gate"
    assert finished["revoked"] == 2
    assert h.ledger.request(first.request_id).grant_state is None
    assert h.ledger.request(second.request_id).grant_state is None


def test_launched_reservation_restores_lost_grant_facts(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    grant = _grant(h, request, state="admitted", ledger_state="intent")
    h.admission.seed_reservation(
        project=request.destination.key,
        request_id=request.request_id,
        bead_id=request.bead_id,
        state="launched",
    )
    h.ledger._set_launch_authority("approved")

    result = dispatch_handoff("revert", env=env, admission=h.admission)

    assert result["status"] == "ok" and result["authority"] == "gate"
    assert result["consumed"] == 1
    assert (
        h.admission.grants[(grant["project"], grant["request_id"])]["state"]
        == "admitted"
    )
    restored = h.ledger.request(request.request_id)
    assert restored is not None
    assert restored.grant_state == "admitted"
    assert restored.granted_at is not None


def test_launched_reservation_is_consumed_and_left_for_harvest(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    grant = _grant(h, request, state="admitted")
    h.admission.seed_reservation(
        project=request.destination.key,
        request_id=request.request_id,
        bead_id=request.bead_id,
        state="launched",
    )
    h.ledger._set_launch_authority("approved")

    result = dispatch_handoff("revert", env=env, admission=h.admission)

    assert result["status"] == "ok" and result["authority"] == "gate"
    assert result["consumed"] == 1
    assert (
        h.admission.grants[(grant["project"], grant["request_id"])]["state"]
        == "admitted"
    )
    assert h.ledger.request(request.request_id).grant_state == "admitted"


def test_core_evaluator_does_not_readmit_a_proven_existing_reservation() -> None:
    now = time.time_ns() // 1_000_000_000
    api = SaseAdmission()
    project, bead_id, request_id = "sase", "sase-task-7", "request-7"
    snapshot = {
        "paused": False,
        "grants": [
            {
                "project": project,
                "bead_id": bead_id,
                "request_id": request_id,
                "generation": 1,
                "via": "bob-tag",
                "by": "bridge:bob_sase",
                "granted_at": now,
                "state": "admitted",
            }
        ],
        "reservations": [
            {
                "project": project,
                "request_id": request_id,
                "bead_id": bead_id,
                "state": "launched",
                "proc_id": "proc-7",
                "acked_at": now,
                "reserved_at": now,
                "admitted_day": "2026-12-16",
            }
        ],
        "source_reports": [
            {"via": "bob-tag", "intake": "on", "unreviewed": 0, "observed_at": now}
        ],
        "daily_counts": [],
    }

    decisions = api.evaluate(
        project_beads=[
            {
                "project": project,
                "issues": [
                    {
                        "id": bead_id,
                        "title": "Synthetic",
                        "status": "open",
                        "dependencies": [],
                    }
                ],
            }
        ],
        launch_proofs=[
            {
                "project": project,
                "bead_id": bead_id,
                "live_agent_named_bead": True,
                "done_marker_exists": False,
            }
        ],
        snapshot=snapshot,
    )

    assert len(decisions) == 1
    assert decisions[0]["request_id"] == request_id
    assert decisions[0]["verdict"] != "admit"


def test_lost_revoke_reply_is_reconciled_on_retry_after_reopen(
    setup_handoff: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    grant = _grant(h, request, state="granted", ledger_state="intent")
    h.ledger._set_launch_authority("approved")
    real_clear = handoff_module._clear_revoked_local

    def interrupt_after_journal_revoke(ledger: Ledger, found: Any) -> None:
        raise SaseApiError("local_ack", RuntimeError("private journal detail"))

    monkeypatch.setattr(
        handoff_module, "_clear_revoked_local", interrupt_after_journal_revoke
    )
    first = dispatch_handoff("revert", env=env, admission=h.admission)
    assert first["status"] == "busy" and first["rollback_active"] is True
    assert "private" not in json.dumps(first)
    assert (
        h.admission.grants[(grant["project"], grant["request_id"])]["state"]
        == "revoked"
    )

    h.ledger.close()
    h.ledger = Ledger.connect(ledger_path(env), clock=h.clock, synchronous="OFF")
    monkeypatch.setattr(handoff_module, "_clear_revoked_local", real_clear)
    second = dispatch_handoff("revert", env=env, admission=h.admission)
    assert second["status"] == "ok" and second["authority"] == "gate"
    assert second["revoked"] == 1


def test_reservation_winning_during_revoke_keeps_rollback_busy(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    request = _claimed(h)[0]
    grant = _grant(h, request, ledger_state="intent")
    h.ledger._set_launch_authority("approved")
    real_revoke = h.admission.revoke

    def reserve_then_refuse(project: str, request_id: str) -> dict[str, Any]:
        h.admission.seed_reservation(
            project=project,
            request_id=request_id,
            bead_id=grant["bead_id"],
            state="reserved",
        )
        return real_revoke(project, request_id)

    h.admission.revoke = reserve_then_refuse  # type: ignore[method-assign]

    result = dispatch_handoff("revert", env=env, admission=h.admission)

    assert result["status"] == "busy"
    assert result["authority"] == "approved"
    assert result["rollback_active"] is True
    assert (
        h.admission.reservations[(grant["project"], grant["request_id"])]["state"]
        == "reserved"
    )
    assert h.ledger.get_meta(LAUNCH_ROLLBACK_KEY) == "active"


def test_writer_lock_and_core_failure_are_json_operational_results(
    setup_handoff: Any,
) -> None:
    env, h = setup_handoff
    admission = _ready_admission(h)
    with writer_lock(env):
        locked = dispatch_handoff("check", env=env, admission=admission)
    assert locked["status"] == "busy"
    assert locked["authority"] is None
    assert locked["pending_gates"] is None and locked["unsubmitted"] is None

    admission.fail_next["status"] = True
    output = StringIO()
    assert run_dispatch_handoff("apply", out=output, env=env, admission=admission) == 0
    assert len(output.getvalue().splitlines()) == 1
    failed = json.loads(output.getvalue())
    assert failed["status"] == "busy"
    assert failed["core_reachable"] is False
    assert "Traceback" not in output.getvalue()
    assert "injected" not in output.getvalue()

    output = StringIO()
    assert run_dispatch_handoff("check", out=output, env=env, admission=admission) == 0
    assert len(output.getvalue().splitlines()) == 1
    assert json.loads(output.getvalue())["status"] == "ok"

    h.ledger._set_launch_authority("approved")
    admission.fail_next["status"] = True
    interrupted = dispatch_handoff("revert", env=env, admission=admission)
    assert interrupted["status"] == "busy"
    assert interrupted["rollback_active"] is True
    assert h.ledger.get_meta(LAUNCH_ROLLBACK_KEY) == "active"
    retried = dispatch_handoff("revert", env=env, admission=admission)
    assert retried["status"] == "ok" and retried["authority"] == "gate"


def test_cli_handoff_does_not_load_config_and_prints_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import bob_sase.cli as cli

    def config_failure() -> Any:
        raise RuntimeError("invalid operator config")

    monkeypatch.setattr("bob_sase.config.load_config", config_failure)
    monkeypatch.setattr(
        handoff_module,
        "dispatch_handoff",
        lambda action, **kwargs: {
            "status": "busy",
            "detail": "core status is unavailable",
            "authority": None,
            "pending_gates": None,
            "unsubmitted": None,
            "flag_enabled": None,
            "core_reachable": False,
            "core_paused": None,
        },
    )

    assert cli.main(["dispatch", "handoff"]) == 0
    line = capsys.readouterr().out
    assert len(line.splitlines()) == 1
    assert json.loads(line)["status"] == "busy"
