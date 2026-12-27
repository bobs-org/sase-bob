"""Bind a fan-out launch once: which member of a swarm links the task.

One prompt can start several agents. A research swarm renders Bryan's request
into every member's prompt (``<clan>.cdx``, ``.cld``, …, ``.final``, ``.image``,
``.plan``), so every member expands the same ``#bob(...)``. If each one bound,
the task line's link would churn from member to member.

Not every SASE agent clan is such a swarm. An epic's phase agents
(``beads-2.land`` in clan ``beads-2``) and a chop's agents each got their own
prompt, so each is a single launch.

**The rule.** The launch's SASE agent clan is ``agent_meta.json``
``agent_clan``, and its kind is the tribe that :mod:`bob_sase.launch` reads.
The clan's name does not say what it is: a swarm is named after its bead
(``dev-7.2``), like the clan of an epic, or gets a bare auto name (``km``).

1. A clan is a fan-out swarm when its tribe is in :data:`FANOUT_TRIBES`
   (``research``). Without a tribe (older SASE), a clan is a swarm when the
   launch's member list has its lead ``<clan>.final``, or when it has the
   older name ``research.<id>``.
2. A launch outside any clan, or in a clan that is not a swarm (``epic``,
   ``chop``, …), is its own lead and binds.
3. In swarm ``C``, one member owns the task and binds: the planner ``C.plan``
   when the swarm launched one, else the lead ``C.final``, which synthesizes
   the others' work. A planning swarm's report is only its first stage.
4. Every other swarm member skips the bind, keeps the task snapshot in its
   prompt, and records nothing on the agent note.

:func:`bob_sase.swarm_owner.swarm_has_planner` answers rule 3 from the launch
metadata, so the rule does not depend on which member starts first. A swarm
with neither member never binds automatically; bind one by hand afterwards with
``sase bob bind``.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Final, Literal

#: The swarm member that synthesizes the others' work. It binds for its whole
#: fan-out group unless the swarm has a planner.
LEAD_SUFFIX: Final = "final"
#: The swarm member that plans from the report. When present, it binds instead.
PLANNER_SUFFIX: Final = "plan"
#: The swarm member that publishes the canonical report for ``.final``.
LINKER_SUFFIX: Final = "linker"
#: Clan tribes whose members share one prompt, so only the owner binds.
FANOUT_TRIBES: Final[frozenset[str]] = frozenset({"research"})

#: Where a swarm member sits: the lead synthesizes, the linker publishes the
#: canonical report, the planner plans from it, other members research, and
#: non-swarm launches bind alone.
Role = Literal["lead", "linker", "planner", "member", "single"]


@dataclass(frozen=True)
class FanoutDecision:
    """Whether this launch binds, and who binds for its group.

    ``clan`` is the fan-out swarm, or ``None`` when the launch binds alone.
    ``lead`` is the member that binds: the swarm's planner or its lead.
    """

    binds: bool
    clan: str | None
    lead: str
    reason: str


def lead_of(clan: str) -> str:
    return f"{clan}.{LEAD_SUFFIX}"


def linker_of(clan: str) -> str:
    return f"{clan}.{LINKER_SUFFIX}"


def planner_of(clan: str) -> str:
    return f"{clan}.{PLANNER_SUFFIX}"


def owner_of(clan: str, *, planner: bool) -> str:
    """The swarm member that owns the task: its planner when it has one."""
    return planner_of(clan) if planner else lead_of(clan)


def role_of(
    agent: str,
    clan: str | None,
    tribe: str | None = None,
    members: Collection[str] = (),
) -> Role:
    """Classify one launch inside its clan for the claim prompt contract."""
    if not is_fanout(clan, tribe, members):
        return "single"
    assert clan is not None
    if agent == lead_of(clan):
        return "lead"
    if agent == linker_of(clan):
        return "linker"
    if agent == planner_of(clan):
        return "planner"
    return "member"


def is_fanout(
    clan: str | None, tribe: str | None = None, members: Collection[str] = ()
) -> bool:
    """True when ``clan`` is a fan-out swarm whose members share one prompt.

    ``members`` are the names SASE recorded for the launch, empty when unknown.
    """
    if not clan:
        return False
    if tribe:
        return tribe in FANOUT_TRIBES
    # Older SASE records a tribe only on the member that declares the clan.
    if lead_of(clan) in members:
        return True
    prefix, _, swarm_id = clan.partition(".")
    return prefix in FANOUT_TRIBES and bool(swarm_id)


def decide(
    agent: str,
    clan: str | None,
    tribe: str | None = None,
    members: Collection[str] = (),
    *,
    planner: bool = False,
) -> FanoutDecision:
    """Apply the bind-once rule to one launch.

    ``planner`` says whether the launch's swarm has one.
    """
    if not clan:
        return FanoutDecision(True, None, agent, "a single launch binds itself")
    if not is_fanout(clan, tribe, members):
        kind = f"a {tribe} clan" if tribe else "a clan"
        return FanoutDecision(
            True,
            None,
            agent,
            f"{agent} binds itself: {clan} is {kind}, not a fan-out swarm",
        )
    owner = owner_of(clan, planner=planner)
    role = "planner" if planner else "lead"
    if agent == owner:
        return FanoutDecision(True, clan, owner, f"{agent} is swarm {clan}'s {role}")
    return FanoutDecision(
        False,
        clan,
        owner,
        f"{agent} is a fan-out member of swarm {clan}; its {role} {owner} binds",
    )


__all__ = [
    "FANOUT_TRIBES",
    "LEAD_SUFFIX",
    "LINKER_SUFFIX",
    "PLANNER_SUFFIX",
    "FanoutDecision",
    "Role",
    "decide",
    "is_fanout",
    "lead_of",
    "linker_of",
    "owner_of",
    "planner_of",
    "role_of",
]
