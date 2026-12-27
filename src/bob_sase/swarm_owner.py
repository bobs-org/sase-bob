"""Which member of a research swarm owns its Bob bead.

A swarm without a planner is owned by its lead, ``<clan>.final``. A swarm with
one is owned by ``<clan>.plan``: the report is only its first stage, and the
approved plan delivers the task. Claims resolve the owner from the launch
(:func:`swarm_has_planner`), and harvest reads it back from the bead or ledger
(:func:`research_owner_name`), so both follow one rule.

Before either one records the owner, its name can only be guessed. A swarm is
named after its bead, or ``research.<id>`` when an older ``#research_swarm``
launched it, so :func:`research_owner_names` gives both and
:func:`find_research_owner` takes the one that exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from bob_sase import fanout
from bob_sase.enforcement import (
    legacy_research_clan_name,
    research_clan_from_lead,
    research_clan_name,
)
from bob_sase.launch import LaunchFacts, read_agent_meta

if TYPE_CHECKING:
    from bob_sase.ledger import Request
    from bob_sase.sase_api import AgentLookup, Agents, BeadRecord

_GENERATION: Final = "agent_clan_generation"


def research_owner_name(request: Request, bead: BeadRecord | None) -> str:
    """The agent that owns a research request's bead.

    The bead's assignee wins, then the owner the ledger recorded. The reserved
    recipe only decides when neither is known, so a planning swarm launched
    before planners owned beads keeps its ``.final`` owner.
    """
    return research_owner_names(request, bead)[0]


def research_owner_names(request: Request, bead: BeadRecord | None) -> tuple[str, ...]:
    """The recorded owner, else each name the owner could have, newest form first."""
    recorded = _recorded_owner(request, bead)
    if recorded is not None:
        return (recorded,)
    bead_id = request.bead_id or ""
    return tuple(
        fanout.owner_of(clan, planner=request.planner_owned)
        for clan in (research_clan_name(bead_id), legacy_research_clan_name(bead_id))
    )


def research_clan_names(request: Request, bead: BeadRecord | None) -> tuple[str, ...]:
    """The clan of each of those owners."""
    return tuple(
        research_clan_from_lead(owner, request.bead_id or "")
        for owner in research_owner_names(request, bead)
    )


@dataclass(frozen=True)
class FoundOwner:
    """A research bead's owner and what SASE says of it.

    ``proven`` is false for a guessed name that no agent has. Such a name must
    not reach the ledger, where it would read as a launch under that name.
    """

    name: str
    lookup: AgentLookup
    proven: bool


def find_research_owner(
    request: Request, bead: BeadRecord | None, agents: Agents
) -> FoundOwner:
    """Look the owner up. Of two guesses, a live agent wins, then any agent."""
    proven = _recorded_owner(request, bead) is not None
    found: list[FoundOwner] = []
    for name in research_owner_names(request, bead):
        lookup = agents.lookup(name)
        owner = FoundOwner(name, lookup, proven or lookup.agent is not None)
        if lookup.unavailable or is_live(lookup):
            return owner
        found.append(owner)
    return next((owner for owner in found if owner.proven), found[0])


def is_live(lookup: AgentLookup) -> bool:
    """Whether an agent of that name is running or waiting to run."""
    return lookup.live_count > 0 or (lookup.agent is not None and lookup.agent.is_live)


def _recorded_owner(request: Request, bead: BeadRecord | None) -> str | None:
    assignee = None if bead is None else bead.assignee
    for name in (assignee, request.lead_agent):
        if name and name.strip():
            return name.strip()
    return None


def swarm_has_planner(facts: LaunchFacts, agents: Agents) -> bool | None:
    """Whether the caller's swarm launched a planner; ``None`` when unknowable.

    The launch's own member list answers before any planner is indexed. Older
    metadata has none, so the caller being the planner counts, and otherwise an
    indexed planner of the *same clan generation*: lookup also returns dead and
    dismissed agents, and a stale namesake must not take over the bead.
    """
    if not facts.clan:
        return False
    planner = fanout.planner_of(facts.clan)
    if facts.agent == planner:
        return True
    if facts.clan_members:
        return planner in facts.clan_members
    try:
        lookup = agents.lookup(planner)
    except Exception:
        return None
    if lookup.unavailable:
        return None
    if lookup.agent is None or lookup.agent.artifacts_dir is None:
        return False
    generation = facts.meta.get(_GENERATION)
    found = read_agent_meta(lookup.agent.artifacts_dir)
    return (
        isinstance(generation, str)
        and bool(generation)
        and found.get("agent_clan") == facts.clan
        and found.get(_GENERATION) == generation
    )


__all__ = [
    "FoundOwner",
    "find_research_owner",
    "is_live",
    "research_clan_names",
    "research_owner_name",
    "research_owner_names",
    "swarm_has_planner",
]
