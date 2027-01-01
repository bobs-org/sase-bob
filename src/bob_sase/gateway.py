"""Capability probes and pending-notification-ID resolution for Agent Notes.

``bob_sase.gateway.gate_id`` ships off. When it is on, harvest and the launch
gate publish one opaque SASE notification ID on ``needs_you`` notes (and clear
it on every other state) only when both Bob and sase can honour the contract.
Missing capabilities, an ambiguous set of pending IDs, or a value that is not
an opaque notification ID fail closed: the ``--gate-id`` flag is omitted, or
an empty string is passed so a previous value clears.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

from bob_sase.sase_api import HostCompletionRecord

#: Opaque SASE notification IDs the Agent Note ``gate_id`` key may hold.
_NOTIFICATION_ID: Final = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

#: How the help of ``--resume`` says that it also takes a run that declined nothing.
_CODERLESS_RESUME: Final = "declined without an outcome"


@dataclass(frozen=True)
class GatewaySupport:
    """Whether Bob and sase can publish a pending notification ID."""

    bob_gate_id: bool
    pending_gate: bool

    @property
    def ready(self) -> bool:
        return self.bob_gate_id and self.pending_gate


def opaque_notification_id(value: str | None) -> str:
    """Return ``value`` when it is an opaque notification ID, else ``""``."""
    if not value or not _NOTIFICATION_ID.fullmatch(value):
        return ""
    return value


def resolve_pending_gate_id(
    *,
    state: str,
    completion: HostCompletionRecord | None = None,
    launch_notification_id: str | None = None,
    unique_ids: Sequence[str] | None = None,
) -> str:
    """The ``gate_id`` to pass for one Agent Note write.

    Non-``needs_you`` states always clear. When ``unique_ids`` is provided
    (child-epic phases, research clan members), a single remaining opaque ID
    is published and any other count fails closed. Otherwise the completion's
    ``pending_notification_id`` wins, then the launch-gate notification ID.
    """
    if state != "needs_you":
        return ""
    if unique_ids is not None:
        ids = tuple(
            dict.fromkeys(opaque_notification_id(item) for item in unique_ids if item)
        )
        ids = tuple(item for item in ids if item)
        return ids[0] if len(ids) == 1 else ""
    pending = ""
    if completion is not None:
        pending = opaque_notification_id(
            getattr(completion, "pending_notification_id", None)
        )
    if pending:
        return pending
    return opaque_notification_id(launch_notification_id)


def bob_supports_gate_id(bob: object | None) -> bool:
    """True when ``bob agents update --help`` lists ``--gate-id``."""
    return "--gate-id" in _update_help(bob).split()


def bob_supports_resume(bob: object | None) -> bool:
    """True when this Bob can move a failed card back to an active state."""
    return "--resume" in _update_help(bob).split()


def bob_supports_coderless_resume(bob: object | None) -> bool:
    """True when this Bob can also resume a declined card that has no outcome.

    An older Bob says ``declined`` in other places of the same help, so only the whole
    phrase counts. The help wraps at any space.
    """
    words = _update_help(bob).split()
    return "--resume" in words and _CODERLESS_RESUME in " ".join(words)


def bob_supports_contributions(bob: object | None) -> bool:
    """True when this Bob can show what the other agents of a swarm did."""
    return "--contributions-json" in _update_help(bob).split()


@dataclass(frozen=True)
class ForBeadSupport:
    """Which facts about a named bead this Bob can store."""

    flags: bool
    closed_elsewhere: bool


def detect_for_bead_support(bob: object | None) -> ForBeadSupport:
    """Read both flags and the comma-separated state choices in one probe."""
    text = _update_help(bob)
    return ForBeadSupport(
        flags={"--for-bead", "--for-bead-state"}.issubset(text.split()),
        closed_elsewhere=re.search(r"\bclosed_elsewhere\b", text) is not None,
    )


def bob_supports_for_bead(bob: object | None) -> bool:
    """Whether Bob accepts both bead flags, regardless of the state choices."""
    return detect_for_bead_support(bob).flags


def _update_help(bob: object | None) -> str:
    help_fn = getattr(bob, "agents_update_help", None)
    if not callable(help_fn):
        return ""
    try:
        text = help_fn()
    except Exception:
        return ""
    return text if isinstance(text, str) else ""


def sase_supports_pending_gate() -> bool:
    """True when installed ``HostCompletion`` carries pending-gate fields."""
    try:
        from sase.agent.host_completion import HostCompletion
    except ImportError:
        return False
    fields = getattr(HostCompletion, "__dataclass_fields__", {})
    return "pending_notification_id" in fields


def detect_gateway_support(
    bob: object | None = None,
    *,
    has_bob_gate_id: Callable[[], bool] | None = None,
    has_pending_gate: Callable[[], bool] | None = None,
) -> GatewaySupport:
    """Feature-detect Bob ``--gate-id`` and sase pending-gate identity."""
    return GatewaySupport(
        bob_gate_id=(has_bob_gate_id or (lambda: bob_supports_gate_id(bob)))(),
        pending_gate=(has_pending_gate or sase_supports_pending_gate)(),
    )


__all__ = [
    "ForBeadSupport",
    "GatewaySupport",
    "bob_supports_coderless_resume",
    "bob_supports_contributions",
    "bob_supports_for_bead",
    "bob_supports_gate_id",
    "bob_supports_resume",
    "detect_for_bead_support",
    "detect_gateway_support",
    "opaque_notification_id",
    "resolve_pending_gate_id",
    "sase_supports_pending_gate",
]
