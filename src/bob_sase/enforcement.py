"""The return contract and honest Review, behind ``bob_sase.enforcement.enabled``.

The key defaults to off, so spec, worker instructions, and harvest stay
byte-identical to epic 2 until rollout-3. When it is on, new ``bob`` beads
require a return, workers are told to run ``sase bead return``, and harvest
maps notes from the host-completion verdict plus the bead return. Each
generation records whether it was drafted under enforcement, so an in-flight
request keeps epic 2's best-effort Review after the switch flips.

When enforcement is on but the installed sase lacks ``sase bead return`` or
``sase.agent.host_completion``, harvest writes nothing but ``observed_at``
(Checking) and never guesses.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal

from bob_sase.draft import clean_line
from bob_sase.sase_api import BeadRecord, HostCompletionRecord

THIN_REASON_MAX: Final = 60
REASON_NO_RETURN: Final = "ended without a return"
REASON_FINALIZER: Final = "finalizer failed"
REASON_RUN_FAILED: Final = "run failed"

EnforcedState = Literal[
    "running", "needs_you", "review", "review_thin", "declined", "failed"
]


@dataclass(frozen=True)
class EnforcementSupport:
    """Whether the installed sase can honour the return contract."""

    bead_return: bool
    host_completion: bool

    @property
    def ready(self) -> bool:
        return self.bead_return and self.host_completion


@dataclass(frozen=True)
class EnforcedMapping:
    """The agent-note write one host verdict and bead return map to."""

    state: EnforcedState | None
    reason: str | None
    checking: bool = False
    write_return: bool = False


def detect_enforcement_support(
    *,
    has_bead_return: Callable[[], bool] | None = None,
    has_host_completion: Callable[[], bool] | None = None,
) -> EnforcementSupport:
    """Feature-detect ``sase bead return`` and ``sase.agent.host_completion``."""
    return EnforcementSupport(
        bead_return=(has_bead_return or _has_bead_return)(),
        host_completion=(has_host_completion or _has_host_completion)(),
    )


def map_enforced_note(
    completion: HostCompletionRecord | None,
    bead: BeadRecord | None,
) -> EnforcedMapping:
    """Map a host-completion verdict and the bead's return to one note write.

    ``completion is None`` is "no lookup available": Checking.
    """
    if completion is None or completion.verdict in {"unknown", ""}:
        return EnforcedMapping(None, None, checking=True)
    verdict = completion.verdict
    if verdict == "running":
        return EnforcedMapping("running", None)
    if verdict == "needs_you":
        return EnforcedMapping("needs_you", "waiting")
    if verdict == "finalizer_failed":
        return EnforcedMapping("failed", REASON_FINALIZER)
    if verdict == "failed":
        host_reason = inert_reason(completion.outcome)
        if host_reason and host_reason not in {"completed", "failed"}:
            return EnforcedMapping("failed", host_reason)
        return EnforcedMapping("failed", REASON_RUN_FAILED)
    if verdict != "settled":
        return EnforcedMapping(None, None, checking=True)

    recorded = None if bead is None else bead.return_record
    if recorded is not None and recorded.declined:
        return EnforcedMapping(
            "declined",
            inert_reason(recorded.summary) or inert_reason(recorded.no_evidence),
            write_return=True,
        )
    if bead is not None and bead.closed_done and recorded is not None:
        if recorded.has_evidence:
            return EnforcedMapping("review", None, write_return=True)
        return EnforcedMapping(
            "review_thin",
            inert_reason(recorded.no_evidence),
            write_return=True,
        )
    return EnforcedMapping(
        "failed", REASON_NO_RETURN, write_return=recorded is not None
    )


def inert_reason(text: str | None, *, limit: int = THIN_REASON_MAX) -> str | None:
    """One line of reason text, links stripped, at most ``limit`` characters."""
    if text is None:
        return None
    line = clean_line(text)
    if not line:
        return None
    if len(line) > limit:
        return line[: limit - 1].rstrip() + "…"
    return line


def _has_bead_return() -> bool:
    try:
        import sase.bead.cli_crud_return  # noqa: F401
    except ImportError:
        return False
    return True


def _has_host_completion() -> bool:
    try:
        from sase.agent.host_completion import lookup
    except ImportError:
        return False
    return callable(lookup)


__all__ = [
    "REASON_FINALIZER",
    "REASON_NO_RETURN",
    "REASON_RUN_FAILED",
    "THIN_REASON_MAX",
    "EnforcedMapping",
    "EnforcementSupport",
    "detect_enforcement_support",
    "inert_reason",
    "map_enforced_note",
]
