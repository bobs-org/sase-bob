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
Every call is appended to :attr:`FakeBeads.calls`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from bob_sase.sase_api import BeadDraft, BeadRecord, DraftResult, SaseApiError


@dataclass
class StoredBead:
    """One bead in a fake store, with everything the bridge wrote."""

    id: str
    title: str
    description: str
    external_ref: str
    fields: dict[str, str]
    size: str
    task_type: str = "bob"
    status: str = "open"
    creation_reason: str = ""

    def record(self) -> BeadRecord:
        return BeadRecord(
            id=self.id,
            status=self.status,
            task_type=self.task_type,
            external_ref=self.external_ref,
            fields=dict(self.fields),
        )


@dataclass
class FakeBeads:
    """Per-project bead stores and the bridge's draft calls against them."""

    stores: dict[str, list[StoredBead]] = field(default_factory=dict)
    calls: list[tuple[str, str, bool]] = field(default_factory=list)
    published: bool = True
    crash_after_create: bool = False
    relocate: str | None = None
    fail_next: bool = False

    def draft(
        self, project: str, external_ref: str, draft: BeadDraft | None
    ) -> DraftResult:
        self.calls.append((project, external_ref, draft is not None))
        if self.fail_next:
            self.fail_next = False
            raise SaseApiError("bead_draft", RuntimeError("injected"))
        store = self.stores.setdefault(project, [])
        matches = tuple(
            bead.record() for bead in store if bead.external_ref == external_ref
        )
        if matches or draft is None:
            return DraftResult(matches=matches)
        bead = StoredBead(
            id=f"{project.rsplit('__', 1)[-1]}-{len(store) + 1}",
            title=draft.title,
            description=draft.description,
            external_ref=draft.external_ref,
            fields=dict(draft.fields),
            size=draft.size,
            creation_reason=draft.creation_reason,
        )
        store.append(bead)
        if self.crash_after_create:
            self.crash_after_create = False
            raise SaseApiError("bead_draft", RuntimeError("crashed after create"))
        if self.relocate is not None:
            bead.id, self.relocate = self.relocate, None
        return DraftResult(created=bead.record(), published=self.published)

    def seed(self, project: str, bead: StoredBead) -> StoredBead:
        self.stores.setdefault(project, []).append(bead)
        return bead

    def all(self) -> list[StoredBead]:
        return [bead for store in self.stores.values() for bead in store]

    def creates(self) -> int:
        return sum(1 for _, _, create in self.calls if create)
