"""What the bridge says and does when SASE refused a launch.

A launch proc can fail before any agent starts. SASE then records why beside that
exact proc, and :func:`read_refusal` returns it. Without such a record the launch
stays unproven: an exit code, a released reservation, or an older SASE proves nothing.

The reason is safe to show. It quotes no task text, command, link or path.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from bob_sase.enforcement import inert_reason
from bob_sase.ledger import LedgerState as S
from bob_sase.sase_api import LaunchRefusal

if TYPE_CHECKING:
    from bob_sase.config import BobSaseConfig
    from bob_sase.ledger import Request

#: How the held or dropped note of a refused launch starts.
NOT_STARTED: Final = "not started: "


def read_refusal(
    admission: Any | None, request: Request, proc_id: object
) -> LaunchRefusal | None:
    """Why the request's exact proc started no agent. ``None`` means unknown."""
    lookup = getattr(admission, "launch_refusal", None)
    if not callable(lookup) or request.bead_id is None:
        return None
    if not isinstance(proc_id, str) or not proc_id.strip():
        return None
    try:
        found = lookup(request.destination.key, request.bead_id, proc_id.strip())
    except Exception:
        return None
    return found if isinstance(found, LaunchRefusal) else None


def is_acknowledged_gate(request: Request) -> bool:
    """A launch from a gate whose proc SASE took, with no proof of a worker yet.

    The acknowledgement covers only the submit, so the proc may still have refused.
    """
    return (
        request.grant_state is None
        and request.acknowledged
        and bool(request.launch_proc_id)
        and (
            request.state is S.LAUNCHING
            or (request.state is S.HELD and request.held_from is S.LAUNCHING)
        )
    )


def refusal_note(refusal: LaunchRefusal) -> str:
    """The note's reason. Bob takes at most 60 characters, prefix included."""
    return inert_reason(f"{NOT_STARTED}{refusal.reason}") or NOT_STARTED.strip(": ")


def is_refusal_note(reason: str | None) -> bool:
    return reason is not None and reason.startswith(NOT_STARTED)


def ends_the_run(refusal: LaunchRefusal) -> bool:
    """Whether the same ``sase`` block would fail again, so Bob drops the run."""
    return refusal.kind == "recipe"


def refusal_alert(
    refusal: LaunchRefusal, *, bead_id: str, host: str, config: BobSaseConfig
) -> str:
    """The full reason, and what to do next."""
    if ends_the_run(refusal):
        return (
            f"Not started: {refusal.reason}. Fix the sase block, then add #agent again."
        )
    hours = timedelta(hours=config.dispatch.held_revoke_hours) // timedelta(hours=1)
    return (
        f"Not started on {host}: {refusal.reason}. When that is resolved, run "
        f"`sase bead work {bead_id}`. After {hours} h it goes to triage."
    )


def unproven_alert(
    *, bead_id: str, host: str, proc_id: str | None, reserved: bool
) -> str:
    """An uncertain launch: where to look, and who can settle it."""
    parts = [f"Held · launch unproven on {host}. Nothing relaunches."]
    if proc_id:
        parts.append(f"See `sase proc show {proc_id}`.")
    if reserved:
        parts.append(
            "If nothing started, run "
            f"`sase bead approved-launch resolve {bead_id}`. "
            "If a worker started, add `--launched`."
        )
    return " ".join(parts)
