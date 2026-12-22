"""Which member of a research swarm owns its Bob bead.

A swarm without a planner is owned by its lead, ``<clan>.final``. A swarm with
one is owned by ``<clan>.plan``: the report is only its first stage, and the
approved plan delivers the task. Claims resolve the owner from the launch
(:func:`swarm_has_planner`), and harvest reads it back from the bead or ledger
(:func:`research_owner_name`), so both follow one rule.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from bob_sase import fanout
from bob_sase.enforcement import research_lead_name, research_planner_name
from bob_sase.launch import LaunchFacts, read_agent_meta

if TYPE_CHECKING:
    from bob_sase.ledger import Request
    from bob_sase.sase_api import Agents, BeadRecord

_GENERATION: Final = "agent_clan_generation"


def research_owner_name(request: Request, bead: BeadRecord | None) -> str:
    """The agent that owns a research request's bead.

    The bead's assignee wins, then the owner the ledger recorded. The reserved
    recipe only decides when neither is known, so a planning swarm launched
    before planners owned beads keeps its ``.final`` owner.
    """
    if bead is not None and bead.assignee and bead.assignee.strip():
        return bead.assignee.strip()
    if request.lead_agent and request.lead_agent.strip():
        return request.lead_agent.strip()
    bead_id = request.bead_id or ""
    if request.planner_owned:
        return research_planner_name(bead_id)
    return research_lead_name(bead_id)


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


__all__ = ["research_owner_name", "swarm_has_planner"]
