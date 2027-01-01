"""Where a run's task is now, for an address that another task may have taken.

The ledger files a run under the address its task had then. ``bob task archive``,
``move`` and ``restore`` take the task elsewhere, and a new task may get the block ID
that this leaves free. Its tag must not meet the old task's run.

Bob has the proof. A move keeps the 🤖 link on the task's line, or the run's entry in
its Agent Log, and points the agent note's ``task:`` at the new address. So a run has
left an address only when its own note names a task elsewhere and that task shows the
run. Without all of that, the run stays where the ledger has it: nobody can tell a
deleted task from one that merely lost its link.

Everything here but :func:`make_way` only reads. Bob is asked only about a run that the
line at its address does not show. An error that can pass is raised, so that the caller
asks again later.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol

from bob_sase.errors import BobCommandError
from bob_sase.ledger import Ledger, LedgerState, Request
from bob_sase.models import AgentNote, AgentRequest
from bob_sase.preclaim import GONE_CODES

_NO_NOTE: Final = "agent_note_missing"
#: A note that is there, but that proves nothing.
_UNCLEAR_NOTE: Final = frozenset({"agent_note_ambiguous", "agent_note_damaged"})
_UNCLEAR_TASK: Final = GONE_CODES | {"ambiguous_note", "ambiguous_task"}


class HomeBob(Protocol):
    """The ``bob`` verbs that find a run's task."""

    def show_agent(self, stem: str) -> AgentNote: ...

    def request_for_task(self, locator: str) -> AgentRequest: ...


@dataclass(frozen=True)
class Displaced:
    """A run whose task has left the address that the ledger has for it."""

    run: Request
    #: The run's task, where it is now.
    home: AgentRequest


def shows(line: AgentRequest, run: Request) -> bool:
    """Whether ``line`` links ``run`` or has it in its Agent Log."""
    return run.bead_id is not None and (
        run.bead_id in line.link_stems
        or any(
            logged.entry and run.bead_id in (logged.bead, logged.stem)
            for logged in line.logged_runs
        )
    )


def home_of(bob: HomeBob, run: Request) -> AgentRequest | None:
    """The run's task, if the agent note and the task prove each other."""
    return _look(bob, run)[0]


def find_home(ledger: Ledger, bob: HomeBob, run: Request) -> AgentRequest | None:
    """:func:`home_of`, also for a redo that has no agent note yet.

    Such a redo is for the task of the run that it repeats.
    """
    home, has_note = _look(bob, run)
    if has_note:
        return home
    prior = _repeated(ledger, run)
    return None if prior is None else home_of(bob, prior)


def displaced(
    ledger: Ledger, bob: HomeBob, line: AgentRequest, *, run: Request | None = None
) -> Displaced | None:
    """The newest claimed run at ``line``'s address, if its task is elsewhere.

    ``run`` asks about another one instead, for a line that may be taken for its task.
    """
    if run is None:
        run = ledger.claimed_request(line.locator)
    if run is None or shows(line, run):
        return None
    prior = _repeated(ledger, run)
    if prior is not None and shows(line, prior):
        return None
    home = find_home(ledger, bob, run)
    if home is None or home.locator in (line.locator, run.anchor):
        return None
    return Displaced(run, home)


def own_request(ledger: Ledger, bob: HomeBob, line: AgentRequest) -> Request | None:
    """The newest request of ``line``'s own task, before any rows have moved."""
    current = ledger.current_request(line.locator)
    if current is None:
        return None
    found = displaced(ledger, bob, line)
    if found is not None and current.generation <= found.run.generation:
        return None
    return current


def can_move(ledger: Ledger, line: AgentRequest, found: Displaced) -> bool:
    """Whether the run's rows may follow its task and leave ``line`` the address.

    A line that shows an earlier run of that task may be a restored copy of it, and the
    new address may have a history of its own.
    """
    return ledger.current_request(found.home.locator) is None and not any(
        shows(line, run) for run in ledger.generations_up_to(found.run)
    )


def make_way(
    ledger: Ledger, bob: HomeBob, line: AgentRequest, *, run: Request | None = None
) -> bool:
    """Let the rows of a task that has left ``line``'s address follow it.

    ``False`` means that they belong elsewhere and cannot move, so ``line`` may have
    neither their run nor one of its own.
    """
    found = displaced(ledger, bob, line, run=run)
    if found is None:
        return True
    return can_move(ledger, line, found) and ledger.move_requests(found.run, found.home)


def _look(bob: HomeBob, run: Request) -> tuple[AgentRequest | None, bool]:
    """The run's proved task, and whether an agent note is there at all.

    A note that bob cannot read, or finds twice, is there but proves nothing.
    """
    if run.bead_id is None:
        return None, False
    try:
        note = bob.show_agent(run.bead_id)
    except BobCommandError as exc:
        if exc.error_code == _NO_NOTE:
            return None, False
        if exc.error_code in _UNCLEAR_NOTE:
            return None, True
        raise
    if (
        note.origin != "dispatch"
        or note.request != run.request_id
        or not note.stem == note.bead == run.bead_id
        or note.task is None
    ):
        return None, True
    try:
        task = bob.request_for_task(note.task)
    except BobCommandError as exc:
        if exc.error_code in _UNCLEAR_TASK:
            return None, True
        raise
    return (task if task.block_id and shows(task, run) else None), True


def _repeated(ledger: Ledger, run: Request) -> Request | None:
    """The run that ``run`` is a redo of, while the redo is not bound to the task."""
    step = run.held_from if run.state is LedgerState.HELD else run.state
    if run.redo_change_id is None or step not in (
        LedgerState.RESERVED,
        LedgerState.DRAFTED,
    ):
        return None
    return ledger.previous(run)
