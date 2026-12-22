"""Which swarm member harvest and reactions treat as a research bead's owner."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from bob_sase.ledger import LedgerState, Request
from bob_sase.sase_api import BeadRecord
from bob_sase.scan import Destination
from bob_sase.swarm_owner import research_owner_name

NOON = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)
DIGEST = "sha256:" + "a" * 64


def _request(*, plans: bool, lead_agent: str | None = None) -> Request:
    return Request(
        request_id="r",
        digest12="d",
        anchor="bob.md#^t",
        generation=1,
        block_id="t",
        residence="bob.md",
        intent_digest="i",
        destination=Destination("k", "bob-cli"),
        visibility="private",
        fingerprint="f",
        budget_day=date(2026, 12, 22),
        state=LedgerState.LAUNCHED,
        reason=None,
        held_from=None,
        held_since=None,
        bead_id="bob-cli-1.2",
        gate_request_id=None,
        launch_attempts=0,
        failure_count=0,
        created_at=NOON,
        state_since=NOON,
        updated_at=NOON,
        mode="research",
        lead_agent=lead_agent,
        sase_block_digest=DIGEST,
        bead_size="large" if plans else "medium",
    )


def _bead(assignee: str | None) -> BeadRecord:
    return BeadRecord(
        id="bob-cli-1.2",
        status="in_progress",
        task_type="bob",
        external_ref="bob:req:d",
        assignee=assignee,
    )


@pytest.mark.parametrize(
    ("assignee", "recorded", "plans", "owner"),
    [
        # The bead says who owns it, whatever the recipe asked for.
        ("research.x.final", "research.x.plan", True, "research.x.final"),
        ("research.x.plan", "research.x.final", False, "research.x.plan"),
        # Without an assignee, the ledger's recorded owner stands.
        (None, "research.x.final", True, "research.x.final"),
        (" ", "research.x.plan", False, "research.x.plan"),
        # Only then does the reserved recipe decide.
        (None, None, True, "research.bob-cli-1_2.plan"),
        ("", " ", False, "research.bob-cli-1_2.final"),
    ],
)
def test_owner_order_is_assignee_then_ledger_then_recipe(
    assignee: str | None, recorded: str | None, plans: bool, owner: str
) -> None:
    request = _request(plans=plans, lead_agent=recorded)
    assert research_owner_name(request, _bead(assignee)) == owner


def test_a_missing_bead_record_falls_back_to_the_ledger_and_recipe() -> None:
    recorded = _request(plans=True, lead_agent="research.x.final")
    assert research_owner_name(recorded, None) == "research.x.final"
    assert research_owner_name(_request(plans=True), None).endswith(".plan")
    assert research_owner_name(_request(plans=False), None).endswith(".final")
