"""Which swarm member harvest and reactions treat as a research bead's owner."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from bob_sase.ledger import LedgerState, Request
from bob_sase.sase_api import BeadRecord
from bob_sase.scan import Destination
from bob_sase.swarm_owner import (
    find_research_owner,
    research_clan_names,
    research_owner_name,
    research_owner_names,
)
from fakes.fake_agents import FakeAgents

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
        (None, None, True, "bob-cli-1.2.plan"),
        ("", " ", False, "bob-cli-1.2.final"),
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


NEW, LEGACY = "bob-cli-1.2", "research.bob-cli-1_2"


@pytest.mark.parametrize(("plans", "role"), [(False, "final"), (True, "plan")])
def test_an_owner_nobody_recorded_may_have_either_name(plans: bool, role: str) -> None:
    request = _request(plans=plans)
    assert research_owner_names(request, _bead(None)) == (
        f"{NEW}.{role}",
        f"{LEGACY}.{role}",
    )
    assert research_clan_names(request, None) == (NEW, LEGACY)
    # Anything recorded leaves nothing to guess.
    assert research_owner_names(request, _bead("km.final")) == ("km.final",)
    assert research_clan_names(request, _bead("km.final")) == ("km",)


@pytest.mark.parametrize(
    ("new", "legacy", "found"),
    [
        ({"is_live": True}, None, NEW),
        (None, {"is_live": True}, LEGACY),
        # A live agent beats one that finished, whichever name it has.
        ({"is_done": True}, {"is_live": True}, LEGACY),
        ({"is_live": True}, {"is_done": True}, NEW),
        (None, {"is_done": True}, LEGACY),
        ({"is_done": True}, {"is_done": True}, NEW),
    ],
)
def test_a_guessed_owner_is_the_agent_that_exists(
    new: dict[str, Any] | None, legacy: dict[str, Any] | None, found: str
) -> None:
    agents = FakeAgents()
    for clan, state in ((NEW, new), (LEGACY, legacy)):
        if state is not None:
            agents.seed(f"{clan}.final", **state)
    owner = find_research_owner(_request(plans=False), _bead(None), agents)
    assert owner.name == f"{found}.final" and owner.proven
    assert owner.lookup.agent is not None


def test_a_guess_that_no_agent_has_proves_nothing() -> None:
    owner = find_research_owner(_request(plans=False), None, FakeAgents())
    assert owner.name == f"{NEW}.final" and not owner.proven
    assert owner.lookup.agent is None
    # A recorded owner stands before its agent shows up in any index.
    agents = FakeAgents()
    recorded = find_research_owner(
        _request(plans=False, lead_agent="km.final"), None, agents
    )
    assert recorded.name == "km.final" and recorded.proven
    assert agents.finds == ["km.final"]


def test_an_unreadable_index_leaves_the_owner_open() -> None:
    agents = FakeAgents()
    agents.seed(f"{NEW}.final", is_done=True)
    agents.seed(f"{LEGACY}.final", unavailable=True)
    owner = find_research_owner(_request(plans=False), None, agents)
    assert owner.lookup.unavailable and not owner.proven
