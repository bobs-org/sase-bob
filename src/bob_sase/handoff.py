"""Writer-locked handoff between launch gates and approved launch."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bob_sase.launch_gate import (
    grant_identity_matches,
    journal_rows,
    persist_owned_grant,
    read_admission_status,
)
from bob_sase.ledger import (
    LAUNCH_ROLLBACK_KEY,
    Ledger,
    LedgerBusyError,
    LedgerError,
    LedgerState,
    open_ledger,
)
from bob_sase.sase_api import ADMISSION_VIA, BRIDGE_BY, Admission, SaseAdmission

S = LedgerState
_ACTIVE_GRANT_STATES = frozenset({"granted", "admitted"})
_KNOWN_GRANT_STATES = frozenset({"granted", "admitted", "retired", "revoked"})


def dispatch_handoff(
    action: str,
    *,
    env: Mapping[str, str] | None = None,
    admission: Admission | None = None,
) -> dict[str, Any]:
    """Check, apply, or revert the authority switch; return sanitized counts only."""
    if action not in {"check", "apply", "revert"}:
        return _result("busy", "unknown handoff action")

    api = admission or SaseAdmission()
    result = _result("busy", "dispatch ledger unavailable")
    try:
        with open_ledger(env) as ledger:
            result["authority"] = ledger.launch_authority()
            result["pending_gates"], result["unsubmitted"] = _drain_counts(ledger)
            result["rollback_active"] = ledger.get_meta(LAUNCH_ROLLBACK_KEY) == "active"
            if (
                action == "revert"
                and result["authority"] == "approved"
                and ledger.get_meta(LAUNCH_ROLLBACK_KEY) != "active"
            ):
                # Fence grants before the first core read, including an
                # unavailable journal response.
                ledger.set_meta(LAUNCH_ROLLBACK_KEY, "active")
                result["rollback_active"] = True
            flag_enabled, core_reachable, core_paused, status = _core_facts(api)
            result.update(
                flag_enabled=flag_enabled,
                core_reachable=core_reachable,
                core_paused=core_paused,
            )
            if action == "check":
                return _check_result(ledger, result)
            if action == "apply":
                return _apply_result(ledger, result)
            return _revert_result(ledger, api, result, status)
    except LedgerBusyError:
        return _result("busy", "dispatch ledger is busy")
    except Exception:
        # This boundary is intentionally counts-only: no exception, path, or
        # journal detail escapes into command output.
        result["status"] = "busy"
        result["detail"] = "handoff could not complete"
        return result


def _check_result(ledger: Ledger, facts: dict[str, Any]) -> dict[str, Any]:
    if facts["authority"] == "approved":
        facts.update(status="ok", detail="authority is already approved")
        return facts
    if facts["authority"] != "gate":
        facts.update(status="busy", detail="launch authority is invalid")
        return facts
    blockers = _precondition_blockers(facts)
    facts.update(
        status="busy" if blockers else "ok",
        detail="; ".join(blockers) if blockers else "handoff preconditions are clear",
    )
    return facts


def _apply_result(ledger: Ledger, facts: dict[str, Any]) -> dict[str, Any]:
    authority = facts["authority"]
    if ledger.get_meta(LAUNCH_ROLLBACK_KEY) == "active":
        facts.update(status="busy", detail="launch rollback is in progress")
        return facts
    if authority == "approved":
        facts.update(status="ok", detail="authority is already approved")
        return facts
    if authority != "gate":
        facts.update(status="busy", detail="launch authority is invalid")
        return facts
    blockers = _precondition_blockers(facts)
    if blockers:
        facts.update(status="busy", detail="; ".join(blockers))
        return facts
    ledger._set_launch_authority("approved")
    facts.update(
        authority="approved", status="ok", detail="authority switched to approved"
    )
    return facts


def _revert_result(
    ledger: Ledger,
    api: Admission,
    facts: dict[str, Any],
    initial_status: Mapping[str, Any] | None,
) -> dict[str, Any]:
    authority = facts["authority"]
    rollback_active = ledger.get_meta(LAUNCH_ROLLBACK_KEY) == "active"
    facts.update(revoked=0, consumed=0, rollback_active=rollback_active)
    if authority == "gate" and not rollback_active:
        facts.update(status="ok", detail="authority is already gate")
        return facts
    if authority != "approved":
        facts.update(status="busy", detail="launch authority is invalid")
        return facts

    # Persist the fence before any journal call. A later tick sees it under the
    # same writer lock and cannot mint another grant if this command is replayed.
    if not rollback_active:
        ledger.set_meta(LAUNCH_ROLLBACK_KEY, "active")
        rollback_active = True
        facts["rollback_active"] = True

    if initial_status is None:
        facts.update(status="busy", detail="core journal is unavailable")
        return facts
    rows, reservations, issue = journal_rows(initial_status)
    if issue:
        facts.update(status="busy", detail=issue)
        return facts

    by_key = {(row["project"], row["request_id"]): row for row in rows}
    reservations_by_key = {
        (row["project"], row["request_id"]): row for row in reservations
    }

    # Validate all bridge-owned entries before changing any of them. A grant
    # without a matching local generation is ambiguous and stays untouched.
    owned: list[tuple[dict[str, Any], Any]] = []
    for row in rows:
        if row.get("via") != ADMISSION_VIA or row.get("by") != BRIDGE_BY:
            continue
        request, issue = _owned_request(ledger, row)
        if issue:
            facts.update(status="busy", detail=issue)
            return facts
        owned.append((row, request))

    # Any request that stopped after persisting intent but before receiving a
    # grant can be released once the full journal snapshot is readable. Every
    # later local grant state must still have its durable journal counterpart.
    for request in ledger.requests():
        key = (request.destination.key, request.request_id)
        journal_row = by_key.get(key)
        if request.grant_state is None:
            if journal_row is not None:
                if (
                    journal_row.get("via") != ADMISSION_VIA
                    or journal_row.get("by") != BRIDGE_BY
                    or not grant_identity_matches(journal_row, request)
                ):
                    facts.update(
                        status="busy",
                        detail="journal grant conflicts with a local request",
                    )
                    return facts
                continue
            reservation = reservations_by_key.get(key)
            if reservation is not None:
                facts.update(
                    status="busy",
                    detail="journal reservation conflicts with a local request",
                )
                return facts
            continue
        if request.grant_state == "intent":
            if journal_row is not None:
                if (
                    journal_row.get("via") != ADMISSION_VIA
                    or journal_row.get("by") != BRIDGE_BY
                ):
                    facts.update(
                        status="busy",
                        detail="journal grant conflicts with local intent",
                    )
                    return facts
                continue
            reservation = reservations_by_key.get(key)
            if reservation is not None:
                facts.update(
                    status="busy",
                    detail="journal reservation conflicts with grant intent",
                )
                return facts
            _clear_ungranted_intent(ledger, request)
            continue
        if journal_row is None:
            facts.update(
                status="busy", detail="local grant is missing from the journal"
            )
            return facts
        if (
            journal_row.get("via") != ADMISSION_VIA
            or journal_row.get("by") != BRIDGE_BY
        ):
            facts.update(
                status="busy", detail="journal grant conflicts with the ledger"
            )
            return facts

    revoked_keys: set[tuple[str, str]] = set()
    consumed_keys: set[tuple[str, str]] = set()
    to_clear: list[str] = []

    def record_progress() -> None:
        facts["revoked"] = len(revoked_keys)
        facts["consumed"] = len(consumed_keys)

    def restore_launched(row: Mapping[str, Any], request: Any) -> bool:
        try:
            persist_owned_grant(ledger, request, row)
        except (TypeError, LedgerError):
            facts.update(status="busy", detail="journal grant identity conflicts")
            return False
        return True

    for row, request in owned:
        key = (row["project"], row["request_id"])
        reservation = reservations_by_key.get(key)
        state = row.get("state")
        reservation_state = None if reservation is None else reservation.get("state")
        if reservation is not None:
            if reservation.get("bead_id") != request.bead_id:
                facts.update(
                    status="busy", detail="journal reservation identity conflicts"
                )
                return facts
            if reservation_state not in {
                "reserved",
                "submitted",
                "launched",
                "released",
            }:
                facts.update(
                    status="busy", detail="journal reservation state is unknown"
                )
                return facts
        if state == "revoked":
            if reservation is not None and reservation_state != "released":
                facts.update(
                    status="busy",
                    detail="a revoked grant has an unresolved reservation",
                )
                return facts
            revoked_keys.add(key)
            record_progress()
            to_clear.append(request.request_id)
            continue
        if state == "retired":
            if reservation_state == "launched":
                if not restore_launched(row, request):
                    return facts
                consumed_keys.add(key)
                record_progress()
            elif reservation is not None and reservation_state != "released":
                facts.update(
                    status="busy",
                    detail="a retired grant has an unresolved reservation",
                )
                return facts
            continue
        if state not in _ACTIVE_GRANT_STATES:
            facts.update(status="busy", detail="journal grant state is unknown")
            return facts

        if reservation_state == "launched":
            # Core only marks this after launch proof. Harvest owns its return.
            if not restore_launched(row, request):
                return facts
            consumed_keys.add(key)
            record_progress()
            continue
        if reservation is not None and reservation_state != "released":
            facts.update(
                status="busy", detail="an approved launch reservation is unresolved"
            )
            return facts
        if state == "admitted" and reservation is None:
            facts.update(
                status="busy", detail="an admitted grant has no reservation record"
            )
            return facts

        revoked = _revoke_one(api, row)
        if revoked is None:
            current = read_admission_status(api)
            current_rows, current_reservations, issue = journal_rows(current)
            if issue:
                facts.update(status="busy", detail="core journal is unavailable")
                return facts
            latest = next(
                (
                    found
                    for found in current_rows
                    if found.get("project") == row["project"]
                    and found.get("request_id") == row["request_id"]
                    and found.get("via") == ADMISSION_VIA
                    and found.get("by") == BRIDGE_BY
                ),
                None,
            )
            if latest is None or latest.get("state") != "revoked":
                facts.update(status="busy", detail="grant revocation is pending")
                return facts
            # Also recheck identity and reservation state after a lost reply.
            latest_request, issue = _owned_request(ledger, latest)
            latest_reservation = next(
                (
                    found
                    for found in current_reservations
                    if found.get("project") == row["project"]
                    and found.get("request_id") == row["request_id"]
                ),
                None,
            )
            if issue or latest_request.request_id != request.request_id:
                facts.update(status="busy", detail="journal grant identity conflicts")
                return facts
            if (
                latest_reservation is not None
                and latest_reservation.get("state") != "released"
            ):
                facts.update(
                    status="busy", detail="an approved launch reservation is unresolved"
                )
                return facts
        else:
            if not _valid_revocation(revoked, row):
                facts.update(
                    status="busy", detail="journal refused to confirm revocation"
                )
                return facts
        revoked_keys.add(key)
        record_progress()
        to_clear.append(request.request_id)

    # Confirm from a fresh journal read immediately before the atomic authority
    # commit. A concurrent reservation or a missed grant keeps the fence active.
    final_status = read_admission_status(api)
    final_rows, final_reservations, issue = journal_rows(final_status)
    if issue:
        facts.update(status="busy", detail="core journal is unavailable")
        return facts
    final_reservations_by_key = {
        (row["project"], row["request_id"]): row for row in final_reservations
    }
    for row in final_rows:
        if row.get("via") != ADMISSION_VIA or row.get("by") != BRIDGE_BY:
            continue
        request, issue = _owned_request(ledger, row)
        if issue:
            facts.update(status="busy", detail=issue)
            return facts
        key = (row["project"], row["request_id"])
        reservation = final_reservations_by_key.get(key)
        reservation_state = None if reservation is None else reservation.get("state")
        if reservation is not None and (
            reservation.get("bead_id") != request.bead_id
            or reservation_state
            not in {"reserved", "submitted", "launched", "released"}
        ):
            facts.update(status="busy", detail="journal reservation identity conflicts")
            return facts
        state = row.get("state")
        if state in _ACTIVE_GRANT_STATES:
            if reservation_state == "launched":
                if not restore_launched(row, request):
                    return facts
                consumed_keys.add(key)
                record_progress()
            else:
                if reservation is not None and reservation_state != "released":
                    facts.update(
                        status="busy",
                        detail="an approved launch reservation is unresolved",
                    )
                    return facts
                if state == "admitted" and reservation is None:
                    facts.update(
                        status="busy",
                        detail="an admitted grant has no reservation record",
                    )
                    return facts
                facts.update(status="busy", detail="eligible approved grants remain")
                return facts
        elif state == "revoked":
            if reservation is not None and reservation_state != "released":
                facts.update(
                    status="busy",
                    detail="a revoked grant has an unresolved reservation",
                )
                return facts
        elif state == "retired":
            if reservation_state == "launched":
                if not restore_launched(row, request):
                    return facts
                consumed_keys.add(key)
                record_progress()
            elif reservation is not None and reservation_state != "released":
                facts.update(
                    status="busy",
                    detail="a retired grant has an unresolved reservation",
                )
                return facts
        else:
            facts.update(status="busy", detail="journal grant state is unknown")
            return facts

    # Local grant fields stay until this fenced transaction commits, so a
    # partial revert can replay without treating a cleared row as a conflict.
    seen_clear: set[str] = set()
    for request_id in to_clear:
        if request_id in seen_clear:
            continue
        seen_clear.add(request_id)
        found = ledger.request(request_id)
        if found is not None:
            _clear_revoked_local(ledger, found)

    # No new gate can be staged until this transaction both changes authority
    # and removes the rollback fence.
    ledger._finish_launch_rollback()
    facts.update(
        revoked=len(revoked_keys),
        consumed=len(consumed_keys),
        authority="gate",
        status="ok",
        detail="authority reverted to gate",
        rollback_active=False,
    )
    return facts


def _drain_counts(ledger: Ledger) -> tuple[int, int]:
    tracked = [
        request
        for request in ledger.requests()
        if request.state is S.GATED or request.gate_state == "pending"
    ]
    gate_ids = {
        request.gate_request_id
        if request.gate_request_id
        else f"missing:{request.request_id}"
        for request in tracked
    }
    unsubmitted = sum(
        request.launch_submitted_at is None for request in ledger.requests(S.LAUNCHING)
    )
    return len(gate_ids), unsubmitted


def _core_facts(
    api: Admission,
) -> tuple[bool | None, bool | None, bool | None, Mapping[str, Any] | None]:
    flag_enabled: bool | None
    flag_status = getattr(api, "flag_status", None)
    try:
        flag_enabled = (
            flag_status() if callable(flag_status) else bool(api.is_enabled())
        )
    except Exception:
        flag_enabled = None
    try:
        status = api.status()
    except Exception:
        return flag_enabled, False, None, None
    if not isinstance(status, Mapping):
        return flag_enabled, False, None, None
    paused = status.get("paused")
    return flag_enabled, True, paused if isinstance(paused, bool) else None, status


def _precondition_blockers(facts: Mapping[str, Any]) -> list[str]:
    blockers: list[str] = []
    if facts.get("pending_gates") != 0:
        blockers.append("launch gates have not drained")
    if facts.get("unsubmitted") != 0:
        blockers.append("unsubmitted approvals remain")
    if facts.get("flag_enabled") is not True:
        blockers.append("approved launch flag is off or unknown")
    if facts.get("core_reachable") is not True:
        blockers.append("core status is unavailable")
    elif facts.get("core_paused") is None:
        blockers.append("core pause state is unknown")
    elif facts.get("core_paused"):
        blockers.append("core is paused")
    return blockers


def _owned_request(ledger: Ledger, grant: Mapping[str, Any]) -> tuple[Any, str | None]:
    project, bead_id, request_id = (
        grant.get("project"),
        grant.get("bead_id"),
        grant.get("request_id"),
    )
    generation = grant.get("generation")
    if (
        not isinstance(project, str)
        or not project
        or not isinstance(bead_id, str)
        or not bead_id
        or not isinstance(request_id, str)
        or not request_id
        or isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 1
    ):
        return None, "journal grant identity is invalid"
    request = ledger.request(request_id)
    if (
        request is None
        or request.destination.key != project
        or request.bead_id != bead_id
        or request.generation != generation
    ):
        return None, "journal grant identity conflicts with the ledger"
    if grant.get("state") not in _KNOWN_GRANT_STATES:
        return None, "journal grant state is unknown"
    return request, None


def _valid_revocation(payload: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    return (
        all(
            payload.get(key) == expected.get(key)
            for key in ("project", "bead_id", "request_id", "generation", "via", "by")
        )
        and payload.get("state") == "revoked"
    )


def _revoke_one(api: Admission, grant: Mapping[str, Any]) -> Mapping[str, Any] | None:
    try:
        return api.revoke(str(grant["project"]), str(grant["request_id"]))
    except Exception:
        return None


def _clear_ungranted_intent(ledger: Ledger, request: Any) -> None:
    current = ledger.request(request.request_id)
    if current is None:
        return
    if current.state is S.HELD and current.held_from is S.CLAIMED:
        current = ledger.transition(current.request_id, expect=S.HELD, to=S.CLAIMED)
    if current.state is S.CLAIMED:
        ledger.annotate(
            current.request_id,
            expect=S.CLAIMED,
            grant_state=None,
            granted_at=None,
        )


def _clear_revoked_local(ledger: Ledger, request: Any) -> None:
    current = ledger.request(request.request_id)
    if current is None:
        return
    if current.grant_state != "revoked":
        ledger.annotate(
            current.request_id,
            expect=current.state,
            grant_state="revoked",
        )
        current = ledger.request(current.request_id)
        assert current is not None
    if current.state is S.HELD and current.held_from is S.CLAIMED:
        current = ledger.transition(current.request_id, expect=S.HELD, to=S.CLAIMED)
    if current.state is S.CLAIMED:
        ledger.annotate(
            current.request_id,
            expect=S.CLAIMED,
            grant_state=None,
            granted_at=None,
        )


def _result(
    status: str,
    detail: str,
    *,
    authority: str | None = None,
    pending_gates: int | None = None,
    unsubmitted: int | None = None,
    flag_enabled: bool | None = None,
    core_reachable: bool | None = None,
    core_paused: bool | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "command": "dispatch.handoff",
        "status": status,
        "detail": detail,
        "authority": authority,
        "pending_gates": pending_gates,
        "unsubmitted": unsubmitted,
        "flag_enabled": flag_enabled,
        "core_reachable": core_reachable,
        "core_paused": core_paused,
    }


__all__ = ["dispatch_handoff"]
