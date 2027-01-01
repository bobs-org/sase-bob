"""An in-memory :class:`~bob_sase.sase_api.Beads` for draft and claim tests.

:class:`FakeBeads` keeps one bead store per project and answers
``draft(project, external_ref, draft)`` the way :func:`bob_sase.sase_api.draft_bead`
does: every bead carrying the ``external_ref`` (any status) comes back as a
match and nothing is written; otherwise a draft is created ``open`` under the
next ``<project>-<n>`` ID.

Knobs model what the real store can do: ``crash_after_create`` stores the
bead and then fails (a crash between the bead commit and the ledger write),
``published`` reports whether the commit reached the remote, ``relocate``
renames the bead at publication, and ``fail_next`` fails the next call.
Every draft call is appended to :attr:`FakeBeads.calls`.

The other calls (``bead``, ``named_bead``, ``close``, ``hand_to_triage``,
``add_late_links``, ``update_task``, ``remind_done``, ``copy_notes``, ``note_reads``,
``followers``) act on the same stores and are appended to :attr:`FakeBeads.ops`;
``fail_ops`` fails every one of them while set, ``fail_op`` fails one of them, and
``crash_after_update`` lets one of the three that write a note reach the store and then
fails.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from bob_sase.asks import note_for_epic
from bob_sase.for_bead import attach_refusal
from bob_sase.ledger import Request
from bob_sase.sase_api import (
    NEXT_RUN_REASON,
    BeadDraft,
    BeadDraftLink,
    BeadRecord,
    BeadReturnFacts,
    DraftResult,
    FollowerRecord,
    LateLinks,
    LateResult,
    NamedBead,
    NoteRead,
    NotesByBead,
    NotesCopied,
    SaseApiError,
    TaskUpdate,
    TaskUpdated,
    WorksOn,
    redo_changes,
    withdrawal_target,
)
from bob_sase.scan import Refusal
from bob_sase.task_types import BOB_TASK_FIELD


@dataclass
class StoredBead:
    """One bead in a fake store, with everything the bridge wrote."""

    id: str
    title: str
    description: str
    external_ref: str
    fields: dict[str, str]
    size: str
    model: str = ""
    task_type: str = "bob"
    issue_type: str = "task"
    tier: str = ""
    works_on: WorksOn | None = None
    parent_id: str | None = None
    status: str = "open"
    creation_reason: str = ""
    derives_from: str | None = None
    links: list[tuple[str, str, str]] = field(default_factory=list)
    #: The Bob links the draft carried. A real store decides how to record them.
    bob_links: tuple[BeadDraftLink, ...] = ()
    initial_note: str = ""
    attachments: list[dict[str, Any]] = field(default_factory=list)
    #: The generated note's own descriptors at creation; later additions,
    #: replacements, or published entries only change ``attachments``.
    initial_attachments: list[dict[str, Any]] | None = None
    #: The files on the note of copied linked tasks. A record leaves them out, as a real
    #: one does.
    copies: list[dict[str, Any]] = field(default_factory=list)
    #: Each note about tasks linked after dispatch, and the files on all of them.
    late_notes: list[str] = field(default_factory=list)
    late_files: list[dict[str, Any]] = field(default_factory=list)
    #: Each note about an edit of the task, which reminds the agent once, and the files
    #: that later edits brought, on such a note or without one.
    update_notes: list[str] = field(default_factory=list)
    update_files: list[dict[str, Any]] = field(default_factory=list)
    #: Each note that says the task was marked done.
    done_notes: list[str] = field(default_factory=list)
    #: On an epic, the notes that were copied from the bead of its plan.
    copied_notes: list[str] = field(default_factory=list)

    created_at: str = ""
    close_reason: str = ""
    resolution: str = ""
    return_record: BeadReturnFacts | None = None
    #: What a sase with the answer requirement stamps on a question bead.
    requires_answer: bool = False
    assignee: str | None = None
    #: Evaluator edges ``(issue_id, depends_on_id)``; harvest lists them as-is.
    dependencies: list[tuple[str, str]] = field(default_factory=list)

    #: Only the drafting clone sees the commit until a successful push.
    local_only: bool = False
    #: A cached lookup misses this bead, but a fresh one sees it.
    stale: bool = False

    def record(self) -> BeadRecord:
        from bob_sase.sase_api import StoredAttachment

        def _to_records(
            items: list[dict[str, Any]],
        ) -> tuple[StoredAttachment, ...]:
            return tuple(
                StoredAttachment(
                    name=str(item.get("name", "")),
                    sha256=str(item.get("sha256", "")),
                    size_bytes=int(item.get("size_bytes", item.get("size", 0)) or 0),
                    visibility=str(item.get("visibility", "private")),
                    mime_type=str(item.get("mime_type", "")),
                )
                for item in items
                if str(item.get("name", "")) and str(item.get("sha256", ""))
            )

        stored = _to_records(self.attachments)
        initial_source = (
            self.initial_attachments
            if self.initial_attachments is not None
            else self.attachments
        )
        return BeadRecord(
            id=self.id,
            status=self.status,
            task_type=self.task_type,
            external_ref=self.external_ref,
            fields=dict(self.fields),
            title=self.title,
            size=self.size,
            model=self.model,
            description=self.description,
            resolution=self.resolution or None,
            return_record=self.return_record,
            assignee=self.assignee,
            initial_note=self.initial_note,
            attachments=stored,
            files={
                item.name: item.sha256
                for item in _to_records(
                    self.attachments + self.copies + self.late_files + self.update_files
                )
            },
            initial_attachments=_to_records(list(initial_source)),
            requires_answer=self.requires_answer,
            issue_type=self.issue_type,
            tier=self.tier,
            dependencies=tuple(needed for _issue, needed in self.dependencies),
            works_on=self.works_on,
            close_reason=self.close_reason,
        )

    def evaluator_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "dependencies": [
                {"issue_id": issue_id, "depends_on_id": depends_on_id}
                for issue_id, depends_on_id in self.dependencies
            ],
        }

    def issue_tree_dict(self) -> dict[str, Any]:
        """The structural, text-free facts plan harvest needs."""
        return {
            "id": self.id,
            "issue_type": self.issue_type,
            "parent_id": self.parent_id,
            "status": self.status,
            "resolution": self.resolution or None,
            "created_at": self.created_at or None,
        }

    def note_ids(self) -> dict[str, str]:
        """The text of each note that an agent is reminded of, by its ID."""
        kinds = {"n": self.update_notes, "d": self.done_notes, "c": self.copied_notes}
        return {
            f"{self.id}-{kind}{number}": text
            for kind, texts in kinds.items()
            for number, text in enumerate(texts, start=1)
        }


@dataclass
class FakeBeads:
    """Per-project bead stores and the bridge's draft calls against them."""

    stores: dict[str, list[StoredBead]] = field(default_factory=dict)
    calls: list[tuple[str, str, bool]] = field(default_factory=list)
    #: Every draft payload, including lookups (``None``) and retries, before
    #: the store dedupes on ``external_ref``.
    payloads: list[tuple[str, str, BeadDraft | None]] = field(default_factory=list)
    published: bool = True
    crash_after_create: bool = False
    relocate: str | None = None
    fail_next: bool = False
    ops: list[tuple[str, str, str]] = field(default_factory=list)
    fail_ops: bool = False
    fail_op: str | None = None
    crash_after_update: bool = False
    #: Who has read what, by the ID of the note. An absent one is unread.
    reads: dict[str, NoteRead] = field(default_factory=dict)
    #: The agents that work on a bead without returning it, by its ID.
    team: dict[str, tuple[FollowerRecord, ...]] = field(default_factory=dict)
    #: Every update that changed a bead.
    updates: list[TaskUpdate] = field(default_factory=list)
    #: Projects whose ``issues`` listing raises the next time they are read.
    fail_list: set[str] = field(default_factory=set)

    def draft(
        self, project: str, external_ref: str, draft: BeadDraft | None
    ) -> DraftResult:
        self.payloads.append((project, external_ref, draft))
        self.calls.append((project, external_ref, draft is not None))
        if self.fail_next:
            self.fail_next = False
            raise SaseApiError("bead_draft", RuntimeError("injected"))
        store = self.stores.setdefault(project, [])
        matches = tuple(
            bead.record() for bead in store if bead.external_ref == external_ref
        )
        why = NEXT_RUN_REASON if draft is not None and draft.follows else "redo"
        if draft is not None and draft.follows and len(matches) == 1:
            # As the real store does, a retry writes a link that a crash cost the bead.
            found = next(bead for bead in store if bead.external_ref == external_ref)
            if draft.derives_from and found.derives_from is None:
                found.derives_from = draft.derives_from
                found.links.append(("derives-from", draft.derives_from, why))
                return DraftResult(
                    matches=matches, repaired=True, published=self.published
                )
        if matches or draft is None:
            return DraftResult(matches=matches)
        bead = StoredBead(
            id=f"{project.rsplit('__', 1)[-1]}-{len(store) + 1}",
            local_only=not self.published,
            title=draft.title,
            description=draft.description,
            external_ref=draft.external_ref,
            fields=dict(draft.fields),
            size=draft.size,
            model=draft.model,
            works_on=draft.works_on,
            creation_reason=draft.creation_reason,
            derives_from=draft.derives_from,
            links=(
                [("derives-from", draft.derives_from, why)]
                if draft.derives_from
                else []
            ),
            bob_links=draft.links,
            initial_note=draft.initial_note or "",
            attachments=[dict(item) for item in draft.attachments],
            initial_attachments=[dict(item) for item in draft.attachments],
            copies=[dict(item) for item in draft.copies],
        )
        store.append(bead)
        if self.crash_after_create:
            self.crash_after_create = False
            raise SaseApiError("bead_draft", RuntimeError("crashed after create"))
        if self.relocate is not None:
            bead.id, self.relocate = self.relocate, None
        return DraftResult(created=bead.record(), published=self.published)

    def confirm_run(self, project: str, run: BeadRecord) -> str:
        found = self._op("confirm", project, run.id)
        if not self.published or found is None:
            raise SaseApiError("bead_confirm")
        found.local_only = False
        if self.relocate is not None:
            found.id, self.relocate = self.relocate, None
        return found.id

    def attach(
        self,
        project: str,
        run_id: str,
        named: WorksOn | None,
        external_ref: str,
        *,
        redo: Mapping[str, str] | None = None,
    ) -> Refusal | None:
        run = self._op("attach", project, run_id)
        if (
            not run
            or run.status == "closed"
            or run.works_on != named
            or run.external_ref != external_ref
        ):
            raise SaseApiError("bead_attach")
        found = self.named_bead(project, named.bead_id) if named else None
        superseding, reopening = redo_changes(
            found, redo, lambda key: self.bead(project, key)
        )
        refusal = (
            attach_refusal(
                found, named, run_id, superseding=superseding, reopening=reopening
            )
            if named
            else None
        )
        if found and named:
            deps = self.get(named.bead_id).dependencies
            edge = (named.bead_id, run_id)
            if refusal and edge in deps:
                deps.remove(edge)
            elif not refusal and edge not in deps:
                deps.append(edge)
        if not refusal:
            for key in superseding:
                old = self.get(key)
                old.status, old.resolution = "closed", "superseded"
            if reopening and named:
                target = self.get(named.bead_id)
                target.status, target.resolution = "ready", ""
                target.close_reason = ""
        if not self.published:
            raise SaseApiError("bead_attach_publish")
        return refusal

    def bead(
        self, project: str, bead_id: str, *, fresh: bool = False
    ) -> BeadRecord | None:
        found = self._op("bead", project, bead_id)
        if found is None or found.local_only or (found.stale and not fresh):
            return None
        return found.record()

    def named_bead(self, project: str, bead_id: str) -> NamedBead | None:
        found = self._op("named", project, bead_id)
        if found is None or found.local_only:
            return None
        record = found.record()
        needed = [bead.record() for bead in self.stores[project] if not bead.local_only]
        return NamedBead(
            record,
            tuple(
                bead
                for blocker in record.dependencies
                for bead in needed
                if bead.id == blocker and not bead.is_closed
            ),
        )

    def issues(self, project: str) -> list[dict[str, Any]]:
        self.ops.append(("list", project, ""))
        if self.fail_ops or project in self.fail_list:
            raise SaseApiError("bead_list", RuntimeError("injected"))
        return [
            bead.evaluator_dict()
            for bead in self.stores.get(project, [])
            if not bead.local_only
        ]

    def issue_tree(self, project: str) -> list[dict[str, Any]]:
        self.ops.append(("tree", project, ""))
        if self.fail_ops or project in self.fail_list:
            raise SaseApiError("bead_issue_tree", RuntimeError("injected"))
        return [bead.issue_tree_dict() for bead in self.stores.get(project, [])]

    def close(
        self,
        project: str,
        bead_id: str,
        *,
        reason: str,
        withdrawal: Request | None = None,
    ) -> BeadRecord:
        if withdrawal is not None:
            bead_id = withdrawal_target(
                withdrawal, self.draft(project, withdrawal.external_ref, None).matches
            ).id
        found = self._op("close", project, bead_id)
        if found is None:
            raise SaseApiError("bead_close", KeyError(bead_id))
        if found.status != "closed":
            found.status, found.close_reason = "closed", reason
            found.resolution = "canceled"
        return found.record()

    def commit_canceled_draft(self, project: str, request: Request) -> None:
        self._op("commit_cancel", project, request.bead_id or "")

    def assign_in_progress(
        self, project: str, bead_id: str, *, assignee: str
    ) -> BeadRecord:
        found = self._op("assign", project, bead_id)
        if (
            found is None
            or found.task_type != "bob"
            or not assignee.strip()
            or found.assignee not in (None, assignee)
            or not (
                found.status == "open"
                or (found.status == "in_progress" and found.assignee == assignee)
            )
        ):
            raise SaseApiError("bead_assign")
        found.assignee, found.status = assignee, "in_progress"
        return found.record()

    def complete_verified_research(
        self, project: str, bead_id: str, *, canonical_ref: str, canonical_label: str
    ) -> BeadRecord:
        from bob_sase.enforcement import (
            is_canonical_research_label,
            is_explicit_artifact_ref,
        )

        found = self._op("complete_research", project, bead_id)
        if (
            found is None
            or found.task_type != "bob"
            or found.status != "in_progress"
            or found.return_record is None
            or found.return_record.outcome != "done"
            or not is_explicit_artifact_ref(canonical_ref)
            or not is_canonical_research_label(canonical_label)
        ):
            raise SaseApiError("bead_complete_research")
        returned = found.return_record
        evidence = list(returned.evidence)
        for item in (canonical_ref, canonical_label):
            if item not in evidence:
                evidence.append(item)
        held = found.record().held_for_answer
        found.return_record = replace(
            returned, evidence=tuple(evidence), no_evidence=None
        )
        if not held:
            found.status, found.resolution = "closed", "done"
        return found.record()

    def hand_to_triage(self, project: str, bead_id: str) -> BeadRecord:
        found = self._op("ready", project, bead_id)
        if found is None:
            raise SaseApiError("bead_ready", KeyError(bead_id))
        if found.status == "open":
            found.status = "ready"
        return found.record()

    def add_late_links(self, project: str, bead_id: str, late: LateLinks) -> LateResult:
        found = self._op("late", project, bead_id)
        if found is None:
            raise SaseApiError("bead_late_links", KeyError(bead_id))
        linked = {link.target_id for link in found.bob_links}
        links = tuple(link for link in late.links if link.target_id not in linked)
        found.bob_links += links
        noted, notes = late.note in found.late_notes, 0
        started = found.status in ("in_progress", "closed")
        if late.note and not noted and not (late.before_run and started):
            found.late_notes.append(late.note)
            found.late_files += [dict(wire) for wire in late.attachments]
            noted, notes = True, 1
        return LateResult(
            linked=frozenset(link.target_id for link in late.links),
            noted=noted,
            links_added=len(links),
            notes_added=notes,
        )

    def update_task(
        self, project: str, bead_id: str, update: TaskUpdate
    ) -> TaskUpdated:
        found = self._op("update", project, bead_id)
        if found is None:
            raise SaseApiError("bead_update_task", KeyError(bead_id))
        on_bead = found.fields.get(BOB_TASK_FIELD)
        if (
            found.status == "closed"
            or found.return_record is not None
            or on_bead not in (update.replaces, update.text)
        ):
            return TaskUpdated()
        if on_bead != update.text:
            self.updates.append(update)
            found.fields[BOB_TASK_FIELD] = update.text
            found.title = update.title or found.title
            found.update_files += [dict(wire) for wire in update.attachments]
            if update.note and (update.launched or found.status == "in_progress"):
                found.update_notes.append(update.note)
        self._crash("bead_update_task")
        ids = (f"{bead_id}-n{n}" for n, _ in enumerate(found.update_notes, start=1))
        return TaskUpdated(
            current=True,
            published=self.published,
            note_ids=tuple(name for name in ids if name not in update.known_notes),
        )

    def remind_done(self, project: str, bead_id: str, note: str) -> TaskUpdated:
        found = self._op("done", project, bead_id)
        if found is None:
            raise SaseApiError("bead_remind_done", KeyError(bead_id))
        if found.status == "closed" or found.return_record is not None:
            return TaskUpdated()
        if not found.done_notes:
            found.done_notes.append(note)
        self._crash("bead_remind_done")
        return TaskUpdated(True, self.published, (f"{bead_id}-d1",))

    def copy_notes(
        self,
        project: str,
        bead_id: str,
        epic_id: str,
        note_ids: Sequence[str],
        *,
        known: Collection[str] = (),
    ) -> NotesCopied:
        found = self._op("copy", project, bead_id)
        if found is None:
            raise SaseApiError("bead_copy_notes", KeyError(bead_id))
        epic = self.get(epic_id)
        if epic.status == "closed":
            return NotesCopied()
        loose = {
            text: copy_id
            for copy_id, text in epic.note_ids().items()
            if copy_id not in known
        }
        copies = {}
        for note_id in note_ids:
            text = note_for_epic(found.note_ids()[note_id], bead_id)
            if text not in loose:
                epic.copied_notes.append(text)
                loose[text] = f"{epic_id}-c{len(epic.copied_notes)}"
            copies[note_id] = loose.pop(text)
        self._crash("bead_copy_notes")
        return NotesCopied(self.published, copies)

    def note_reads(self, project: str, notes: NotesByBead) -> dict[str, NoteRead]:
        for bead_id in notes:
            self._op("reads", project, bead_id)
        return {
            note_id: self.reads.get(note_id, NoteRead())
            for note_ids in notes.values()
            for note_id in note_ids
        }

    def followers(self, project: str, bead_id: str) -> tuple[FollowerRecord, ...]:
        self._op("followers", project, bead_id)
        return self.team.get(bead_id, ())

    def read(self, *note_ids: str, at: datetime | None = None) -> None:
        """Every agent that has to read these notes does."""
        self.reads |= dict.fromkeys(note_ids, NoteRead(True, at))

    def _crash(self, operation: str) -> None:
        if self.crash_after_update:
            self.crash_after_update = False
            raise SaseApiError(operation, RuntimeError("crashed after the write"))

    def _op(self, op: str, project: str, bead_id: str) -> StoredBead | None:
        self.ops.append((op, project, bead_id))
        if self.fail_ops or self.fail_op == op:
            raise SaseApiError(f"bead_{op}", RuntimeError("injected"))
        store = self.stores.get(project, [])
        return next((bead for bead in store if bead.id == bead_id), None)

    def get(self, bead_id: str) -> StoredBead:
        return next(bead for bead in self.all() if bead.id == bead_id)

    def set_status(
        self, bead_id: str, status: str, *, assignee: str | None = None
    ) -> StoredBead:
        """Move a stored bead's status (``in_progress`` after an accepted launch)."""
        bead = self.get(bead_id)
        bead.status = status
        if assignee is not None:
            bead.assignee = assignee
        return bead

    def close_done(
        self,
        bead_id: str,
        *,
        return_record: BeadReturnFacts | None = None,
        resolution: str = "done",
    ) -> StoredBead:
        """Close a stored bead ``done`` (optionally with a return)."""
        bead = self.get(bead_id)
        bead.status = "closed"
        bead.resolution = resolution
        bead.return_record = return_record
        return bead

    def hold_for_answer(
        self, bead_id: str, *, return_record: BeadReturnFacts
    ) -> StoredBead:
        """A ``done`` close sase refused because the return has no receipt."""
        bead = self.get(bead_id)
        bead.status, bead.resolution = "in_progress", ""
        bead.requires_answer, bead.return_record = True, return_record
        return bead

    def seed(self, project: str, bead: StoredBead) -> StoredBead:
        self.stores.setdefault(project, []).append(bead)
        return bead

    def all(self) -> list[StoredBead]:
        return [bead for store in self.stores.values() for bead in store]

    def creates(self) -> int:
        return sum(1 for _, _, create in self.calls if create)
