"""The run that a new one follows, for its bead: a link to it, and what it returned.

A task gets its next run in one of two ways. Either the line still links the last run,
and somebody tags it again, or the last run was filed in the task's Agent Log. In both,
the new bead derives from the old one and quotes its result, so the new agent knows what
is already there. A redo is neither of these: it carries the feedback instead.

**It is only as public as it was.** A bead that may be public shows nothing of a run
that is not known to be public, not even its bead ID, and launches without it.

Whatever is wrong with the old run never holds the new one.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Final, Protocol

from bob_sase.errors import BobCommandError
from bob_sase.ledger import Ledger
from bob_sase.mirror import clean_line, is_public_https, leaks_links, unlinked
from bob_sase.models import AgentNote, AgentRequest, LoggedEvidence, LoggedRun

#: What bob says when an agent note cannot be read, now or later.
_NO_NOTE: Final = frozenset(
    {"agent_note_missing", "agent_note_ambiguous", "agent_note_damaged"}
)


class NoteBob(Protocol):
    """The ``bob`` verb that reads one agent note."""

    def show_agent(self, stem: str) -> AgentNote: ...


@dataclass(frozen=True)
class PreviousRun:
    """The last run on a task, as far as its agent note tells."""

    #: ``None`` for a run that somebody started by hand.
    bead_id: str | None
    visibility: str | None
    state: str | None = None
    outcome: str | None = None
    summary: str | None = field(default=None, repr=False)
    verify: str | None = field(default=None, repr=False)
    evidence: tuple[LoggedEvidence, ...] = field(default=(), repr=False)

    @classmethod
    def of_logged(cls, run: LoggedRun) -> PreviousRun:
        return cls(
            bead_id=run.bead,
            visibility=run.visibility,
            state=run.logged_state,
            outcome=run.outcome,
            summary=run.summary,
            verify=run.verify,
            evidence=run.evidence,
        )

    @classmethod
    def of_note(cls, note: AgentNote) -> PreviousRun:
        links = {link.index: link for link in note.evidence_links}
        return cls(
            bead_id=note.bead,
            visibility=note.visibility,
            # A logged run reads ``dropped``, whatever it was before.
            state=str(note.raw.get("logged_state") or note.state),
            outcome=note.outcome,
            summary=note.summary,
            verify=note.verify,
            evidence=tuple(
                LoggedEvidence(text, link.url, link.status)
                if (link := links.get(index))
                else LoggedEvidence(text)
                for index, text in enumerate(note.evidence_items)
            ),
        )

    def for_bead(self, visibility: str) -> PreviousRun | None:
        """This run as a bead of ``visibility`` may show it, or ``None``."""
        if visibility == "private":
            return self
        if self.visibility != "public":
            return None
        # Bob's link can name a private repository that the text itself does not.
        own = tuple(
            item if item.status == "linked" else LoggedEvidence(item.text)
            for item in self.evidence
        )
        return PreviousRun(
            self.bead_id,
            self.visibility,
            self.state,
            self.outcome,
            self.summary,
            self.verify,
            own,
        )

    def render(self) -> str | None:
        """What the bead quotes, or ``None`` when the run left nothing to quote."""
        outcome = self.outcome
        if outcome is None and self.state is not None:
            outcome = f"none ({self.state.replace('_', ' ')})"
        facts = (
            ("Bead", self.bead_id),
            ("Outcome", outcome),
            ("Summary", self.summary),
            ("Check", self.verify),
        )
        lines = [f"{name}: {text}" for name, raw in facts if (text := _safe(raw))]
        evidence = list(_evidence_lines(self.evidence))
        if evidence:
            lines += ["Evidence:", *evidence]
        return "\n".join(lines) or None


def find_previous_run(
    line: AgentRequest,
    *,
    bob: NoteBob,
    ledger: Ledger,
    own_bead: str | None = None,
    claimed: str | None = None,
) -> PreviousRun | None:
    """The run before the one that ``line`` asks for. ``own_bead`` is never it.

    A run that the line links is newer than any that is logged. Bob reports the logged
    ones from the vault, so this finds a run of any machine, also after a move.
    ``claimed`` is the last run that this ledger knows, for a line that shows none: an
    agent may attach itself to a task whose old link somebody removed.
    """
    for stem in reversed(line.link_stems):
        if stem != own_bead:
            return _linked_run(stem, bob, ledger)
    for run in line.logged_runs:
        if run.is_settled and run.bead != own_bead:
            return PreviousRun.of_logged(run)
    if claimed is not None and claimed != own_bead:
        return _linked_run(claimed, bob, ledger)
    return None


def _linked_run(stem: str, bob: NoteBob, ledger: Ledger) -> PreviousRun | None:
    try:
        return PreviousRun.of_note(bob.show_agent(stem))
    except BobCommandError as exc:
        if exc.error_code not in _NO_NOTE:
            raise
    known = ledger.request_for_bead(stem)
    return None if known is None else PreviousRun(stem, known.visibility)


def _evidence_lines(evidence: Iterable[LoggedEvidence]) -> Iterable[str]:
    for item in evidence:
        text = _safe(item.text)
        url = item.url if item.url and is_public_https(item.url) else None
        if url and url not in text:
            text = f"{text} <{url}>".strip()
        if text:
            yield f"- {text}"


def _safe(text: str | None) -> str:
    """One line without a link that would trip :func:`~bob_sase.mirror.leaks_links`."""
    line = unlinked(" ".join((text or "").split()))
    if leaks_links(line):
        line = clean_line(line)
    return "" if leaks_links(line) else line


__all__ = ["NoteBob", "PreviousRun", "find_previous_run"]
