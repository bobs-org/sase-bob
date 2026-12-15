"""``sase bob bind`` and ``sase bob refresh``: agent notes after the fact.

**bind.** :func:`bind_agent` binds an agent that already launched (a swarm
lead Bryan forgot to tag, say) to a Bob task. It reads the agent's SASE
record from ``sase agent list -j -a`` (model, project, status, run), calls
``bob agents bind``, and, when the agent has already finished, immediately
makes the update the ``#bob`` macro's post-steps would have made, from the
response in the run's artifacts.

**refresh.** :func:`refresh` reconciles every agent note that has not yet
returned (``bob agents list``) against ``sase agent list -j -a`` on this host:

- an agent SASE still runs is left alone;
- a finished one gets its end facts (the return block, or ``failed``);
- one that is no longer running and has no recorded end becomes ``unknown``;
- a note bound on another host is skipped: only that host can see its agent.

Neither writes the vault itself: bob performs every write, and only
non-terminal notes are touched by ``refresh``, so a recorded return is never
overwritten.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from bob_sase.bob_client import BobClient
from bob_sase.errors import BobSaseError
from bob_sase.launch import host_slug
from bob_sase.macro_steps import normalize_locator
from bob_sase.models import AgentNote, BindResult
from bob_sase.run_end import end_update, read_run_end
from bob_sase.sase_client import SaseAgent, SaseClient

#: The ``unknown`` event for a finished run that left no ``done.json``.
NO_END_EVENT: Final = "no longer running and no end was recorded"
UNKNOWN_HINT: Final = (
    "check the agent's chat, then settle the task in Bob by hand; "
    "`sase bob bind` records a return once SASE lists the run again"
)
GONE_HINT: Final = (
    "SASE no longer lists this run (`sase agent list -a` keeps only recent "
    "finished agents); check its chat and settle the task in Bob by hand"
)


class AgentNotFoundError(BobSaseError):
    """``sase agent list -j -a`` on this host has no such agent (or run)."""


@dataclass(frozen=True)
class Recorded:
    """One ``bob agents update`` the bridge made."""

    state: str
    state_before: str | None
    event: str
    changed: bool


# --------------------------------------------------------------------------- #
# sase bob bind
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class BindReport:
    """What ``sase bob bind`` did."""

    agent: SaseAgent
    bind: BindResult
    record: Recorded | None

    @property
    def still_running(self) -> bool:
        return self.agent.phase == "live"


def find_agent(
    agents: Iterable[SaseAgent],
    name: str,
    run: str | None = None,
    *,
    host: str = "this host",
) -> SaseAgent:
    """The newest run of agent ``name`` (or exactly ``run``) on this host."""
    matches = [agent for agent in agents if agent.name == name]
    if run is not None:
        matches = [agent for agent in matches if agent.run == run]
    if not matches:
        which = f"agent `{name}`" + (f" run `{run}`" if run else "")
        raise AgentNotFoundError(
            f"no {which} in `sase agent list -a` on {host}",
            hint=(
                "bind from the host the agent ran on; SASE lists only this "
                "host's agents, and only recent finished ones"
            ),
        )
    return max(matches, key=lambda agent: (agent.run or "", agent.started_at or ""))


def bind_agent(
    locator: str,
    agent_name: str,
    *,
    bob: BobClient,
    sase: SaseClient,
    run: str | None = None,
) -> BindReport:
    """Bind ``agent_name`` to the task at ``locator``; record its end if over."""
    task = normalize_locator(locator)
    if not task:
        raise BobSaseError(
            f"not a task locator: {locator!r}",
            hint="pass note:block-id, [[note#^block-id]], or a stable task key",
        )
    agent = find_agent(sase.agents(), agent_name.strip(), run, host=host_slug(sase.env))
    result = bob.bind(
        task=task,
        agent=agent.name,
        run=agent.run,
        model=agent.model,
        project=agent.project_label,
    )
    record = None
    if agent.phase != "live":
        note = result.agent
        record = _record_end(bob, note.stem, note.run or agent.run, agent)
    return BindReport(agent=agent, bind=result, record=record)


# --------------------------------------------------------------------------- #
# sase bob refresh
# --------------------------------------------------------------------------- #

RefreshAction = Literal["updated", "running", "skipped", "error"]


@dataclass(frozen=True)
class RefreshItem:
    """One agent note ``refresh`` looked at."""

    stem: str
    agent: str
    run: str | None
    host: str | None
    state_before: str
    state: str
    action: RefreshAction
    reason: str
    hint: str | None = None
    sase_status: str | None = None


@dataclass(frozen=True)
class RefreshReport:
    """What ``sase bob refresh`` did, on which host."""

    host: str
    items: tuple[RefreshItem, ...]
    unmatched: tuple[str, ...] = ()

    def count(self, action: RefreshAction) -> int:
        return sum(1 for item in self.items if item.action == action)

    @property
    def ok(self) -> bool:
        return self.count("error") == 0


def refresh(
    names: Sequence[str] = (),
    *,
    bob: BobClient,
    sase: SaseClient,
    env: Mapping[str, str] | None = None,
) -> RefreshReport:
    """Reconcile non-terminal agent notes with the agents this host can see."""
    host = host_slug(env if env is not None else bob.env)
    notes = bob.list_agents().agents
    wanted = {name.strip() for name in names if name.strip()}
    unmatched: tuple[str, ...] = ()
    if wanted:
        named = {name for note in notes for name in _names_of(note)}
        unmatched = tuple(sorted(wanted - named))
        notes = tuple(note for note in notes if wanted.intersection(_names_of(note)))

    items: list[RefreshItem] = []
    pending = [note for note in notes if not _is_terminal(note)]
    for note in notes:
        if _is_terminal(note):
            items.append(_item(note, "skipped", f"already {note.state}"))
    rows = sase.agents() if pending else ()
    for note in pending:
        items.append(_reconcile(note, rows, host, bob))
    return RefreshReport(host=host, items=tuple(items), unmatched=unmatched)


def _reconcile(
    note: AgentNote, rows: Sequence[SaseAgent], host: str, bob: BobClient
) -> RefreshItem:
    if note.host and note.host != host:
        return _item(
            note,
            "skipped",
            f"bound on {note.host}; not visible from {host}",
            hint=f"run `sase bob refresh` on {note.host}",
        )
    agent = match_note(note, rows)
    if agent is None:
        if not note.host:
            return _item(
                note, "skipped", f"bound on an unknown host; not visible from {host}"
            )
        return _update(
            note,
            bob,
            state="unknown",
            event=f"no longer running on {host}; no end was recorded",
            reason=f"not in `sase agent list -a` on {host}",
            hint=GONE_HINT,
        )
    if agent.phase == "live":
        return _item(
            note, "running", f"still {agent.status} on {host}", status=agent.status
        )
    try:
        recorded = _record_end(bob, note.stem, note.run or agent.run, agent)
    except BobSaseError as exc:
        return _item(note, "error", exc.message, hint=exc.hint, status=agent.status)
    hint = UNKNOWN_HINT if recorded.state == "unknown" else None
    return RefreshItem(
        stem=note.stem,
        agent=note.agent or note.stem,
        run=note.run,
        host=note.host,
        state_before=note.state,
        state=recorded.state,
        action="updated",
        reason=recorded.event,
        hint=hint,
        sase_status=agent.status,
    )


def match_note(note: AgentNote, rows: Iterable[SaseAgent]) -> SaseAgent | None:
    """The SASE run an agent note records: same agent name and run key."""
    name = note.agent or note.stem
    same_name = [row for row in rows if row.name == name]
    if note.run is None:
        return max(same_name, key=lambda row: row.run or "", default=None)
    for row in same_name:
        # bob defaults the run key to the agent name when none was given.
        if (row.run or row.name) == note.run:
            return row
    return None


def _update(
    note: AgentNote,
    bob: BobClient,
    *,
    state: str,
    event: str,
    reason: str,
    hint: str | None,
) -> RefreshItem:
    try:
        result = bob.update(
            agent=note.stem, run=note.run or note.stem, state=state, event=event
        )
    except BobSaseError as exc:
        return _item(note, "error", exc.message, hint=exc.hint)
    return RefreshItem(
        stem=note.stem,
        agent=note.agent or note.stem,
        run=note.run,
        host=note.host,
        state_before=note.state,
        state=result.agent.state,
        action="updated",
        reason=reason,
        hint=hint,
    )


def _item(
    note: AgentNote,
    action: RefreshAction,
    reason: str,
    *,
    hint: str | None = None,
    status: str | None = None,
) -> RefreshItem:
    return RefreshItem(
        stem=note.stem,
        agent=note.agent or note.stem,
        run=note.run,
        host=note.host,
        state_before=note.state,
        state=note.state,
        action=action,
        reason=reason,
        hint=hint,
        sase_status=status,
    )


# --------------------------------------------------------------------------- #
# Shared
# --------------------------------------------------------------------------- #


def _record_end(
    bob: BobClient, stem: str, run: str | None, agent: SaseAgent
) -> Recorded:
    """Make the post-step update for a finished run (``unknown`` without an end)."""
    end = read_run_end(agent.artifacts_dir)
    key = run or agent.run or agent.name
    if end is None:
        event = f"{NO_END_EVENT} (sase {agent.status})"
        result = bob.update(agent=stem, run=key, state="unknown", event=event)
    else:
        update = end_update(end, status=agent.status)
        event = update.event
        result = bob.update(agent=stem, run=key, **update.update_kwargs())
    return Recorded(
        state=result.agent.state,
        state_before=result.state_before,
        event=event,
        changed=result.changed,
    )


def _names_of(note: AgentNote) -> set[str]:
    return {name for name in (note.agent, note.stem) if name}


def _is_terminal(note: AgentNote) -> bool:
    if note.terminal is not None:
        return note.terminal
    return not note.is_active


__all__ = [
    "GONE_HINT",
    "NO_END_EVENT",
    "UNKNOWN_HINT",
    "AgentNotFoundError",
    "BindReport",
    "Recorded",
    "RefreshItem",
    "RefreshReport",
    "bind_agent",
    "find_agent",
    "match_note",
    "refresh",
]
