"""Bind a fan-out launch once: which member of a swarm links the task.

One prompt can start several agents. A research swarm renders Bryan's request
into every member's prompt (``research.<id>.cdx``, ``.cld``, …, ``.final``,
``.image``, ``.plan``), so every member expands the same ``#bob(...)``. If each
one bound, the task line's link would churn from member to member.

Not every SASE agent clan is such a swarm. An epic's phase agents
(``beads-2.land`` in clan ``beads-2``) and a chop's agents each got their own
prompt, so each is a single launch.

**The rule.** The launch's SASE agent clan is ``agent_meta.json``
``agent_clan``, and its kind is ``clan_tribe``.

1. A clan is a fan-out swarm when its tribe is in :data:`FANOUT_TRIBES`
   (``research``). Without a tribe (older SASE), a clan named
   ``research.<id>`` is a swarm.
2. A launch outside any clan, or in a clan that is not a swarm (``epic``,
   ``chop``, …), is its own lead and binds.
3. In swarm ``C``, the lead is ``C.final``, the member that synthesizes the
   others' work (every research swarm ends in one). Only the lead binds.
4. Every other swarm member skips the bind, keeps the task snapshot in its
   prompt, and records nothing on the agent note.

Each member decides from its own launch metadata, so the rule does not depend
on which member starts first. A swarm with no ``.final`` member never binds
automatically; bind its lead by hand afterwards with ``sase bob bind``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

#: The swarm member that binds for its whole fan-out group.
LEAD_SUFFIX: Final = "final"
#: The swarm member that publishes the canonical report for ``.final``.
LINKER_SUFFIX: Final = "linker"
#: Clan tribes whose members share one prompt, so only the lead binds.
FANOUT_TRIBES: Final[frozenset[str]] = frozenset({"research"})

#: Where a swarm member sits: the lead synthesizes, the linker publishes the
#: canonical report, other members research, and non-swarm launches bind alone.
Role = Literal["lead", "linker", "member", "single"]


@dataclass(frozen=True)
class FanoutDecision:
    """Whether this launch binds, and who binds for its group.

    ``clan`` is the fan-out swarm, or ``None`` when the launch binds alone.
    """

    binds: bool
    clan: str | None
    lead: str
    reason: str


def lead_of(clan: str) -> str:
    return f"{clan}.{LEAD_SUFFIX}"


def linker_of(clan: str) -> str:
    return f"{clan}.{LINKER_SUFFIX}"


def role_of(agent: str, clan: str | None, tribe: str | None = None) -> Role:
    """Classify one launch inside its clan for the claim prompt contract."""
    if not is_fanout(clan, tribe):
        return "single"
    assert clan is not None
    if agent == lead_of(clan):
        return "lead"
    if agent == linker_of(clan):
        return "linker"
    return "member"


def is_fanout(clan: str | None, tribe: str | None = None) -> bool:
    """True when ``clan`` is a fan-out swarm whose members share one prompt."""
    if not clan:
        return False
    if tribe:
        return tribe in FANOUT_TRIBES
    # Older SASE records no clan_tribe: a research swarm's clan is research.<id>.
    prefix, _, swarm_id = clan.partition(".")
    return prefix in FANOUT_TRIBES and bool(swarm_id)


def decide(agent: str, clan: str | None, tribe: str | None = None) -> FanoutDecision:
    """Apply the bind-once rule to one launch."""
    if not clan:
        return FanoutDecision(True, None, agent, "a single launch binds itself")
    if not is_fanout(clan, tribe):
        kind = f"a {tribe} clan" if tribe else "a clan"
        return FanoutDecision(
            True,
            None,
            agent,
            f"{agent} binds itself: {clan} is {kind}, not a fan-out swarm",
        )
    lead = lead_of(clan)
    if agent == lead:
        return FanoutDecision(True, clan, lead, f"{agent} leads swarm {clan}")
    return FanoutDecision(
        False,
        clan,
        lead,
        f"{agent} is a fan-out member of swarm {clan}; its lead {lead} binds",
    )


__all__ = [
    "FANOUT_TRIBES",
    "LEAD_SUFFIX",
    "LINKER_SUFFIX",
    "FanoutDecision",
    "Role",
    "decide",
    "is_fanout",
    "lead_of",
    "linker_of",
    "role_of",
]
