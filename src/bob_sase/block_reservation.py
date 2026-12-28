"""Keep a reserved ``sase`` recipe intact across recovery, binding, and launch.

A reservation pins one generation's exact ``sase`` block digest (or the
block's absence), its derived mode, bead size, research linker, ``$(...)``
gate flag, destination, and exposure. Every later step that reuses a draft,
adopts a recovered bead, binds a pending generation, or launches compares the
live task and the stored bead against that reservation through these shared
checks, so an edit can replace an unused draft without changing its audience
or launching a stale recipe.

These checks only hash block text; nothing here returns, logs, or quotes it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from bob_sase.errors import BobCommandError
from bob_sase.ledger import LedgerState as S
from bob_sase.ledger.rows import CHANGED
from bob_sase.models import (
    CLOSED_LANES,
    AgentRequest,
    moved_reason,
    owner_of,
    sase_block_digest,
)
from bob_sase.sase_api import SaseApiError, live_updates_on
from bob_sase.scan import INVALID_INSTRUCTIONS, classify
from bob_sase.task_types import BOB_TASK_TYPE, request_tag_mode

if TYPE_CHECKING:
    from collections.abc import Sequence

    from bob_sase.config import BobSaseConfig
    from bob_sase.intake import Directory, IntakeBob
    from bob_sase.ledger import Ledger, Request
    from bob_sase.sase_api import BeadRecord, Beads
    from bob_sase.scan import ScanItem

#: Hold reasons for a live re-check that no longer qualifies the reservation.
NOT_DISPATCHABLE: Final = "not dispatchable: route unavailable"
DESTINATION_CHANGED: Final = "destination changed"
VISIBILITY_CHANGED: Final = "visibility changed"
PUBLIC_OUTPUT_OFF: Final = "public output off"
STORE_VISIBILITY_UNKNOWN: Final = "store visibility unknown"
PRIVATE_SOURCE: Final = "private source"
EMAIL_UNREADABLE: Final = "bob cannot read the email"
EMAIL_NEEDS_PRIVATE: Final = "email needs a private project"
INSTRUCTIONS_UNREADABLE: Final = "agent instructions unreadable"
BEAD_CHANGED: Final = "bead changed"

_REFUSAL_REASONS: Final = {
    "public_store": PUBLIC_OUTPUT_OFF,
    "store_unknown": STORE_VISIBILITY_UNKNOWN,
    "private_source": PRIVATE_SOURCE,
    "gmail": EMAIL_UNREADABLE,
    "gmail_private_required": EMAIL_NEEDS_PRIVATE,
    "destination_changed": DESTINATION_CHANGED,
    "visibility_changed": VISIBILITY_CHANGED,
    INVALID_INSTRUCTIONS: INSTRUCTIONS_UNREADABLE,
}


def refusal_hold_reason(item: ScanItem) -> str:
    """Return a short refusal reason without using its possibly private text."""
    if not item.refusals:
        return NOT_DISPATCHABLE
    code = item.refusals[0].code
    known = _REFUSAL_REASONS.get(code)
    if known is not None:
        return known
    # Refusal codes are machine identifiers, but bound and normalize them so
    # even a malformed extension cannot exceed Bob's note-reason limit.
    safe_code = re.sub(r"[^a-z0-9_-]", "_", str(code).lower())[:42] or "unknown"
    return f"not dispatchable: {safe_code}"


def recipe_required(request: Request) -> bool:
    """Whether a stored plan/research generation lacks its required recipe."""
    return request.mode in ("plan", "research") and request.sase_block_digest is None


def recipe_recovery_reason(request: Request) -> str:
    """Actionable hold reason for an unlaunched legacy mode without a recipe."""
    recipe = "#plan" if request.mode == "plan" else "#research_swarm"
    return (
        f"recipe required: keep #agent and restore a bare sase block with "
        f"{recipe} before retrying"
    )


def recheck_mode(request: Request) -> str | None:
    """The ``mode`` a live re-classification of ``request`` should pin.

    A legacy request keeps its reserved mode, since its claim consumed the
    tag. A reserved recipe re-derives everything from the live task, exactly
    as intake classified it, so an edited or removed block cannot inherit the
    reserved mode.
    """
    return None if request.sase_block_digest is not None else request.mode


def live_block_matches(request: Request, line: AgentRequest) -> bool:
    """The live task carries exactly the reserved recipe (or none, as reserved)."""
    block = line.sase_block
    digest = request.sase_block_digest
    if digest is None:
        return block.is_absent
    return (
        block.is_present
        and isinstance(block.text, str)
        and block.revision == digest
        and sase_block_digest(block.text) == digest
    )


def stored_block_matches(request: Request, fields: Mapping[str, Any]) -> bool:
    """A bead's stored block and digest are exactly the reserved recipe.

    A legacy reservation's bead must carry neither field.
    """
    digest = request.sase_block_digest
    if digest is None:
        return "sase_block" not in fields and "sase_block_digest" not in fields
    text = fields.get("sase_block")
    return (
        fields.get("sase_block_digest") == digest
        and isinstance(text, str)
        and sase_block_digest(text) == digest
    )


def bead_recipe_matches(request: Request, bead: BeadRecord) -> bool:
    """The stored bead still carries the reserved recipe and its derived facts.

    For a reserved block this also checks the stored size and research linker
    the recipe derived. Legacy beads keep their mode-derived facts unchecked.
    """
    if not stored_block_matches(request, bead.fields):
        return False
    if request.sase_block_digest is None:
        return True
    if bead.size and bead.size != request.effective_size:
        return False
    linker = bead.fields.get("research_linker") == "true"
    return linker == (request.mode == "research" and request.research_linker)


def reservation_drift(request: Request, item: ScanItem) -> str | None:
    """Why the live classification ``item`` no longer matches ``request``.

    ``None`` means the live task still qualifies for exactly the reserved
    recipe, destination, and exposure. A changed recipe (edited, removed, or
    added block, or any derived fact) is ``task changed``; a route or exposure
    change keeps its specific reason.

    A bead keeps the instructions it was drafted with, so once ``request`` has one,
    a parent note whose instructions became unreadable no longer stops it.
    """
    if recipe_required(request):
        return recipe_recovery_reason(request)
    if not live_block_matches(request, item.request):
        return CHANGED
    if item.route is not None and item.route.project.key != request.destination.key:
        return DESTINATION_CHANGED
    if request.bead_id is not None:
        others = (r for r in item.refusals if r.code != INVALID_INSTRUCTIONS)
        item = replace(item, refusals=tuple(others))
    if item.refusals:
        return refusal_hold_reason(item)
    if item.route is None or item.store is None:
        return NOT_DISPATCHABLE
    if item.store.visibility != request.visibility:
        return VISIBILITY_CHANGED
    if (
        item.sase_block_digest != request.sase_block_digest
        or item.effective_mode != request.mode
        or item.size != request.effective_size
        or item.requires_cmdsub_gate != request.requires_cmdsub_gate
        or item.research_linker != request.research_linker
    ):
        return CHANGED
    return None


GONE_CODES: Final = frozenset(
    {"task_not_found", "task_closed", "not_a_task", "invalid_locator"}
)
SETTINGS_CHANGED: Final = "dispatch settings changed"
CLAIM_FOUND: Final = "claim already recorded"
ID_COLLISION: Final = "ID collision"


def read_anchor(bob: IntakeBob, request: Request) -> AgentRequest | None:
    """A missing targeted read cannot overrule a tag Bob still lists."""
    try:
        return bob.request_for_task(request.anchor)
    except BobCommandError as exc:
        if exc.error_code not in GONE_CODES:
            raise
    report = bob.requests()
    if report.warnings or any(
        (line.locator == request.anchor and line.mode)
        or request.bead_id in line.link_stems
        for line in report.requests
    ):
        raise SaseApiError("inconsistent_task_read")
    return None


def line_moved_on(request: Request, line: AgentRequest | None, *, live: bool) -> bool:
    """Only authored intent matters here. A warning also changes the full digest."""
    return (
        line is None
        or line.lane in CLOSED_LANES
        or line.mode != request_tag_mode(request.mode)
        or not live_block_matches(request, line)
        or (not live and line.intent_digest != request.intent_digest)
    )


@dataclass(frozen=True)
class Recheck:
    line: AgentRequest | None
    item: ScanItem | None
    reason: str | None = None
    withdraw: bool = False


def recheck(
    request: Request,
    line: AgentRequest | None,
    *,
    directory: Directory,
    config: BobSaseConfig,
    capabilities: Any,
    analyzer: Any,
) -> Recheck:
    """Check the intended audience before allowing a still-tagged edit to restart."""
    if line is not None and not owner_of(line).owned:
        return Recheck(line, None, moved_reason(owner_of(line)), True)
    linked = line is not None and request.bead_id in line.link_stems
    if (
        line is None
        or line.lane in CLOSED_LANES
        or (not linked and line.mode != request_tag_mode(request.mode))
    ):
        return Recheck(line, None, CHANGED, True)
    item = classify(
        line,
        projects=directory.projects(),
        config=config,
        visibility=directory.visibility,
        mode=recheck_mode(request),
        capabilities=capabilities,
        analyzer=analyzer,
    )
    if item.route is not None and item.route.project.key != request.destination.key:
        return Recheck(line, item, DESTINATION_CHANGED)
    exposure = tuple(
        r
        for r in item.refusals
        if r.code
        in {
            "public_store",
            "store_unknown",
            "private_source",
            "gmail_private_required",
            "destination_changed",
            "visibility_changed",
        }
    )
    if exposure:
        return Recheck(
            line, item, refusal_hold_reason(replace(item, refusals=exposure))
        )
    if item.route is None or item.store is None:
        return Recheck(line, item, refusal_hold_reason(item))
    if item.store.visibility != request.visibility:
        return Recheck(line, item, VISIBILITY_CHANGED)
    # A bind may already have consumed the tag. Let Bob finish that exact bind.
    if not linked and line_moved_on(request, line, live=live_updates_on(config)):
        return Recheck(line, item, CHANGED, True)
    reason = reservation_drift(request, item)
    if reason == CHANGED and live_block_matches(request, line):
        reason = SETTINGS_CHANGED
    return Recheck(line, item, reason)


def adoptable(
    ledger: Ledger, request: Request, matches: Sequence[BeadRecord]
) -> BeadRecord | None:
    """One matching Bob draft, with no other ledger owner."""
    if len(matches) != 1 or not request.digest_ok:
        return None
    match = matches[0]
    if (
        match.external_ref != request.external_ref
        or match.task_type != BOB_TASK_TYPE
        or match.fields.get("request_digest") != request.digest12
        or match.fields.get("mode", "direct") != request.mode
        or match.fields.get("generation") != str(request.generation)
        or not bead_recipe_matches(request, match)
    ):
        return None
    owner = ledger.request_for_bead(match.id)
    if owner is not None and owner.request_id != request.request_id:
        return None
    return match


def withdraw_unused(
    request: Request,
    check: Recheck,
    *,
    ledger: Ledger,
    bob: IntakeBob,
    beads: Beads,
) -> str | None:
    """Withdraw only on positive evidence. Return the reason to hold otherwise."""
    line = check.line
    if not check.withdraw or not request.can_withdraw:
        return check.reason or CHANGED
    if not request.digest_ok:
        return ID_COLLISION
    project = request.destination.key
    # Draft checks for a lost create before calling us. Old holds skip draft.
    if request.state is S.HELD and not request.bead_id:
        matches = beads.draft(project, request.external_ref, None).matches
        if matches:
            match = adoptable(ledger, request, matches)
            if match is None:
                return ID_COLLISION
            recovered_id = (
                beads.confirm_run(project, match) if match.works_on else match.id
            )
            request = ledger.transition(
                request.request_id,
                expect=S.HELD,
                to=S.HELD,
                reason=request.reason,
                bead_id=recovered_id,
            )
    bead_id = request.bead_id
    if bead_id is not None and line is not None and bead_id in line.link_stems:
        return CLAIM_FOUND
    notes = bob.list_agents()
    if notes.warnings:
        raise SaseApiError("incomplete_agent_list")
    for note in notes.agents:
        if note.request == request.request_id or (
            bead_id is not None and bead_id in (note.bead, note.stem)
        ):
            return CLAIM_FOUND
    if bead_id is not None:
        bead = beads.bead(project, bead_id, fresh=True)
        if (
            bead is None
            or bead.id != bead_id
            or adoptable(ledger, request, [bead]) is None
            or bead.status != "open"
            or bead.assignee
            or bead.return_record
        ):
            return BEAD_CHANGED
    if line is not None and owner_of(line).owned and line.lane not in CLOSED_LANES:
        bob.refuse(task=request.anchor, clear=True)
    ledger.withdraw(
        request.request_id, expect=request.state, reason=check.reason or CHANGED
    )
    return None


def request_warning(request: Request) -> tuple[str, str] | None:
    """Public, bounded copy for a pre-claim hold or its handoff."""
    from bob_sase.store import PERMANENT_REASONS

    if request.state is S.REVOKED and request.no_claim_evidence:
        if request.bead_id is None:
            return "no bead was recorded", "remove the tag and use a new block ID"
        if request.bead_settled == "ready":
            return "handed to triage", "check the bead in triage before trying again"
        return "waiting for triage handoff", "check the bead before trying again"
    if request.state is not S.HELD or not request.preclaim:
        return None
    reason = request.reason or ""
    if reason in PERMANENT_REASONS:
        reason = reason.replace("_", " ")
    elif reason not in {
        *_REFUSAL_REASONS.values(),
        CHANGED,
        SETTINGS_CHANGED,
        CLAIM_FOUND,
        ID_COLLISION,
        BEAD_CHANGED,
        NOT_DISPATCHABLE,
        "request conflict",
        recipe_recovery_reason(request),
    } and not re.fullmatch(r"not dispatchable: [a-z0-9_-]{1,42}", reason):
        reason = "dispatch paused"
    if reason in {CLAIM_FOUND, BEAD_CHANGED, ID_COLLISION, "request conflict"}:
        return reason, "check the existing run before trying again"
    return reason, "remove the tag, wait for this warning to clear, then tag again"


__all__ = [
    "BEAD_CHANGED",
    "CLAIM_FOUND",
    "DESTINATION_CHANGED",
    "EMAIL_NEEDS_PRIVATE",
    "EMAIL_UNREADABLE",
    "GONE_CODES",
    "ID_COLLISION",
    "INSTRUCTIONS_UNREADABLE",
    "NOT_DISPATCHABLE",
    "PRIVATE_SOURCE",
    "PUBLIC_OUTPUT_OFF",
    "SETTINGS_CHANGED",
    "STORE_VISIBILITY_UNKNOWN",
    "VISIBILITY_CHANGED",
    "Recheck",
    "adoptable",
    "bead_recipe_matches",
    "line_moved_on",
    "live_block_matches",
    "read_anchor",
    "recheck",
    "recheck_mode",
    "recipe_recovery_reason",
    "recipe_required",
    "refusal_hold_reason",
    "request_warning",
    "reservation_drift",
    "stored_block_matches",
    "withdraw_unused",
]
