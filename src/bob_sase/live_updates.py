"""Keep a bead's task text current while its Bob task changes.

This is the dispatch tick's second stage (:mod:`bob_sase.tick`), right after canceled
tasks, and like that one it runs whatever the intake switch says. It follows every
request of this machine that has a bead, from the draft until the run returns:

1. **Compare.** The bead is the memory: the task as it reads now is rendered the way a
   draft renders it, and compared with the text on the bead
   (:func:`bob_sase.asks.compare_asks`). A new due date or log line alone sends nothing.
2. **Settle.** A text goes out once it was read twice with a finished vault sync in
   between and has stayed the same for :data:`SETTLE`. While edits go on, the second
   condition ends after :data:`PATIENCE`.
3. **Check.** Right before the write, the task and its destination pass the checks of a
   draft again. One failure and the bead stays as it is. The ledger keeps a reason code.
4. **Write.** New files go up first. Text, title, and one note then go into one commit
   (:func:`bob_sase.sase_api.update_task_in_store`). Before a launch there is no note.
   A report that the text names has reached the agent then, so the check for late links
   (:mod:`bob_sase.late_links`) sends no second note about it.

A task that is canceled, missing, or another machine's is left alone. The ledger holds
digests, times, and counts, never vault text, and nothing here holds or fails a request.
"""

from __future__ import annotations

import hashlib
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, Final, Literal, Protocol, TypeGuard

from bob_sase.asks import AskChanges, compare_asks, parse_task, update_note
from bob_sase.block_reservation import recheck_mode
from bob_sase.cancel import CancelDesk
from bob_sase.config import BobSaseConfig
from bob_sase.draft import (
    GONE_CODES,
    UNPUBLISHED,
    AttachmentBob,
    TaskProjection,
    prepare_projection,
    project_task,
)
from bob_sase.errors import BobCommandError, BobImageUnavailableError, BobSaseError
from bob_sase.intake import Directory
from bob_sase.ledger import Ledger, LedgerState, LinkedTarget, LiveText, Request
from bob_sase.linked_reports import Authors, report_key
from bob_sase.linked_section import REPORT_RULE
from bob_sase.linked_tasks import LinkBob, LinkedTaskFinder, TimeBudget
from bob_sase.mirror import (
    RENDERER_VERSION,
    email_title,
    leaks_links,
    short_title,
    title_of,
)
from bob_sase.models import (
    CANCELED_LANE,
    DONE_LANE,
    AgentRequest,
    SaseBlock,
    owner_of,
)
from bob_sase.sase_api import (
    BeadRecord,
    Beads,
    SaseApiError,
    TaskUpdate,
    live_updates_on,
)
from bob_sase.sase_client import SaseProject
from bob_sase.scan import chain_of, classify, private_source, qualify_exposure
from bob_sase.store import StoreError, upload_all
from bob_sase.task_types import BOB_TASK_FIELD

S = LedgerState

#: How long a text has to stay the same, and when that no longer matters because the
#: bead has been behind for too long.
SETTLE: Final = timedelta(seconds=60)
PATIENCE: Final = timedelta(minutes=5)
#: When a text that could not go out is checked again, though nobody edited the task.
RETRY: Final = timedelta(minutes=10)
#: When a tick begins no other bead.
STAGE_SECONDS: Final = 30.0

LIVE_COUNT_KEYS: Final = ("task_updates", "update_notes", "update_blocked")

#: Why a text could not go to its bead. These are the codes that Bob knows as
#: ``task_changes_reason``, so nothing here can carry vault text.
Reason = Literal[
    "attachment_not_found",
    "attachment_too_large",
    "attachment_unsupported",
    "destination_changed",
    "needs_update",
    "other",
    "private_link",
    "private_note",
    "store_unavailable",
    "store_unknown",
    "task_unavailable",
]
#: What the checks of a draft call them.
_STORE_REASONS: Final[Mapping[str, Reason]] = {
    "attachment_not_found": "attachment_not_found",
    "attachment_too_large": "attachment_too_large",
    "attachment_unsupported": "attachment_unsupported",
    "attachment_capability": "needs_update",
    "image_capability": "needs_update",
    "media_capability": "needs_update",
    "destination_changed": "destination_changed",
    "store_unknown": "store_unknown",
    "store_unavailable": "store_unavailable",
    "unpublished_bytes": "store_unavailable",
    "upload_incomplete": "store_unavailable",
}
_EXPOSURE_REASONS: Final[Mapping[str, Reason]] = {
    "gmail_private_required": "destination_changed",
    "private_source": "private_note",
    "store_unknown": "store_unknown",
}
#: The trouble that passes by itself, so the next tick tries again.
_PASSING: Final[frozenset[Reason]] = frozenset({"store_unavailable"})


class LiveBob(AttachmentBob, LinkBob, Protocol):
    """The ``bob`` reads this stage makes. It writes nothing to the vault."""


class _Refused(Exception):
    """The text must not go to the bead, or cannot."""

    def __init__(self, reason: Reason) -> None:
        super().__init__(reason)
        self.reason = reason


class _Later(Exception):
    """The task moved while it was read. The next tick reads it again."""


@dataclass(frozen=True)
class LiveStatus:
    """What the live updates of a machine have done, in counts and codes only."""

    #: Beads that are followed now, and those that lack the current text.
    followed: int = 0
    behind: int = 0
    #: Texts written and notes sent so far, for every bead there ever was.
    updates: int = 0
    notes: int = 0
    #: Notes on followed beads that an agent has yet to read.
    unread: int = 0
    #: Changes that runs returned without.
    missed: int = 0
    #: Followed beads whose text could not go out, by :data:`Reason`.
    blocked: Mapping[str, int] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "followed": self.followed,
            "behind": self.behind,
            "updates": self.updates,
            "notes": self.notes,
            "unread": self.unread,
            "missed": self.missed,
            "blocked": dict(self.blocked),
        }


def load_live_status(ledger: Ledger) -> LiveStatus:
    """What ``sase bob dispatch status`` and ``sase bob doctor`` say about updates."""
    followed = _texts(ledger)
    every = ledger.live_texts()
    blocked = Counter(text.reason for _, text in followed if text.reason)
    waiting = [ledger.live_notes(request.request_id) for request, _ in followed]
    return LiveStatus(
        followed=len(followed),
        behind=sum(text.watch_digest is not None for _, text in followed),
        updates=sum(text.updates for text in every),
        notes=sum(len(ledger.live_notes(text.request_id)) for text in every),
        unread=sum(note.read_at is None for notes in waiting for note in notes),
        missed=sum(text.missed or 0 for text in every),
        blocked=dict(sorted(blocked.items())),
    )


def _texts(ledger: Ledger) -> list[tuple[Request, LiveText]]:
    """Every request to follow, and how far its bead has been kept current."""
    known = {text.request_id: text for text in ledger.live_texts()}
    return [
        (request, known.get(request.request_id) or LiveText(request.request_id))
        for request in ledger.requests()
        if is_followed(request)
    ]


@dataclass(frozen=True)
class _News:
    """One task as it reads now, next to its bead."""

    #: ``None`` for a done task, which nobody has to render.
    projection: TaskProjection | None = field(default=None, repr=False)
    #: What the bead lacks, or ``None`` when it needs nothing now.
    changes: AskChanges | None = field(default=None, repr=False)


@dataclass
class UpdateDesk:
    """The live task texts of one ledger (the caller holds the lock)."""

    ledger: Ledger
    bob: LiveBob
    directory: Directory
    config: BobSaseConfig
    beads: Beads
    cancels: CancelDesk
    image_uploader: object | None = None
    analyzer: Any | None = None
    monotonic: Callable[[], float] = time.monotonic
    counts: Counter[str] = field(default_factory=Counter)
    _finder: LinkedTaskFinder = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._finder = LinkedTaskFinder(
            bob=self.bob,
            directory=self.directory,
            config=self.config,
            ledger=self.ledger,
            analyzer=self.analyzer,
            clock=self.monotonic,
            gathering=TimeBudget(STAGE_SECONDS, self.monotonic),
            # Live edits never rewrite the Linked Tasks section.
            include_plans=False,
        )

    def waiting(self) -> bool:
        """Whether a text waits for the next vault sync before it can go out."""
        return live_updates_on(self.config) and any(
            text.watch_digest is not None for _, text in _texts(self.ledger)
        )

    def unfinished(self) -> bool:
        """Whether a write has yet to go through, or waits for a store to answer."""
        return live_updates_on(self.config) and any(
            text.writing_digest is not None or text.reason in _PASSING
            for _, text in _texts(self.ledger)
        )

    def run(self) -> Mapping[str, int]:
        """One tick's pass over every bead whose task may have changed."""
        if not live_updates_on(self.config):
            return {}
        due = _texts(self.ledger)
        if not due:
            return {}
        self.cancels.tasks.begin(synced=self.waiting())
        deadline = self.monotonic() + STAGE_SECONDS
        # The one looked at longest ago comes first, so no slow bead starves the others.
        due.sort(key=lambda item: item[1].checked_at or item[0].created_at)
        for request, text in due:
            if self.monotonic() >= deadline:
                self.cancels.keep_awake("out_of_time")
                break
            try:
                self._one(request, text)
            except _Later:
                self.counts["deferred"] += 1
            except Exception:
                # One bad task, answer, or store never keeps the rest waiting.
                self._block(request, "other")
                self.cancels.keep_awake("trouble")
        return dict(self.counts)

    # ------------------------------------------------------------------ #
    # One bead
    # ------------------------------------------------------------------ #

    def _one(self, request: Request, text: LiveText) -> None:
        try:
            if self.cancels.logged(request):
                return
            line = self.cancels.tasks.line(request)
        except BobSaseError as exc:
            if not _is_gone(exc):
                raise _Later from exc
            if text.watch_digest is not None:
                self._block(request, "task_unavailable")
            return
        if not self._ours(request, line):
            if text.watch_digest is not None:
                # Should it come back, its text has to settle again.
                self.ledger.save_live_text(
                    replace(text, watch_digest=None, watch_since=None)
                )
            return
        if self._seen(text, line):
            return
        try:
            self._follow(request, text, line)
        except _Refused as refused:
            self._block(request, refused.reason, line)

    def _follow(self, request: Request, text: LiveText, line: AgentRequest) -> None:
        """Bring the bead a step closer to its task."""
        project = self._project(request)
        bead = self._bead(request, text)
        if bead is None:
            return
        self._refuse_hidden(line, bead)
        try:
            news = self._news(request, text, line, project, bead)
        except _Refused:
            # Nobody knows what the text would be, so the task itself has to settle.
            if self._settled(text, f"task:{line.digest}"):
                raise
            return
        now = news.projection
        if now is None or news.changes is None:
            if text.writing_digest is not None:
                old = bead.fields[BOB_TASK_FIELD]
                text = self._write(request, text, line, now, TaskUpdate(old, old))
            self._rest(text, line)
        elif self._settled(text, now.digest()):
            update = self._cleared(request, line, project, bead, now, news.changes)
            self._rest(self._write(request, text, line, now, update), line)

    # ------------------------------------------------------------------ #
    # What the follow-up asks (:mod:`bob_sase.live_reach`)
    # ------------------------------------------------------------------ #

    def line(self, request: Request) -> AgentRequest | None:
        """The request's task, unless it is gone, canceled, or another machine's."""
        try:
            line = self.cancels.tasks.line(request)
        except BobSaseError:
            return None
        return line if self._ours(request, line) else None

    def may_tell(self, request: Request, line: AgentRequest) -> bool:
        """Whether the run goes on, and a draft would still send its task to a bead."""
        assert request.bead_id is not None
        try:
            project = self._project(request)
            bead = self.beads.bead(project.key, request.bead_id)
            if not _takes_updates(bead):
                return False
            self._refuse_hidden(line, bead)
            self._may_go(request, line, project, bead)
        except _Refused:
            return False
        return True

    def unsent(self, request: Request, text: LiveText) -> bool | None:
        """Whether the task asks for something that its bead was never told.

        This is for a run that has returned, so nothing is sent and the checks before a
        write do not apply. ``None`` when nobody can say right now.
        """
        assert request.bead_id is not None
        try:
            line = self.cancels.tasks.line(request)
        except BobSaseError as exc:
            # A task that is gone was changed only if an edit was waiting by then.
            return text.watch_digest is not None if _is_gone(exc) else None
        if not owner_of(line).owned or line.lane == CANCELED_LANE:
            return False
        if text.reason is None and text.checked_digest == _reading(line):
            return False
        try:
            bead = self.beads.bead(request.destination.key, request.bead_id)
            if bead is None or BOB_TASK_FIELD not in bead.fields:
                return False
            project = self._project(request)
            changes = self._news(request, text, line, project, bead).changes
        except _Refused:
            return True  # It was edited, and cannot even be rendered.
        except (_Later, SaseApiError):
            return None
        return changes is not None and changes.remind

    # ------------------------------------------------------------------ #
    # Parts of one step
    # ------------------------------------------------------------------ #

    def _refuse_hidden(self, line: AgentRequest, bead: BeadRecord) -> None:
        """Refuse a task that has moved under a private note.

        A bead names the note of its task unless that note is private. Not even a
        private store hears of the move.
        """
        was = parse_task(bead.fields[BOB_TASK_FIELD])
        if (was is None or was.header) and private_source(line, self.config):
            raise _Refused("private_note")

    def _ours(self, request: Request, line: AgentRequest) -> bool:
        """Whether the task still is this machine's, and nobody is canceling it."""
        return (
            owner_of(line).owned
            and line.lane != CANCELED_LANE
            and not self.cancels.waits(request)
        )

    def _seen(self, text: LiveText, line: AgentRequest) -> bool:
        """Whether nothing has happened to the task since it was last compared.

        A picture that is replaced by another under the same name changes no task, so it
        is noticed with the next edit.
        """
        if (
            text.checked_digest != _reading(line)
            or text.checked_at is None
            or text.writing_digest is not None
            or (text.renderer_version or 1) != RENDERER_VERSION
        ):
            return False
        # A file, a route, or a setting can clear a refusal without any edit.
        return text.reason is None or self.ledger.now() - text.checked_at < RETRY

    def _project(self, request: Request) -> SaseProject:
        for project in self.directory.projects():
            if project.key == request.destination.key:
                return project
        raise _Refused("store_unknown")

    def _bead(self, request: Request, text: LiveText) -> BeadRecord | None:
        """The bead, unless its run is over or it was drafted without a task text."""
        assert request.bead_id is not None
        try:
            bead = self.beads.bead(request.destination.key, request.bead_id)
        except SaseApiError as exc:
            if text.watch_digest is None:
                raise _Later from exc
            raise _Refused("store_unavailable") from exc
        return bead if _takes_updates(bead) else None

    def _news(
        self,
        request: Request,
        text: LiveText,
        line: AgentRequest,
        project: SaseProject,
        bead: BeadRecord,
    ) -> _News:
        if line.lane == DONE_LANE:
            # A done task asks for nothing more, and bob then counts what is open in it
            # as met. The agent hears that it is done (:mod:`bob_sase.live_reach`). Its
            # files are not even read: bob serves none from a ``done/`` archive.
            return _News()
        with _draft_rules():
            projection = project_task(
                bob=self.bob,
                project=project,
                line=line,
                config=self.config,
                finder=self._finder,
                image_uploader=self.image_uploader,
                visibility=request.visibility,
                existing_files=bead.files,
                authors=Authors.for_request(request, bead),
            )
        old, new = bead.fields[BOB_TASK_FIELD], projection.worker.text
        if old == new:
            return _News(projection)
        if (text.renderer_version or 1) != RENDERER_VERSION:
            # The renderer changed, not the task, so there is nobody to tell.
            return _News(projection, AskChanges())
        changes = compare_asks(
            old,
            new,
            task_links=projection.worker.task_links,
            own_agents=own_agents(request, bead, (old, new)),
        )
        return _News(projection, changes if changes.update else None)

    # ------------------------------------------------------------------ #
    # When
    # ------------------------------------------------------------------ #

    def _settled(self, text: LiveText, digest: str) -> bool:
        """Whether this text may go out now; starts or restarts its clock if not.

        Every reading here is newer than ``synced_at``, so a sync that began after the
        first one ran in full between the two.
        """
        now = self.ledger.now()
        unsent_since = text.unsent_since or now
        if text.watch_digest != digest or text.watch_since is None:
            self.ledger.save_live_text(
                replace(
                    text,
                    watch_digest=digest,
                    watch_since=now,
                    unsent_since=unsent_since,
                )
            )
            return False
        synced_at = self.cancels.tasks.synced_at
        if synced_at is None or synced_at < text.watch_since:
            return False
        return now - text.watch_since >= SETTLE or now - unsent_since >= PATIENCE

    def _rest(self, text: LiveText, line: AgentRequest) -> None:
        """The bead needs nothing. Look again when the task changes."""
        self.ledger.save_live_text(
            replace(
                text,
                renderer_version=RENDERER_VERSION,
                checked_digest=_reading(line),
                checked_at=self.ledger.now(),
                watch_digest=None,
                watch_since=None,
                unsent_since=None,
                reason=None,
                reason_since=None,
            )
        )

    def _block(
        self, request: Request, reason: Reason, line: AgentRequest | None = None
    ) -> None:
        """Remember why the bead does not get the text, and look again later."""
        now = self.ledger.now()
        text = self.ledger.live_text(request.request_id)
        if text.reason != reason:
            text = replace(text, reason=reason, reason_since=now)
            self.counts["update_blocked"] += 1
        if line is not None:
            again = reason in _PASSING
            text = replace(text, checked_digest=None if again else _reading(line))
        self.ledger.save_live_text(replace(text, checked_at=now))

    # ------------------------------------------------------------------ #
    # The write
    # ------------------------------------------------------------------ #

    def _cleared(
        self,
        request: Request,
        line: AgentRequest,
        project: SaseProject,
        bead: BeadRecord,
        projection: TaskProjection,
        changes: AskChanges,
    ) -> TaskUpdate:
        """The update, once everything that a draft checks allows it.

        Its new files are uploaded by then, because a bead must never name a file that
        nobody can open.
        """
        self._may_go(request, line, project, bead)
        text = projection.worker.text
        fresh = projection.without_files(bead.files)
        title = self._title(request, line, bead, projection)
        note = update_note(changes, [item.name for item in fresh.manifest]) or ""
        if note and self._needs_reading_rule(request, bead, projection):
            note = f"{note}\n\n{REPORT_RULE}"
        if any(leaks_links(words) for words in (text, title or "", note)):
            raise _Refused("private_link")
        with _draft_rules():
            prepared, uploader = prepare_projection(
                fresh,
                project=project,
                directory=self.directory,
                config=self.config,
                image_uploader=self.image_uploader,
                authorized_visibility=request.visibility,
            )
            self._still_reads(request, line)
            upload_all(prepared, uploader=uploader)
        return TaskUpdate(
            text,
            bead.fields[BOB_TASK_FIELD],
            title=title,
            note=note,
            attachments=prepared.wires,
        )

    def _needs_reading_rule(
        self, request: Request, bead: BeadRecord, projection: TaskProjection
    ) -> bool:
        """Whether the text names a report that no draft or note has explained yet."""
        if REPORT_RULE in bead.description:
            return False
        known = {
            target.locator for target in self.ledger.linked_targets(request.request_id)
        }
        return not known.issuperset(_report_keys(projection))

    def _write(
        self,
        request: Request,
        text: LiveText,
        line: AgentRequest,
        projection: TaskProjection | None,
        update: TaskUpdate,
    ) -> LiveText:
        """Hand the update to the store, and record what the bead has after it.

        ``writing_digest`` goes into the ledger first. If this tick dies, or the commit
        does not reach the remote, the next one finishes the same write.
        """
        assert request.bead_id is not None
        written = update.text != update.replaces
        text = replace(text, writing_digest=_reading(line))
        self.ledger.save_live_text(text)
        known = self.ledger.live_notes(request.request_id)
        try:
            result = self.beads.update_task(
                request.destination.key,
                request.bead_id,
                replace(
                    update,
                    launched=was_launched(request),
                    known_notes=frozenset(note.note_id for note in known),
                ),
            )
        except SaseApiError as exc:
            raise _Refused("store_unavailable") from exc
        if not result.current:
            # The run returned, or the store has a text this tick did not see.
            self.ledger.save_live_text(replace(text, writing_digest=None))
            raise _Later
        if projection is not None and update.text == projection.worker.text:
            digest = projection.digest()
            self.ledger.record_mirror_digest(request.request_id, digest)
            if result.note_ids:
                self.ledger.record_linked_targets(
                    request.request_id, map(LinkedTarget, _report_keys(projection))
                )
        self.ledger.record_live_notes(request.request_id, result.note_ids)
        self.counts["update_notes"] += len(result.note_ids)
        if written or result.note_ids:
            self.counts["task_updates"] += 1
            text = replace(text, updates=text.updates + 1, updated_at=self.ledger.now())
        if result.published:
            text = replace(text, writing_digest=None)
        self.ledger.save_live_text(text)
        return text

    def _may_go(
        self,
        request: Request,
        line: AgentRequest,
        project: SaseProject,
        bead: BeadRecord,
    ) -> None:
        """Refuse a task that a draft would not send to this bead's store now.

        The recipe is the one the bead was launched with, whatever the task's block says
        by now: that one is for the next run.
        """
        text = bead.fields.get("sase_block")
        block = SaseBlock.absent() if text is None else SaseBlock.for_text(text)
        reserved = replace(line, sase_block=block)
        item = classify(
            reserved,
            projects=self.directory.projects(),
            config=self.config,
            visibility=self.directory.visibility,
            mode=recheck_mode(request),
            analyzer=self.analyzer,
        )
        if item.route is None or item.store is None:
            raise _Refused("destination_changed")
        refusals = qualify_exposure(reserved, item.route, item.store, self.config)
        # What needs hiding comes first: it says more than where the task went.
        for refusal in refusals:
            if refusal.code == "private_source":
                raise _Refused("private_note")
        if item.route.project.key != project.key:
            raise _Refused("destination_changed")
        for refusal in refusals:
            raise _Refused(_EXPOSURE_REASONS.get(refusal.code, "other"))
        if item.store.visibility != request.visibility:
            raise _Refused("destination_changed")

    def _still_reads(self, request: Request, line: AgentRequest) -> None:
        """Read the task once more, right before anything leaves this machine."""
        try:
            now = self.cancels.tasks.line(request, again=True)
        except BobSaseError as exc:
            raise _Later from exc
        if now.digest != line.digest or not self._ours(request, now):
            raise _Later

    @staticmethod
    def _title(
        request: Request,
        line: AgentRequest,
        bead: BeadRecord,
        projection: TaskProjection,
    ) -> str | None:
        """The bead's new title, or ``None`` to keep it, as one that a person wrote."""
        written = {
            title_of(bead.fields[BOB_TASK_FIELD]),
            email_title(request.block_id),
            email_title(None),
        }
        title = short_title(line, projection.worker, request.block_id)
        return title if bead.title in written and title != bead.title else None


def _report_keys(projection: TaskProjection) -> list[str]:
    """What the ledger calls each report that the text says how to open."""
    return [report_key(report, "") for report in projection.worker.reports]


def is_followed(request: Request) -> bool:
    """Whether the request has a bead whose run has not returned.

    An interrupted attach belongs to the claiming worker until it is launched, and a
    bead that was never published may still get another ID.
    """
    return (
        request.bead_id is not None
        and not request.is_terminal
        and request.reason != UNPUBLISHED
        and (request.claim_source == "intake" or request.state is S.LAUNCHED)
    )


def _takes_updates(bead: BeadRecord | None) -> TypeGuard[BeadRecord]:
    """Whether the bead's run goes on. One drafted without a task text gets none."""
    return (
        bead is not None
        and not bead.is_closed
        and bead.return_record is None
        and BOB_TASK_FIELD in bead.fields
    )


def was_launched(request: Request) -> bool:
    """Whether an agent may be at work, as far as the ledger knows."""
    return (
        request.state is S.LAUNCHED
        or request.launch_submitted_at is not None
        or request.claim_source != "intake"
    )


def _reading(line: AgentRequest) -> str:
    """A digest of all that a comparison depends on: the task, and the notes above it.

    Bob's own digest covers the task's lines alone, so a move does not change it.
    """
    above = (entry.stem for entry in chain_of(line))
    parts = "\n".join([line.digest, line.residence, *above])
    return hashlib.sha256(parts.encode()).hexdigest()


def _is_gone(exc: BobSaseError) -> bool:
    """Whether bob says that the task is not there, or not only once."""
    code = exc.error_code if isinstance(exc, BobCommandError) else None
    return code is not None and (code in GONE_CODES or "ambiguous" in code)


@contextmanager
def _draft_rules() -> Iterator[None]:
    """Turn what a draft holds or retries for into the words of this module."""
    try:
        yield
    except StoreError as exc:
        raise _Refused(_STORE_REASONS.get(exc.reason, "other")) from exc
    except BobImageUnavailableError as exc:
        raise _Refused("needs_update") from exc
    except BobCommandError as exc:
        raise _Later from exc


def own_agents(
    request: Request, bead: BeadRecord, texts: Iterable[str]
) -> frozenset[str]:
    """Who signed a note in ``texts`` and works on this very bead.

    That is the worker, whoever holds the bead, the rest of its swarm, and the agents of
    the epic that its plan became. A machine name may come before the bead ID.
    """
    authors = Authors.for_request(request, bead)
    signers = {
        part.signer
        for text in texts
        if (task := parse_task(text)) is not None
        for part in task.parts
        if part.signer
    }
    return frozenset(name for name in signers if authors.includes(name))


__all__ = [
    "LIVE_COUNT_KEYS",
    "PATIENCE",
    "RETRY",
    "SETTLE",
    "STAGE_SECONDS",
    "LiveBob",
    "LiveStatus",
    "Reason",
    "UpdateDesk",
    "is_followed",
    "load_live_status",
    "own_agents",
    "was_launched",
]
