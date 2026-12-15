"""Bind a fan-out launch once: which member of a group links the task.

One prompt can start several agents. A research swarm renders Bryan's request
into every member's prompt (``research.<id>.cdx``, ``.cld``, …, ``.final``,
``.image``, ``.plan``), so every member expands the same ``#bob(...)``. If each
one bound, the task line's link would churn from member to member.

**The rule.** The fan-out group is the launch's SASE agent clan
(``agent_meta.json`` ``agent_clan``; a research swarm's clan is
``research.<id>``).

1. A launch outside any clan is its own lead and binds.
2. In clan ``C``, the lead is ``C.final``, the member that synthesizes the
   others' work (every research swarm ends in one). Only the lead binds.
3. Every other clan member skips the bind, keeps the task snapshot in its
   prompt, and records nothing on the agent note.

Each member decides from its own launch metadata, so the rule does not depend
on which member starts first. A clan with no ``.final`` member never binds
automatically; bind its lead by hand afterwards with ``sase bob bind``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

#: The clan member that binds for its whole fan-out group.
LEAD_SUFFIX: Final = "final"


@dataclass(frozen=True)
class FanoutDecision:
    """Whether this launch binds, and who binds for its group."""

    binds: bool
    clan: str | None
    lead: str
    reason: str


def lead_of(clan: str) -> str:
    return f"{clan}.{LEAD_SUFFIX}"


def decide(agent: str, clan: str | None) -> FanoutDecision:
    """Apply the bind-once rule to one launch."""
    if not clan:
        return FanoutDecision(True, None, agent, "a single launch binds itself")
    lead = lead_of(clan)
    if agent == lead:
        return FanoutDecision(True, clan, lead, f"{agent} leads clan {clan}")
    return FanoutDecision(
        False,
        clan,
        lead,
        f"{agent} is a fan-out member of clan {clan}; its lead {lead} binds",
    )


__all__ = ["LEAD_SUFFIX", "FanoutDecision", "decide", "lead_of"]
