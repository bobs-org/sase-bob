"""What the members of a task swarm say about its one agent note.

A swarm is followed in two stages. Until its owner starts, the note follows the other
members (:func:`swarm_stage`). From then on the ordinary direct or plan rules follow the
owner, and only the progress still counts everybody.

A declared swarm such as ``#research_swarm`` is none of this
(:mod:`bob_sase.swarm_owner`).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, Literal

from bob_sase.enforcement import REASON_FINALIZER, REASON_RUN_FAILED
from bob_sase.sase_api import (
    HostCompletionRecord,
    TaskSwarmMemberRecord,
    TaskSwarmRecord,
)

if TYPE_CHECKING:
    from bob_sase.ledger import Request

#: What sase calls the owner that it adds when several agents finish last.
ADDED_OWNER: Final = "land"
_FAILED: Final = " failed"
_FAILED_VERDICTS: Final = frozenset({"failed", "finalizer_failed"})
#: Bob takes at most 60 characters of reason.
_NAME_MAX: Final = 60 - len(_FAILED)

StageKind = Literal["asking", "failed", "queued", "working", "owner", "unclear"]


@dataclass(frozen=True)
class SwarmStage:
    """What one look at a swarm shows, whoever that is about."""

    kind: StageKind
    #: ``None`` when nobody can say how many members are done.
    progress: str | None = None
    #: The members that ask, or the one that failed.
    members: tuple[TaskSwarmMemberRecord, ...] = ()
    #: When the first member started.
    launched_at: str | None = None

    def completion(self) -> HostCompletionRecord:
        """The facts for the note, which speaks for all and not for one model."""
        if self.kind == "failed":
            return self.members[0].completion
        if self.kind == "asking":
            asking = self.members[0].completion
            return replace(asking, launched_at=self.launched_at, model=None)
        return HostCompletionRecord("running", launched_at=self.launched_at)


def swarm_stage(swarm: TaskSwarmRecord, planned: int) -> SwarmStage:
    """Whom the note follows now. ``planned`` is how many agents sase planned.

    A question comes first and then a failure, because both are proven whatever the
    other members do. Anything less certain than that is ``unclear``, and the note stays
    as it is.
    """
    if swarm.unreadable:
        return SwarmStage("unclear")
    owner = swarm.owner
    others = [
        member for name, member in swarm.members.items() if name != swarm.owner_name
    ]
    done = _count(others, "settled")
    everyone_else = done == len(others) and len(others) >= planned - 1
    started = _owner_started(owner, everyone_else=everyone_else)
    owner_failed = owner is not None and owner.completion.verdict in _FAILED_VERDICTS
    if owner is not None and owner.completion.verdict == "settled":
        done += 1
    progress = f"{done} of {max(planned, len(swarm.members))} done"
    launched = [
        member.completion.launched_at
        for member in swarm.members.values()
        if member.completion.launched_at
    ]
    launched_at = min(launched, default=None)

    def stage(
        kind: StageKind, members: Iterable[TaskSwarmMemberRecord] = ()
    ) -> SwarmStage:
        return SwarmStage(kind, progress, tuple(members), launched_at)

    if started and not owner_failed:
        assert swarm.owner_name is not None
        if not everyone_else:
            return SwarmStage("owner")
        if short_name(swarm.bead_id, swarm.owner_name) == ADDED_OWNER:
            progress = f"{progress} · landing"
        return stage("owner")
    asking = [each for each in others if each.completion.verdict == "needs_you"]
    if asking:
        return stage("asking", asking)
    failed = [each for each in others if each.completion.verdict in _FAILED_VERDICTS]
    if failed:
        return stage("failed", [min(failed, key=_ended)])
    if started:
        return SwarmStage("owner", progress="")
    if started is None or not all(_is_clear(each.completion) for each in others):
        return SwarmStage("unclear")
    working = done > 0 or any(each.completion.verdict == "running" for each in others)
    return stage("working" if working else "queued")


def short_name(bead_id: str, name: str) -> str:
    """A member's name without the bead's ID, as the preview shows it."""
    return name.removeprefix(f"{bead_id}.")


def failure_reason(bead_id: str, member: TaskSwarmMemberRecord) -> str:
    """The Failed note's reason, which names the member."""
    name = short_name(bead_id, member.name)
    if len(name) > _NAME_MAX:
        name = f"{name[: _NAME_MAX - 1]}…"
    return f"{name}{_FAILED}"


def failed_on_a_member(request: Request) -> bool:
    """Whether the request failed because a member did, and not its owner."""
    return (
        request.swarm is not None
        and request.reason is not None
        and request.reason.endswith(_FAILED)
        and request.reason not in (REASON_FINALIZER, REASON_RUN_FAILED)
    )


def failed_member(
    swarm: TaskSwarmRecord, reason: str | None
) -> TaskSwarmMemberRecord | None:
    """The member that a Failed note's ``reason`` names."""
    return next(
        (
            member
            for member in swarm.members.values()
            if failure_reason(swarm.bead_id, member) == reason
        ),
        None,
    )


def goes_on(swarm: TaskSwarmRecord) -> bool:
    """Whether some member works or waits, and every one that reads does so clearly."""
    completions = [member.completion for member in swarm.members.values()]
    return all(
        _is_clear(each) and each.verdict not in _FAILED_VERDICTS for each in completions
    ) and any(each.verdict != "settled" for each in completions)


def has_live_member(swarm: TaskSwarmRecord) -> bool:
    """Whether a member may still be there. An unreadable swarm may have one."""
    return swarm.unreadable or any(
        member.completion.verdict in ("running", "needs_you")
        or member.completion.waiting
        for member in swarm.members.values()
    )


def member_agents(swarm: TaskSwarmRecord) -> frozenset[str]:
    """Every name that an agent of the swarm has or had."""
    return frozenset(
        name
        for member in swarm.members.values()
        for name in (member.name, member.agent_name)
    )


def is_owned_by(swarm: TaskSwarmRecord, name: str) -> bool:
    """Whether ``name`` is the swarm's owner, a later turn of it, or its retry."""
    session = name.strip().partition("--")[0]
    owner = swarm.owner
    return session == swarm.owner_name or (
        owner is not None and session == owner.agent_name
    )


def _owner_started(
    owner: TaskSwarmMemberRecord | None, *, everyone_else: bool
) -> bool | None:
    """Whether the owner is past its wait for the others, ``None`` when unclear.

    A runner that boots reads ``running`` for a moment before it waits. The owner
    depends on every other member, so it works only once they are all done.
    """
    if owner is None:
        return False
    completion = owner.completion
    if completion.verdict == "running":
        return everyone_else
    if completion.verdict not in ("", "unknown"):
        return True
    if completion.outcome is not None:
        return True
    if completion.waiting:
        # Only its first turn waits for the others.
        return completion.latest_turn not in (None, owner.agent_name)
    return None


def _is_clear(completion: HostCompletionRecord) -> bool:
    """Whether the host says how a member stands, and not only that it exists."""
    return (
        completion.verdict not in ("", "unknown")
        or completion.waiting
        or completion.outcome == "gate_answered"
    )


def _count(members: Iterable[TaskSwarmMemberRecord], verdict: str) -> int:
    return sum(member.completion.verdict == verdict for member in members)


def _ended(member: TaskSwarmMemberRecord) -> tuple[float, str]:
    """The first failure names the card, so that a second one does not rename it."""
    ended = member.completion.ended_at
    return (float("inf") if ended is None else ended, member.name)


__all__ = [
    "ADDED_OWNER",
    "SwarmStage",
    "failed_member",
    "failed_on_a_member",
    "failure_reason",
    "goes_on",
    "has_live_member",
    "is_owned_by",
    "member_agents",
    "short_name",
    "swarm_stage",
]
