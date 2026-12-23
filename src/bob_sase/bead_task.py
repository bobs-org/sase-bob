"""The Bob task a dispatched bead was made for.

A worker knows only its bead. The bead's agent note names the task, and bob
keeps that link right when the task moves to another note, so
``sase bob answer`` and ``sase bob mail`` both start here.
"""

from __future__ import annotations

from typing import Protocol

from bob_sase.errors import BobSaseError
from bob_sase.models import AgentNote


class BeadTaskRefused(BobSaseError):
    """This bead has no Bob task; nothing was read or written for it."""

    def __init__(self, code: str, message: str, *, hint: str | None = None) -> None:
        super().__init__(message, hint=hint)
        self.code = code


class NoteBob(Protocol):
    """The ``bob`` read this needs (:class:`~bob_sase.bob_client.BobClient`)."""

    def show_agent(self, stem: str) -> AgentNote: ...


def task_of_bead(bead_id: str, bob: NoteBob) -> str:
    """The locator of ``bead_id``'s Bob task, as its agent note links it now."""
    note = bob.show_agent(bead_id)
    if note.bead != bead_id:
        raise BeadTaskRefused(
            "not_a_task_bead",
            f"{bead_id} is an agent note in Bob, not the bead of a Bob task",
            hint="pass the ID of the bead this agent is working on",
        )
    if note.task is None:
        raise BeadTaskRefused(
            "no_task",
            f"{bead_id}'s agent note no longer names a Bob task",
            hint="ask Bryan where the task went, or record a partial return",
        )
    return note.task


__all__ = ["BeadTaskRefused", "NoteBob", "task_of_bead"]
