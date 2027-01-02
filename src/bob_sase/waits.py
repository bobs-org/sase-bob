"""What keeps a tagged task's agent from starting, from bob's own verdicts.

**Another task.**
A link whose label is in bob's ``relations.agent_wait_labels`` keeps the ``#agent`` tag
of its task waiting until the linked task has landed. bob alone judges that task and
reports a :class:`~bob_sase.models.TaskWait` for each link. This module only says which
of them still hold the task, and in which words:

- ``refused``: the task can never start as it is linked. It gets a warning row.
- Any other state but ``finished``: the tag stays where it is, and nothing else happens.

**An earlier run of the same task** that a person logged. Until its owner has settled it
(:mod:`bob_sase.logged_runs`), some of its agents may still work, so the tag stays, too.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from bob_sase.models import LoggedRun, TaskWait, WaitState

#: The states that hold a task, most urgent first. bob and Obsidian use this order, too.
URGENCY: Final[tuple[WaitState, ...]] = (
    "refused",
    "needs_you",
    "not_started",
    "waiting",
)
#: The warning row for each reason a link can never be satisfied: what is wrong, and the
#: fix. ``{label}`` is the link's own label. The ledger keeps this text, so it names no
#: task.
_ROWS: Final[Mapping[str, str]] = {
    "target_canceled": (
        "a task it {label} was canceled · remove that link, or link its replacement"
    ),
    "target_missing": "a task it {label} can't be found · fix or remove that link",
    "target_ambiguous": (
        "a task it {label} matches more than one · fix or remove that link"
    ),
    "not_a_task": (
        "it {label} something that isn't a task · link a task, or remove that link"
    ),
    "loop": "the tasks it {label} lead back to it · remove one of those links",
}
#: For a reason that only a newer bob knows.
_OTHER_ROW: Final = "a task it {label} can never land · fix or remove that link"


#: What to say instead of a machine's name while a block says ``sase @auto``.
MACHINE_TO_PICK: Final = "Bob will pick a machine"


def unfinished(waits: Sequence[TaskWait]) -> tuple[TaskWait, ...]:
    """What still holds the task, most urgent first. Equals keep their links' order."""
    held = (wait for wait in waits if wait.state != "finished")
    return tuple(sorted(held, key=lambda wait: URGENCY.index(wait.state)))


def refused_row(wait: TaskWait) -> str:
    """The warning row's text for a ``refused`` wait: reason and fix."""
    return _ROWS.get(wait.reason, _OTHER_ROW).format(label=wait.label)


def stopping_text(agent: str, machine: str | None) -> str:
    """What a tag waits for while a logged run may still have agents at work."""
    where = f" on {machine}" if machine else ""
    return f"waiting for {agent} to stop{where}"


def stopping_line(runs: Sequence[LoggedRun]) -> str:
    """The same for every run that holds one tag."""
    return " · ".join(stopping_text(run.agent, run.owner) for run in runs)


def early_start_note(count: int) -> str:
    """What a claim says when it starts a task that ``count`` others still hold."""
    return f"still waits for {count} other task{'' if count == 1 else 's'}"


__all__ = [
    "MACHINE_TO_PICK",
    "URGENCY",
    "early_start_note",
    "refused_row",
    "stopping_line",
    "stopping_text",
    "unfinished",
]
