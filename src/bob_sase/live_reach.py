"""Follow an edited task to the agents that work on it, and record how far it got.

This is the second half of the tick's ``updates`` stage. :mod:`bob_sase.live_updates`
keeps the bead's text current and adds the note about each change. For every request of
this machine, this half then:

1. **Reminds once** when the task was marked done. The agent is not stopped.
2. **Copies the notes to the epic** that a plan became, while that epic is open: its
   land agent follows the epic and not the bead. Phase workers and swarm researchers are
   not told.
3. **Asks SASE who has read what.** A change is read when every agent that has to read
   it did. Once a note is on an epic, the epic's agents count and not the bead's.
4. **Counts what the run missed,** once, at the first finished vault sync after it
   returned. An edit after that belongs to the next run.
5. **Writes the result on the agent note** (Bob's ``task_changes_*`` keys), and only
   when it differs from what the note says.

The ledger holds IDs, times, and counts. A copy is read from the bead and never kept.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final, Protocol

from bob_sase.asks import DONE_NOTE
from bob_sase.block_reservation import live_block_matches
from bob_sase.config import BobSaseConfig
from bob_sase.harvest import child_plan, read_issue_tree
from bob_sase.ledger import (
    Ledger,
    LedgerState,
    LiveCopy,
    LiveNote,
    LiveText,
    Request,
)
from bob_sase.ledger.rows import iso
from bob_sase.live_updates import SETTLE, UpdateDesk, is_followed, was_launched
from bob_sase.models import DONE_LANE, AgentRequest, TaskChanges, UpdateResult
from bob_sase.sase_api import (
    Beads,
    NoteRead,
    NotesByBead,
    SaseApiError,
    live_updates_on,
)

S = LedgerState

#: When a tick begins no other request.
REACH_SECONDS: Final = 30.0
#: How long after a return an edit can still be told from one for the next run. Only a
#: tick that comes later than this, for instance after an outage, has to go by what the
#: ledger knew when the run returned.
RECENT: Final = timedelta(hours=1)
#: The states of a run that returned, or was answered before its changes were counted.
_RETURNED: Final = frozenset(
    {S.REVIEW, S.REVIEW_THIN, S.DECLINED, S.FAILED, S.ACCEPTED}
)

REACH_COUNT_KEYS: Final = (
    "done_reminders",
    "epic_notes",
    "changes_read",
    "changes_missed",
    "change_facts",
)


class ReachBob(Protocol):
    """The one ``bob`` write this stage makes."""

    def record_task_changes(
        self, *, agent: str, request: str, changes: TaskChanges
    ) -> UpdateResult: ...


@dataclass(frozen=True)
class _Epic:
    """The epic that a bead's plan became."""

    id: str
    is_open: bool
    created_at: datetime | None

    def knew(self, seen: NoteRead) -> bool:
        """Whether the planner had read a note before there was an epic.

        The plan accounts for such a note, so the epic does not need it.
        """
        if not seen.read or seen.at is None:
            return seen.read
        return self.created_at is not None and seen.at <= self.created_at


@dataclass
class ReachDesk:
    """The follow-up of one ledger's live updates (the caller holds the lock)."""

    ledger: Ledger
    bob: ReachBob
    config: BobSaseConfig
    beads: Beads
    updates: UpdateDesk
    monotonic: Callable[[], float] = time.monotonic
    counts: Counter[str] = field(default_factory=Counter)

    # ------------------------------------------------------------------ #
    # What the tick asks
    # ------------------------------------------------------------------ #

    def waiting(self) -> bool:
        """Whether anything here, or an edited text, waits for the next vault sync."""
        if not live_updates_on(self.config):
            return False
        return self.updates.waiting() or any(
            self._uncounted(request, text) or self._done_waits(request, text)
            for request, text in self._texts()
        )

    def unread(self, project: str) -> NotesByBead:
        """The notes whose readers this run is going to ask about."""
        wanted: dict[str, set[str]] = {}
        if not live_updates_on(self.config):
            return wanted
        for request, text in self._texts():
            if request.destination.key != project or not (
                is_followed(request) or self._uncounted(request, text)
            ):
                continue
            for bead_id, note_ids in self._places(request).items():
                wanted.setdefault(bead_id, set()).update(note_ids)
        return wanted

    def run(self) -> Mapping[str, int]:
        """The whole ``updates`` stage: the texts first, then who has read them."""
        if not live_updates_on(self.config):
            return {}
        # The first reading of a tick decides whether Bob is asked about its last sync.
        self.updates.cancels.tasks.begin(synced=self.waiting())
        self.counts.update(self.updates.run())
        ends_at = self.monotonic() + REACH_SECONDS
        for request, _text in self._texts():
            if self.monotonic() >= ends_at:
                self.updates.cancels.keep_awake("out_of_time")
                break
            try:
                self._one(request)
            except Exception:
                # One bad bead or note never keeps the rest waiting.
                self.counts["deferred"] += 1
        return dict(self.counts)

    def _texts(self) -> list[tuple[Request, LiveText]]:
        """Every request that live updates know, with what is known about it."""
        known = {text.request_id: text for text in self.ledger.live_texts()}
        return [
            (request, known[request.request_id])
            for request in self.ledger.requests()
            if request.request_id in known and request.bead_id is not None
        ]

    # ------------------------------------------------------------------ #
    # One request
    # ------------------------------------------------------------------ #

    def _one(self, request: Request) -> None:
        if self.updates.cancels.logged(request):
            return
        text = self.ledger.live_text(request.request_id)
        if is_followed(request):
            line = self.updates.line(request)
            if line is not None and was_launched(request):
                text = self._compare_block(request, text, line)
                # Trouble with one step says nothing about the next.
                with self._tried_again():
                    self._remind_done(request, text, line)
            with self._tried_again():
                self._deliver(request, line)
        elif self._uncounted(request, text) and self._synced_since(request.state_since):
            self._count_missed(request, text)
        self._tell_bryan(request)

    @contextmanager
    def _tried_again(self) -> Iterator[None]:
        """Leave a step that SASE did not answer to the next tick."""
        try:
            yield
        except SaseApiError:
            self.updates.cancels.keep_awake("trouble")

    def _compare_block(
        self, request: Request, text: LiveText, line: AgentRequest
    ) -> LiveText:
        """Note whether the task's ``sase`` block is still the one the run has."""
        changed = not live_block_matches(request, line)
        if changed == text.block_changed:
            return text
        text = replace(text, block_changed=changed)
        self.ledger.save_live_text(text)
        return text

    def _synced_since(self, at: datetime) -> bool:
        """Whether a whole vault sync ran between ``at`` and this tick's readings."""
        synced_at = self.updates.cancels.tasks.synced_at
        return synced_at is not None and synced_at >= at

    # ------------------------------------------------------------------ #
    # Marked done
    # ------------------------------------------------------------------ #

    def _done_waits(self, request: Request, text: LiveText) -> bool:
        return (
            text.done_since is not None
            and is_followed(request)
            and not self._was_reminded(request)
        )

    def _was_reminded(self, request: Request) -> bool:
        return any(note.done for note in self.ledger.live_notes(request.request_id))

    def _remind_done(
        self, request: Request, text: LiveText, line: AgentRequest
    ) -> None:
        """Tell the agent once that its task was marked done.

        The status keys pass through ``[x]``, so the task has to stay done as long as an
        edit has to stay the same.
        """
        if line.lane != DONE_LANE:
            if text.done_since is not None:
                self.ledger.save_live_text(replace(text, done_since=None))
            return
        if self._was_reminded(request):
            return
        now = self.ledger.now()
        if text.done_since is None:
            self.ledger.save_live_text(replace(text, done_since=now))
            return
        if (
            now - text.done_since < SETTLE
            or not self._synced_since(text.done_since)
            or not self.updates.may_tell(request, line)
        ):
            return
        assert request.bead_id is not None
        told = self.beads.remind_done(
            request.destination.key, request.bead_id, DONE_NOTE
        )
        if told.current and told.published:
            self.ledger.record_live_notes(request.request_id, told.note_ids, done=True)
            self.counts["done_reminders"] += 1

    # ------------------------------------------------------------------ #
    # Who has read it
    # ------------------------------------------------------------------ #

    def _places(self, request: Request) -> dict[str, list[str]]:
        """Where each unread note is waiting to be read: the epic, once it is there."""
        assert request.bead_id is not None
        copies = self._copies(request)
        places: dict[str, list[str]] = {}
        for note in self._unread_notes(request):
            copied = copies.get(note.note_id)
            if copied is None:
                places.setdefault(request.bead_id, []).append(note.note_id)
            else:
                places.setdefault(copied.epic_id, []).append(copied.copy_id)
        return places

    def _copies(self, request: Request) -> dict[str, LiveCopy]:
        """The newest copy of each note that has one."""
        copies = self.ledger.live_copies(request.request_id)
        return {copied.note_id: copied for copied in copies}

    def _unread_notes(self, request: Request) -> list[LiveNote]:
        notes = self.ledger.live_notes(request.request_id)
        return [note for note in notes if note.read_at is None]

    def _deliver(self, request: Request, line: AgentRequest | None = None) -> None:
        """Record what was read, and give an open epic the notes that it lacks.

        Without a ``line``, nothing is copied. Raises when SASE cannot say who has read
        what: an unanswered question is not an unread note.
        """
        unread = self._unread_notes(request)
        if not unread:
            return
        project = request.destination.key
        epic = self._epic(request)
        seen = self.beads.note_reads(project, self._places(request))
        copies = self._copies(request)
        lacking: list[str] = []
        for note in unread:
            copied = copies.get(note.note_id)
            found = seen.get(note.note_id if copied is None else copied.copy_id)
            found = found or NoteRead()
            is_read = found.read
            if copied is None and epic is not None and epic.is_open:
                is_read = epic.knew(found)
            if is_read:
                self.ledger.record_live_read(
                    request.request_id, note.note_id, found.at or self.ledger.now()
                )
                self.counts["changes_read"] += 1
            elif epic is not None and (copied is None or copied.epic_id != epic.id):
                lacking.append(note.note_id)
        if epic is None or not epic.is_open or not lacking or line is None:
            return
        if self.updates.may_tell(request, line):
            self._copy(request, epic, lacking)

    def _epic(self, request: Request) -> _Epic | None:
        """The newest epic of the bead's plan, or ``None`` when it has none."""
        assert request.bead_id is not None
        rows = read_issue_tree(self.beads, request.destination.key)
        if rows is None:
            raise SaseApiError("bead_issue_tree")
        row = child_plan(rows, request.bead_id)
        if row is None:
            return None
        created_at: datetime | None = None
        with suppress(TypeError, ValueError):
            created_at = datetime.fromisoformat(row.get("created_at") or "")
        if created_at is not None and created_at.utcoffset() is None:
            created_at = None
        is_open = str(row["status"]).casefold() != "closed"
        return _Epic(str(row["id"]), is_open, created_at)

    def _copy(self, request: Request, epic: _Epic, note_ids: Sequence[str]) -> None:
        assert request.bead_id is not None
        known = self.ledger.live_copies(request.request_id)
        copied = self.beads.copy_notes(
            request.destination.key,
            request.bead_id,
            epic.id,
            note_ids,
            known=[item.copy_id for item in known if item.epic_id == epic.id],
        )
        if not copied.published:
            return  # The next tick finds them on the epic and pushes them.
        self.ledger.record_live_copies(
            request.request_id,
            [LiveCopy(note, epic.id, copy_) for note, copy_ in copied.copies.items()],
        )
        self.counts["epic_notes"] += len(copied.copies)

    # ------------------------------------------------------------------ #
    # After the return
    # ------------------------------------------------------------------ #

    @staticmethod
    def _uncounted(request: Request, text: LiveText) -> bool:
        """Whether the run returned, and nobody has said yet what it missed."""
        return request.state in _RETURNED and text.missed is None and text.followed

    def _count_missed(self, request: Request, text: LiveText) -> None:
        """Count the changes that the run returned without, once and for all."""
        self._deliver(request)
        unread = sum(not note.done for note in self._unread_notes(request))
        unsent: bool | None
        if self.ledger.now() - request.state_since <= RECENT:
            unsent = self.updates.unsent(request, text)
            if unsent is None:
                self.counts["deferred"] += 1
                return
        else:
            unsent = text.reason is not None or text.unsent_since is not None
        missed = unread + int(unsent)
        # A task that only moved was refused too, and that is no change it missed.
        reason = text.reason if unsent else None
        self.ledger.save_live_text(replace(text, missed=missed, reason=reason))
        self.counts["changes_missed"] += missed

    # ------------------------------------------------------------------ #
    # The agent note
    # ------------------------------------------------------------------ #

    def _tell_bryan(self, request: Request) -> None:
        """Write what became of the changes, when the agent note says something else."""
        assert request.bead_id is not None
        text = self.ledger.live_text(request.request_id)
        note = self.updates.cancels.tasks.note(request)
        if note is None or note.task_changes is None:
            return  # No note yet, or this bob does not know the keys.
        changes = task_changes(
            text,
            self.ledger.live_notes(request.request_id),
            is_picked_up=bool(text.missed) and self._is_superseded(request),
        )
        if changes == note.task_changes:
            return
        self.bob.record_task_changes(
            agent=request.bead_id, request=request.request_id, changes=changes
        )
        self.counts["change_facts"] += 1

    def _is_superseded(self, request: Request) -> bool:
        """Whether a later run of the task has a bead, which holds the current text."""
        latest = self.ledger.current_request(request.anchor)
        return (
            latest is not None
            and latest.generation > request.generation
            and latest.bead_id is not None
        )


def task_changes(
    text: LiveText, notes: Sequence[LiveNote], *, is_picked_up: bool = False
) -> TaskChanges:
    """What the agent note should say about the changes to its task.

    ``is_picked_up`` says that a later run has what this one missed. Reminders that the
    task was marked done are not changes to what it asks for, so they do not count.
    """
    changes = [note for note in notes if not note.done]
    read = [note.read_at for note in changes if note.read_at is not None]
    is_read = bool(changes) and len(read) == len(changes)
    facts = TaskChanges(
        sent=len(changes),
        at=iso(changes[-1].sent_at) if changes else None,
        read_at=iso(max(read)) if is_read else None,
        block_changed=text.block_changed,
    )
    if text.missed is None:
        if text.reason is not None:
            return replace(facts, state="blocked", reason=text.reason)
        state = "read" if is_read else "sent"
        return replace(facts, state=state) if changes else facts
    if text.missed == 0:
        return replace(facts, state="read") if is_read else facts
    if is_picked_up:
        return facts
    return replace(facts, state="missed", missed=text.missed, reason=text.reason)


__all__ = [
    "REACH_COUNT_KEYS",
    "REACH_SECONDS",
    "RECENT",
    "ReachBob",
    "ReachDesk",
    "task_changes",
]
