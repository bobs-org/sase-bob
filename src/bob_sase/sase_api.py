"""The one adapter for sase's Python internals.

The dispatch bridge talks to SASE two ways. Read-only facts come from SASE's
machine-readable CLI (:mod:`bob_sase.sase_client`). Everything that needs
sase's Python surface lives **here and only here**: drafting and looking up
``bob`` beads today, and the launch gate, launch, named-agent lookup, and
notifications as later stages add them. Each function has a ``contract``
test that runs against the installed sase, so a sase change breaks exactly
this file.

sase is imported lazily inside each function, so importing this module stays
cheap and never needs sase. Every sase failure is re-raised as
:class:`SaseApiError`, which names the operation and the error class but
never sase's message: a message can quote the bead title, which is vault
text.

**Drafting a bead** follows sase's own machine-writer pattern (the external
issue mirror's): a machine-owned writable store for the destination project
(:func:`~sase.bead.background_store.writable_bead_store_for_machine`, never
the user's primary checkout), a best-effort refresh, then under the store's
write lock (``bead_store_mutation``) one list of every bead in every status
(closed included), then the create and its commit, then publication and a
sidecar-convergence hint.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol

from bob_sase.errors import BobSaseError
from bob_sase.task_types import BOB_DEFAULT_SIZE, BOB_TASK_TYPE, task_type_spec

#: The lease workflow and publication author the bridge's bead writes carry.
DRAFT_WORKFLOW: Final = "bob_dispatch:draft"
DRAFT_AUTHOR: Final = "bob-dispatch"
#: Why a drafted bead exists (its ``creation_reason``).
CREATION_REASON: Final = "Bob #agent request"


class SaseApiError(BobSaseError):
    """A sase call the bridge depends on failed (no message: it may quote text)."""

    def __init__(self, operation: str, cause: BaseException | None = None) -> None:
        kind = type(cause).__name__ if cause is not None else "refused"
        super().__init__(f"sase {operation} failed ({kind})")
        self.operation = operation
        self.code = f"{operation}:{kind}"


class FieldProblemError(SaseApiError):
    """sase's task-type validator refused the ``bob`` fields the bridge built."""

    def __init__(self, problems: list[tuple[str, str]]) -> None:
        super().__init__("bead_fields")
        self.fields = tuple(name for name, _ in problems)
        self.code = "bead_fields:" + ",".join(self.fields)


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class BeadRecord:
    """The facts of one bead the bridge acts on (never its description)."""

    id: str
    status: str
    task_type: str
    external_ref: str
    fields: Mapping[str, str] = field(default_factory=dict)

    @property
    def is_closed(self) -> bool:
        return self.status == "closed"

    @classmethod
    def of(cls, issue: Any) -> BeadRecord:
        status = getattr(issue.status, "value", issue.status)
        return cls(
            id=str(issue.id),
            status=str(status),
            task_type=str(issue.task_type or ""),
            external_ref=str(issue.external_ref or ""),
            fields=dict(issue.task_type_fields or {}),
        )


@dataclass(frozen=True)
class BeadDraft:
    """One ``bob`` bead the bridge would create."""

    title: str
    description: str
    external_ref: str
    fields: Mapping[str, str]
    size: str = BOB_DEFAULT_SIZE
    creation_reason: str = CREATION_REASON


@dataclass(frozen=True)
class DraftResult:
    """What one draft pass found or made in one project's bead store.

    ``matches`` are the beads already carrying the draft's ``external_ref``
    (every status). When there are none and a draft was given, ``created``
    is the new bead, under its published ID, and ``published`` says whether
    its commit reached the store's remote (or needed none).
    """

    matches: tuple[BeadRecord, ...] = ()
    created: BeadRecord | None = None
    published: bool = True


class Beads(Protocol):
    """The bead calls the draft and claim stages make (:class:`SaseBeads`)."""

    def draft(
        self, project: str, external_ref: str, draft: BeadDraft | None
    ) -> DraftResult: ...


# --------------------------------------------------------------------------- #
# Field validation
# --------------------------------------------------------------------------- #


def bob_field_problems(fields: Mapping[str, str]) -> list[tuple[str, str]]:
    """sase's own task-type field check for a ``bob`` bead's fields.

    ``BeadProject.create`` skips the CLI's validation, so the bridge runs
    the validator itself before every create.
    """
    from sase.task_types.fields import task_type_field_problems

    problems: list[tuple[str, str]] = task_type_field_problems(
        task_type_spec(), dict(fields)
    )
    return problems


# --------------------------------------------------------------------------- #
# Drafting
# --------------------------------------------------------------------------- #

StoreOpener = Callable[[str], AbstractContextManager[tuple[Path, Path, Any]]]


@contextmanager
def machine_store(project: str) -> Iterator[tuple[Path, Path, Any]]:
    """A machine-owned writable store for ``project``: checkout, beads, context.

    The store is refreshed (best effort) before it is handed out.
    """
    from sase.bead.background_store import writable_bead_store_for_machine
    from sase.bead.sync import refresh_bead_store

    with writable_bead_store_for_machine(
        project, workflow=DRAFT_WORKFLOW, holder=f"{DRAFT_AUTHOR}:{project}"
    ) as store:
        # Best effort, like the external issue mirror's refresh.
        with suppress(Exception):
            refresh_bead_store(store.beads_dir)
        yield store.context.checkout_dir, store.beads_dir, store.context


def draft_bead(
    project: str,
    external_ref: str,
    draft: BeadDraft | None,
    *,
    open_store: StoreOpener = machine_store,
) -> DraftResult:
    """Find the beads carrying ``external_ref`` in ``project``, else create one.

    With ``draft=None`` this is a lookup only and never writes. With a draft,
    a store that already holds a bead with that ``external_ref`` (any status)
    is never written either: the caller decides whether to adopt it.
    """
    if draft is not None:
        if draft.external_ref != external_ref:
            raise ValueError("the draft's external_ref must be the one looked up")
        problems = _field_problems(draft.fields)
        if problems:
            raise FieldProblemError(problems)
    try:
        with open_store(project) as (checkout, beads_dir, context):
            result = draft_in_store(
                checkout,
                external_ref,
                draft,
                beads_dir=beads_dir,
                operation_context=context,
            )
    except SaseApiError:
        raise
    except Exception as exc:
        raise SaseApiError("bead_draft", exc) from exc
    if result.created is not None:
        _schedule_convergence(project)
    return result


def draft_in_store(
    checkout: Path,
    external_ref: str,
    draft: BeadDraft | None,
    *,
    beads_dir: Path | None = None,
    operation_context: Any | None = None,
) -> DraftResult:
    """:func:`draft_bead` against the bead store ``checkout`` resolves to.

    ``beads_dir``, when given, must be the store ``checkout`` resolves to;
    anything else refuses rather than write the wrong store.
    """
    from sase.bead.cli_common import bead_store_mutation
    from sase.bead.model import IssueType

    created_id: str | None = None
    with bead_store_mutation(
        cwd=checkout,
        no_push=True,
        mutation_origin="machine",
        operation_context=operation_context,
    ) as mutation:
        project = mutation.project
        store_dir = Path(project.beads_dir)
        if beads_dir is not None and store_dir.resolve() != beads_dir.resolve():
            raise SaseApiError("bead_store")
        matches = tuple(
            BeadRecord.of(issue)
            for issue in project.list_issues()
            if issue.external_ref == external_ref
        )
        if matches or draft is None:
            return DraftResult(matches=matches)
        issue = project.create(
            draft.title,
            IssueType.TASK,
            description=draft.description,
            external_ref=external_ref,
            size=draft.size,
            task_type=BOB_TASK_TYPE,
            task_type_fields=dict(draft.fields),
            creation_reason=draft.creation_reason,
        )
        created_id = str(issue.id)
        record = BeadRecord.of(issue)
        mutation.commit(f"chore(beads): draft bob bead {created_id}")
    published, final_id = _publish(store_dir, created_id)
    if final_id != created_id:
        record = BeadRecord(
            id=final_id,
            status=record.status,
            task_type=record.task_type,
            external_ref=record.external_ref,
            fields=record.fields,
        )
    return DraftResult(created=record, published=published)


def _publish(beads_dir: Path, bead_id: str) -> tuple[bool, str]:
    """Push the just-committed draft; the bead's ID after any relocation."""
    from sase.bead.relocation import resolve_created_bead_id
    from sase.bead.sync import publish_bead_claim

    outcome = publish_bead_claim(beads_dir, bead_id, DRAFT_AUTHOR)
    published = bool(outcome.pushed or outcome.skipped_no_remote)
    relocations = getattr(outcome, "bead_relocations", ())
    return published, resolve_created_bead_id(bead_id, relocations)


def _schedule_convergence(project: str) -> None:
    from sase.bead.background_store import schedule_beads_sidecar_convergence

    schedule_beads_sidecar_convergence(project)


def _field_problems(fields: Mapping[str, str]) -> list[tuple[str, str]]:
    try:
        return bob_field_problems(fields)
    except Exception as exc:
        raise SaseApiError("bead_fields", exc) from exc


class SaseBeads:
    """:class:`Beads` over the installed sase."""

    def draft(
        self, project: str, external_ref: str, draft: BeadDraft | None
    ) -> DraftResult:
        return draft_bead(project, external_ref, draft)


__all__ = [
    "CREATION_REASON",
    "DRAFT_AUTHOR",
    "DRAFT_WORKFLOW",
    "BeadDraft",
    "BeadRecord",
    "Beads",
    "DraftResult",
    "FieldProblemError",
    "SaseApiError",
    "SaseBeads",
    "StoreOpener",
    "bob_field_problems",
    "draft_bead",
    "draft_in_store",
    "machine_store",
]
