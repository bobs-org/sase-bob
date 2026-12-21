"""``sase bob bind`` and ``sase bob refresh``: agent notes after the fact.

**bind.** :func:`bind_agent` binds an agent that already launched (a swarm
lead Bryan forgot to tag, say) to a Bob task. It reads the agent's SASE
record from ``sase agent list -j -a`` (model, project, status, run), calls
``bob agents bind``, and, when the agent has already finished, immediately
makes the update the ``#bob`` macro's post-steps would have made, from the
response in the run's artifacts.

**refresh.** :func:`refresh` reconciles every agent note that has not yet
returned (``bob agents list``) with the agent run it records on this host. By
hand it matches agent name and run in ``sase agent list -j -a``; the dispatch
tick's harvest uses a per-name ``find_named_agent`` lookup instead (not capped
at the list's recent rows) and skips a note whose run is not the one found:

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
from pathlib import Path
from typing import Final, Literal, Protocol

from bob_sase.bob_client import BobClient
from bob_sase.errors import BobSaseError
from bob_sase.evidence_links import (
    is_evidence_invalid,
    mark_downgraded,
    prepare_evidence,
)
from bob_sase.launch import host_slug, read_agent_meta
from bob_sase.macro_steps import normalize_locator
from bob_sase.models import AgentList, AgentNote, BindResult, UpdateResult
from bob_sase.run_end import end_update, read_run_end
from bob_sase.sase_api import AgentLookup, Agents, NamedAgentRecord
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
    evidence_enabled: bool = True,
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
        record = _record_end(
            bob,
            note.stem,
            note.run or agent.run,
            agent,
            sase=sase,
            evidence_enabled=evidence_enabled,
        )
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


class RefreshBob(Protocol):
    """The ``bob`` verbs ``refresh`` calls (list plus a non-dispatch update)."""

    def list_agents(self) -> AgentList: ...

    def update(
        self,
        *,
        agent: str,
        run: str,
        state: str | None = None,
        outcome: str | None = None,
        summary: str | None = None,
        verify: str | None = None,
        evidence: object | None = None,
        event: str | None = None,
    ) -> UpdateResult: ...


def refresh(
    names: Sequence[str] = (),
    *,
    bob: RefreshBob,
    sase: SaseClient | None = None,
    agents: Agents | None = None,
    env: Mapping[str, str] | None = None,
    evidence_enabled: bool = True,
) -> RefreshReport:
    """Reconcile non-terminal agent notes with the agents this host can see."""
    host = host_slug(env if env is not None else getattr(bob, "env", None))
    notes = bob.list_agents().agents
    wanted = {name.strip() for name in names if name.strip()}
    unmatched: tuple[str, ...] = ()
    if wanted:
        named = {name for note in notes for name in _names_of(note)}
        unmatched = tuple(sorted(wanted - named))
        notes = tuple(note for note in notes if wanted.intersection(_names_of(note)))

    items: list[RefreshItem] = []
    pending = [
        note for note in notes if not _is_terminal(note) and note.origin != "dispatch"
    ]
    for note in notes:
        if _is_terminal(note):
            items.append(_item(note, "skipped", f"already {note.state}"))
        elif note.origin == "dispatch":
            items.append(_item(note, "skipped", "dispatch harvest owns this note"))
    if agents is not None:
        for note in pending:
            items.append(
                _reconcile_named(
                    note,
                    agents.lookup(note.agent or note.stem),
                    host,
                    bob,
                    sase=sase,
                    evidence_enabled=evidence_enabled,
                )
            )
    elif pending:
        client = sase or SaseClient(env=env)
        rows = client.agents()
        for note in pending:
            items.append(
                _reconcile(
                    note,
                    rows,
                    host,
                    bob,
                    sase=client,
                    evidence_enabled=evidence_enabled,
                )
            )
    return RefreshReport(host=host, items=tuple(items), unmatched=unmatched)


def _reconcile(
    note: AgentNote,
    rows: Sequence[SaseAgent],
    host: str,
    bob: RefreshBob,
    *,
    sase: SaseClient | None = None,
    evidence_enabled: bool = True,
) -> RefreshItem:
    """Legacy list-based reconcile; tests that still pass ``sase.agents()`` rows."""
    if note.host and note.host != host:
        return _item(
            note,
            "skipped",
            f"bound on {note.host}; not visible from {host}",
            hint=f"run `sase bob refresh` on {note.host}",
        )
    agent = match_note(note, rows)
    lookup = _lookup_from_sase(agent)
    return _reconcile_named(
        note,
        lookup,
        host,
        bob,
        sase=sase,
        project_key=agent.project if agent is not None else None,
        evidence_enabled=evidence_enabled,
    )


def _reconcile_named(
    note: AgentNote,
    lookup: AgentLookup,
    host: str,
    bob: RefreshBob,
    *,
    sase: SaseClient | None = None,
    project_key: str | None = None,
    evidence_enabled: bool = True,
) -> RefreshItem:
    if note.host and note.host != host:
        return _item(
            note,
            "skipped",
            f"bound on {note.host}; not visible from {host}",
            hint=f"run `sase bob refresh` on {note.host}",
        )
    if lookup.unavailable:
        return _item(note, "skipped", "agent lookup unavailable")
    agent = lookup.agent
    if agent is not None and not _same_run(note, agent):
        # A per-name lookup returns the newest run of that name. Another run
        # never stands in for the note's own, so write nothing: the
        # list-based refresh matches the exact run while SASE still lists it.
        return _item(
            note,
            "skipped",
            f"SASE finds another run of {agent.name}",
            hint="run `sase bob refresh` to match this note's own run",
        )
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
    if agent.is_live:
        status = "RUNNING" if not agent.is_done else (agent.outcome or "live")
        return _item(note, "running", f"still {status} on {host}", status=status)
    try:
        recorded = _record_end_from_dir(
            bob,
            note.stem,
            note.run or (agent.artifacts_dir.name if agent.artifacts_dir else None),
            agent.artifacts_dir,
            status=agent.outcome,
            project_key=(
                project_key
                if project_key is not None
                else _meta_project_key(agent.artifacts_dir)
            ),
            sase=sase,
            evidence_enabled=evidence_enabled,
        )
    except BobSaseError as exc:
        return _item(note, "error", exc.message, hint=exc.hint, status=agent.outcome)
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
        sase_status=agent.outcome,
    )


def _same_run(note: AgentNote, agent: NamedAgentRecord) -> bool:
    """Whether a looked-up agent is the run the note records.

    The run key is the run's artifacts dir name. A note without a real run
    key (none, or bob's default of the agent name) takes the newest run, as
    :func:`match_note` does for a note without a run.
    """
    if note.run is None or note.run == (note.agent or note.stem):
        return True
    return agent.artifacts_dir is not None and agent.artifacts_dir.name == note.run


def _lookup_from_sase(agent: SaseAgent | None) -> AgentLookup:
    if agent is None:
        return AgentLookup()
    live = agent.phase == "live"
    return AgentLookup(
        agent=NamedAgentRecord(
            name=agent.name,
            artifacts_dir=agent.artifacts_dir,
            is_done=agent.phase != "live",
            outcome=agent.status,
            is_live=live,
        ),
        live_count=1 if live else 0,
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
    bob: RefreshBob,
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


def _meta_project_key(artifacts_dir: Path | None) -> str | None:
    """The SASE project key that ran in ``artifacts_dir``, or ``None``.

    The display-name project stored in the note is never a key: only the
    ``project_file`` stem ``agent_meta.json`` records (``read_agent_meta``)
    names the project ``sase artifact resolve`` needs.
    """
    if artifacts_dir is None:
        return None
    project_file = read_agent_meta(artifacts_dir).get("project_file")
    if not isinstance(project_file, str) or not project_file.strip():
        return None
    return Path(project_file.strip()).stem or None


def _record_end(
    bob: RefreshBob,
    stem: str,
    run: str | None,
    agent: SaseAgent,
    *,
    sase: SaseClient | None = None,
    evidence_enabled: bool = True,
) -> Recorded:
    """Make the post-step update for a finished run (``unknown`` without an end)."""
    return _record_end_from_dir(
        bob,
        stem,
        run or agent.run or agent.name,
        agent.artifacts_dir,
        status=agent.status,
        project_key=agent.project,
        sase=sase,
        evidence_enabled=evidence_enabled,
    )


def _record_end_from_dir(
    bob: RefreshBob,
    stem: str,
    run: str | None,
    artifacts_dir: object,
    *,
    status: str | None,
    project_key: str | None = None,
    sase: SaseClient | None = None,
    evidence_enabled: bool = True,
) -> Recorded:
    directory = artifacts_dir if isinstance(artifacts_dir, Path) else None
    end = read_run_end(directory)
    key = run or stem
    if end is None:
        event = f"{NO_END_EVENT} (sase {status})" if status else NO_END_EVENT
        result = bob.update(agent=stem, run=key, state="unknown", event=event)
    else:
        update = end_update(end, status=status)
        event = update.event
        plain_kwargs = update.update_kwargs()
        prepared = prepare_evidence(
            plain_kwargs.get("evidence"),
            project_key=project_key,
            resolver=sase,
            enabled=evidence_enabled,
        )
        try:
            result = bob.update(
                agent=stem, run=key, **{**plain_kwargs, "evidence": prepared.enriched}
            )
        except BobSaseError as exc:
            if not (prepared.was_enriched and is_evidence_invalid(exc)):
                raise
            mark_downgraded()
            result = bob.update(
                agent=stem, run=key, **{**plain_kwargs, "evidence": prepared.plain}
            )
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
